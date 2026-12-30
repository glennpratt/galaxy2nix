"""galaxy2nix-lock: derive a Nix-consumable lock from requirements.yml.

Collections are resolved by running the real `ansible-galaxy collection
install` into a scratch directory and reading back what it chose, so version
semantics are Ansible's own. Roles have no constraint solver (first mention
wins), so those are walked here, reusing Ansible's spec parser.

Output: galaxy-lock.json, consumed by the galaxy2nix Nix library. Every
entry is either a tarball with its sha256 or a git commit with its NAR hash.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import quote, urljoin

import yaml

from . import LockError, git
from .nar import nar_hash, sri
from .shim import GitGalaxy, Shim, builtin_sources, log, parse_source_flags, split_source

LOCK_FORMAT_VERSION = 1
DEFAULT_SERVER = "https://galaxy.ansible.com"
SOURCES_FILE = "galaxy-sources.yml"
USER_AGENT = "galaxy2nix-lock/0.1"
GITHUB = "https://github.com"  # Galaxy v1 roles always live here

FQCN = re.compile(r"[a-zA-Z_]\w*\.[a-zA-Z_]\w*")
ROLE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*")


# --- small helpers ----------------------------------------------------------


def http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read()
    except urllib.error.URLError as e:  # includes HTTPError
        raise LockError(f"GET {url}: {e}") from e


def get_json(url: str) -> dict:
    body = http_get(url)
    try:
        return json.loads(body)
    except ValueError as e:
        raise LockError(f"GET {url}: response is not JSON") from e


def load_yaml(path: Path):
    try:
        return yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as e:
        raise LockError(f"{path}: {e}") from e


def git_source(url: str, rev: str, tree: Path, subdir: str = "") -> dict:
    source = {"type": "git", "url": url, "rev": rev, "hash": nar_hash(tree)}
    if subdir:
        source["subdir"] = subdir
    return source


# --- requirements.yml -------------------------------------------------------


def load_requirements(path: Path) -> dict[str, list]:
    """Normalize both requirements formats to {collections: [], roles: []}."""
    data = load_yaml(path)
    if isinstance(data, list):  # v1 format: roles only
        data = {"roles": data}
    if not isinstance(data, dict) or set(data) - {"roles", "collections"}:
        raise LockError(f"{path}: expected a list of roles, or 'roles'/'collections' keys")
    roles = []
    for entry in data.get("roles") or []:
        if isinstance(entry, dict) and "include" in entry:
            roles += load_requirements(path.parent / entry["include"])["roles"]
        else:
            roles.append(entry)
    out = {"collections": data.get("collections") or [], "roles": roles}
    # Round-trip so that comparison with the copy in the lock is exact.
    return json.loads(json.dumps(out, default=str))


def classify(entry: str | dict) -> tuple[str, str, dict]:
    """A collection entry -> (type, pointer, entry), like ansible-galaxy's
    Requirement.from_requirement_dict."""
    entry = {"name": entry} if isinstance(entry, str) else dict(entry)
    name, source = entry.get("name"), entry.get("source")
    kind = entry.get("type")
    if kind == "galaxy" or (kind is None and not source and name and FQCN.fullmatch(name)):
        return "galaxy", name, entry
    pointer = source or name
    if not pointer:
        raise LockError(f"collection entry {entry}: needs a name or source")
    if kind is None:
        if pointer.startswith(("git+", "git@")):
            kind = "git"
        elif name and FQCN.fullmatch(name):
            return "galaxy", name, entry  # source is a Galaxy server
        elif pointer.startswith(("http://", "https://")):
            kind = "url"
        else:
            kind = "file"
    return kind, pointer, entry


# --- collections ------------------------------------------------------------


class CollectionLocker:
    def __init__(self, workdir: Path, cwd: Path, server: str | None, shim: Shim | None):
        self.workdir = workdir
        self.cwd = cwd
        self.server = shim.url if shim else server
        self.shim = shim
        self.direct: dict[str, dict] = {}  # fqcn -> source, for git/url entries

    def lock(self, entries: list) -> dict[str, dict]:
        if not entries:
            return {}
        rewritten = [r for i, e in enumerate(entries) for r in self._localize(i, e)]
        root = self._resolve(rewritten) / "ansible_collections"
        locked = {}
        for manifest in sorted(root.glob("*/*/MANIFEST.json")):
            info = json.loads(manifest.read_text())["collection_info"]
            fqcn, version = f"{info['namespace']}.{info['name']}", info["version"]
            marker = root / f"{fqcn}-{version}.info" / "GALAXY.yml"
            if marker.exists():
                source = self._registry_source(fqcn, version, load_yaml(marker))
            elif fqcn in self.direct:
                source = self.direct[fqcn]
            else:
                raise LockError(f"{fqcn}: installed, but from an unknown source")
            log(f"  {fqcn} {version} ({source['type']})")
            locked[fqcn] = {"version": version, "source": source}
        return dict(sorted(locked.items()))

    def _localize(self, index: int, entry: str | dict) -> list[dict]:
        """Fetch git/url entries ourselves, at a commit/hash we record, and
        hand ansible-galaxy the local copy. Registry entries pass through."""
        kind, pointer, entry = classify(entry)
        base = self.workdir / f"direct-{index}"
        if kind == "galaxy":
            if self.shim:
                entry.pop("source", None)
                entry.pop("signatures", None)
            return [entry]
        if kind == "url":
            log(f"  {pointer}: downloading")
            data = http_get(pointer)
            base.mkdir()
            tarball = base / "collection.tar.gz"
            tarball.write_bytes(data)
            with tarfile.open(tarball) as tar:
                info = json.load(tar.extractfile("MANIFEST.json"))["collection_info"]
            self.direct[f"{info['namespace']}.{info['name']}"] = {
                "type": "url",
                "url": pointer,
                "hash": sri(hashlib.sha256(data).digest()),
            }
            return [{"name": str(tarball), "type": "file"}]
        if kind == "git":
            pointer, _, inline_version = pointer.partition(",")
            url, subdir = split_source(pointer)
            version = inline_version or entry.get("version")
            rev = git.resolve(url, None if version == "*" else version)
            log(f"  {url}: {version or 'HEAD'} is {rev[:12]}")
            tree = git.checkout(url, rev, base)
            # Like ansible-galaxy: the pointed-to directory is a collection,
            # or else its immediate children are.
            src = tree / subdir
            found = [src] if (src / "galaxy.yml").exists() else sorted(
                p.parent for p in src.glob("*/galaxy.yml")
            )
            if not found:
                raise LockError(f"{url}: no galaxy.yml in {subdir or 'the repository root'}")
            for path in found:
                info = load_yaml(path / "galaxy.yml")
                rel = path.relative_to(tree)
                self.direct[f"{info['namespace']}.{info['name']}"] = git_source(
                    url, rev, tree, "" if rel == Path(".") else str(rel)
                )
            return [{"name": str(path), "type": "dir"} for path in found]
        raise LockError(
            f"collection {pointer!r}: type '{kind}' is local to this machine and can't be "
            "locked. Keep in-repo collections in collections/ansible_collections/ next to "
            "the playbook; Ansible finds those without installing them."
        )

    def _resolve(self, requirements: list[dict]) -> Path:
        reqs = self.workdir / "requirements.yml"
        reqs.write_text(yaml.safe_dump({"collections": requirements}))
        dest = self.workdir / "installed"
        cmd = ["ansible-galaxy", "collection", "install", "-r", str(reqs), "-p", str(dest)]
        if self.server:
            cmd += ["--server", self.server]
        env = {
            **os.environ,
            # Nothing already on this machine may influence resolution.
            "ANSIBLE_COLLECTIONS_PATH": str(dest),
            "ANSIBLE_COLLECTIONS_SCAN_SYS_PATH": "false",
            "ANSIBLE_GALAXY_CACHE_DIR": str(self.workdir / "cache"),
            "ANSIBLE_LOCAL_TEMP": str(self.workdir / "ansible-tmp"),
            "ANSIBLE_NOCOLOR": "1",
        }
        # Run from the project so its ansible.cfg (server_list) applies.
        proc = subprocess.run(cmd, cwd=self.cwd, env=env, capture_output=True, text=True)
        if proc.returncode != 0:
            raise LockError(self._explain(proc.stderr.strip() or proc.stdout.strip()))
        return dest

    def _explain(self, output: str) -> str:
        msg = f"ansible-galaxy could not resolve the collections:\n{output}"
        if self.shim:
            for error in dict.fromkeys(self.shim.galaxy.errors):
                msg += f"\n\n{error}"
            msg += unknown_sources_hint(self.shim.galaxy.unknown)
        else:
            msg += (
                "\n\nIf the registry is unavailable, --from-git resolves against "
                "upstream git repositories instead."
            )
        return msg

    def _registry_source(self, fqcn: str, version: str, marker: dict) -> dict:
        if self.shim:
            art = self.shim.galaxy.artifact(fqcn, version)
            return git_source(art.url, art.rev, art.tree, art.subdir)
        # ansible-galaxy checked the tarball against this same sha256, so
        # there's no need to download it a second time.
        detail = get_json(urljoin(marker["server"], marker["version_url"]))
        return {
            "type": "galaxy",
            "url": marker["download_url"],
            "hash": sri(bytes.fromhex(detail["artifact"]["sha256"])),
        }


def unknown_sources_hint(names: set[str]) -> str:
    if not names:
        return ""
    lines = "".join(f"\n  {name}: https://github.com/..." for name in sorted(names))
    return (
        f"\n\nNo git repository is known for these names. Add them to {SOURCES_FILE} "
        f"next to your requirements file (or pass --git-source NAME=URL):{lines}"
    )


# --- roles ------------------------------------------------------------------


class RoleLocker:
    def __init__(self, workdir: Path, server: str | None, sources: dict[str, str] | None):
        self.workdir = workdir
        self.server = (server or DEFAULT_SERVER).rstrip("/")
        self.sources = sources  # set in --from-git mode only
        self._api: str | None = None

    def lock(self, entries: list) -> dict[str, dict]:
        from ansible.playbook.role.requirement import RoleRequirement

        parse = RoleRequirement.role_yaml_parse
        locked: dict[str, dict] = {}
        queue = [parse(e) for e in entries]
        while queue:
            spec = queue.pop(0)
            name = spec.get("name") or spec.get("src")
            if name in locked:  # first mention wins, as in ansible-galaxy
                continue
            if not name or not ROLE_NAME.fullmatch(name):
                raise LockError(f"role {name!r}: not usable as a directory name; set 'name'")
            version, source, tree = self._fetch(name, spec)
            log(f"  {name} {version} ({source['type']})")
            locked[name] = {"version": version, "source": source}
            for dep in map(parse, self._dependencies(name, tree)):
                src = dep.get("src") or dep["name"]
                # Same rule as ansible-galaxy: no dot and no scm means a role
                # that lives next to the playbook.
                if "." in dep["name"] or "." in src or dep.get("scm"):
                    queue.append(dep)
        return dict(sorted(locked.items()))

    def _fetch(self, name: str, spec: dict) -> tuple[str, dict, Path]:
        src, version = spec.get("src") or name, str(spec.get("version") or "")
        dest = self.workdir / f"role-{name}"
        if spec.get("scm") not in (None, "", "git"):
            raise LockError(f"role {name}: scm '{spec['scm']}' is not supported")
        if not spec.get("scm") and "://" in src:
            log(f"  {src}: downloading")
            data = http_get(src)
            dest.mkdir()
            tarball = dest / "role.tar.gz"
            tarball.write_bytes(data)
            with tarfile.open(tarball) as tar:
                tar.extractall(dest / "tree", filter="data")
            source = {"type": "url", "url": src, "hash": sri(hashlib.sha256(data).digest())}
            return version or "unversioned", source, role_root(name, dest / "tree")
        if spec.get("scm"):
            url, version = src, version or "HEAD"
        else:
            url, version = self._lookup(src, version)
        rev = git.resolve(url, version)
        tree = git.checkout(url, rev, dest)
        # A bare branch or HEAD says nothing about what was locked.
        label = rev[:12] if version == "HEAD" else version
        return label, git_source(url, rev, tree), role_root(name, tree)

    def _lookup(self, name: str, version: str) -> tuple[str, str]:
        """Galaxy role name -> (git url, tag or branch). Galaxy only ever
        stored pointers to GitHub for roles; the content was never there."""
        if self.sources is not None:
            if name not in self.sources:
                raise LockError(f"role {name}: not resolvable" + unknown_sources_hint({name}))
            url, _ = split_source(self.sources[name])
            tags, branch = list(git.tags(git.ls_remote(url))), "HEAD"
        else:
            if self._api is None:
                root = self.server if self.server.endswith("/api") else f"{self.server}/api"
                v1 = get_json(f"{root}/").get("available_versions", {}).get("v1")
                if not v1:
                    raise LockError(f"{root}: this server has no v1 (roles) API")
                self._api = f"{root}/{v1.strip('/')}"
            user, _, role = name.rpartition(".")
            found = get_json(
                f"{self._api}/roles/?owner__username={quote(user)}&name={quote(role)}"
            )["results"]
            if not found:
                raise LockError(f"role {name}: not found on {self.server}")
            data = found[0]
            url = f"{GITHUB}/{data['github_user']}/{data['github_repo']}"
            branch = data.get("github_branch") or "master"
            tags = self._role_tags(data["id"])
        if not version:
            return url, latest(name, tags) if tags else branch
        if tags and version not in tags and version != "master":
            raise LockError(f"role {name}: no version {version}; available: {', '.join(tags)}")
        return url, version

    def _role_tags(self, role_id: int) -> list[str]:
        url: str | None = f"{self._api}/roles/{role_id}/versions/?page_size=50"
        tags: list[str] = []
        while url:
            data = get_json(url)
            tags += [v["name"] for v in data["results"] if v.get("name")]
            url = urljoin(self._api, data["next_link"]) if data.get("next_link") else None
        return tags

    @staticmethod
    def _dependencies(name: str, root: Path) -> list:
        deps: list = []
        for stem, pick in (
            ("main", lambda d: (d or {}).get("dependencies") or []),
            ("requirements", lambda d: d or []),
        ):
            path = next((p for ext in ("yml", "yaml")
                         if (p := root / "meta" / f"{stem}.{ext}").is_file()), None)
            found = pick(load_yaml(path)) if path else []
            if not isinstance(found, list):
                raise LockError(f"role {name}: meta/{path.name}: dependencies must be a list")
            deps += found
        return deps


def role_root(name: str, tree: Path) -> Path:
    """The shallowest directory with a meta/main.yml, as ansible-galaxy does."""
    metas = [p for ext in ("yml", "yaml") for p in tree.rglob(f"meta/main.{ext}")]
    if not metas:
        raise LockError(f"role {name}: no meta/main.yml")
    return min(metas, key=lambda p: (len(p.parts), str(p))).parent.parent


def latest(name: str, tags: list[str]) -> str:
    from ansible.module_utils.compat.version import LooseVersion

    try:
        return max(tags, key=LooseVersion)
    except TypeError as e:
        raise LockError(
            f"role {name}: can't order its versions ({', '.join(tags)}); specify one"
        ) from e


# --- command line -----------------------------------------------------------


def check(output: Path, requirements: dict) -> int:
    """Is the lock still for these requirements? Offline on purpose: with
    ranges, re-resolving would fail CI each time upstream has a release."""
    if not output.exists():
        log(f"{output} does not exist; run galaxy2nix-lock to create it")
        return 1
    lock = json.loads(output.read_text())
    if lock.get("version") == LOCK_FORMAT_VERSION and lock["requirements"] == requirements:
        log(f"{output} is up to date")
        return 0
    log(f"{output} is out of date with its requirements; run galaxy2nix-lock to refresh it")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="galaxy2nix-lock", description=__doc__.splitlines()[0])
    parser.add_argument("-r", "--requirements", type=Path, default=Path("requirements.yml"),
                        help="path to requirements.yml (default: ./requirements.yml)")
    parser.add_argument("-o", "--output", type=Path,
                        help="output path (default: galaxy-lock.json next to the requirements)")
    parser.add_argument("-s", "--server", metavar="URL",
                        help="Galaxy server (default: whatever ansible.cfg says, "
                             f"else {DEFAULT_SERVER})")
    parser.add_argument("--from-git", action="store_true",
                        help="don't contact Galaxy: treat upstream git tags as the registry "
                             "and lock git commits instead of Galaxy tarballs")
    parser.add_argument("--git-source", action="append", default=[], metavar="NAME=URL[#SUBDIR]",
                        help="git repository for a collection or role, with --from-git "
                             f"(repeatable; overrides {SOURCES_FILE})")
    parser.add_argument("--check", action="store_true",
                        help="write nothing; exit 1 if the lock doesn't match the requirements")
    args = parser.parse_args(argv)
    if args.from_git and args.server:
        parser.error("--from-git replaces the server; drop --server")
    if args.git_source and not args.from_git:
        parser.error("--git-source only applies with --from-git")
    try:
        return run(args)
    except LockError as e:
        log(f"error: {e}")
        return 1


def run(args: argparse.Namespace) -> int:
    requirements = load_requirements(args.requirements)
    project = args.requirements.resolve().parent
    output = args.output or args.requirements.parent / "galaxy-lock.json"
    if args.check:
        return check(output, requirements)

    sources = None
    if args.from_git:
        sources = builtin_sources()
        if (project / SOURCES_FILE).exists():
            sources |= load_yaml(project / SOURCES_FILE) or {}
        sources |= parse_source_flags(args.git_source)

    with tempfile.TemporaryDirectory(prefix="galaxy2nix-lock-") as tmp:
        work = Path(tmp)
        with Shim(GitGalaxy(sources, work)) if sources is not None else nullcontext() as shim:
            log(f"Resolving collections ({len(requirements['collections'])} required)")
            collections = CollectionLocker(work, project, args.server, shim).lock(
                requirements["collections"])
        log(f"Resolving roles ({len(requirements['roles'])} required)")
        roles = RoleLocker(work, args.server, sources).lock(requirements["roles"])

    lock = {
        "version": LOCK_FORMAT_VERSION,
        "requirements": requirements,
        "collections": collections,
        "roles": roles,
    }
    output.write_text(json.dumps(lock, indent=2) + "\n")
    log(f"Wrote {output} ({len(collections)} collections, {len(roles)} roles)")
    return 0
