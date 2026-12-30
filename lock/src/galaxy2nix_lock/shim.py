"""A stand-in Galaxy server whose content comes from upstream git tags.

Speaks just enough of the Galaxy API for an unmodified ansible-galaxy client:
v3 collection versions, version details and artifacts, plus v1 role lookup.
Response shapes follow the server's own serializers (ansible/galaxy_ng and
pulp/pulp_ansible).

Used two ways: `galaxy2nix-lock --from-git` runs it internally so that
Ansible's real resolver works while the registry is unavailable (or isn't
trusted), and `galaxy2nix-serve` exposes it for ad-hoc `ansible-galaxy -s`.

Which repository backs a name is never guessed. A Galaxy namespace says
nothing about who owns the same-named GitHub account, so guessing would invite
name squatting. Names come from collection-sources.json (the `repository` each
collection declares in its own published manifest) or from the user.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import yaml

from . import LockError, git

# Strict: Galaxy only ever accepted SemVer, but repositories do carry tags like
# "0.0.02", and the client aborts on the first version it can't parse.
_NUM = r"(?:0|[1-9]\d*)"
_PRE = rf"(?:{_NUM}|\d*[A-Za-z-][0-9A-Za-z-]*)"
SEMVER = re.compile(
    rf"{_NUM}\.{_NUM}\.{_NUM}(-{_PRE}(\.{_PRE})*)?(\+[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?"
)
INDEX = "/api/v3/plugin/ansible/content/published/collections/index"
ARTIFACTS = "/api/v3/plugin/ansible/content/published/collections/artifacts"


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def split_source(source: str) -> tuple[str, str]:
    """'url#sub/dir' -> (url, 'sub/dir')"""
    url, _, subdir = source.removeprefix("git+").partition("#")
    return url, subdir.strip("/")


def builtin_sources() -> dict[str, str]:
    text = (resources.files(__package__) / "collection-sources.json").read_text()
    return json.loads(text)


def parse_source_flags(flags: list[str]) -> dict[str, str]:
    out = {}
    for flag in flags:
        name, sep, url = flag.partition("=")
        if not sep or not url:
            raise LockError(f"--git-source {flag!r}: expected NAME=GIT_URL[#SUBDIR]")
        out[name] = url
    return out


@dataclass
class Artifact:
    """One collection version, built from git."""

    url: str
    rev: str
    subdir: str
    tree: Path  # full checkout (without .git), for hashing
    info: dict  # parsed galaxy.yml
    requires_ansible: str | None
    tarball: Path
    sha256: str


class GitGalaxy:
    def __init__(self, sources: dict[str, str], workdir: Path):
        self.sources = sources
        self.workdir = workdir
        self.unknown: set[str] = set()  # asked for, but no source configured
        self.errors: list[str] = []
        self._versions: dict[str, dict[str, str]] = {}
        self._artifacts: dict[tuple[str, str], Artifact] = {}
        self._lock = threading.RLock()

    def versions(self, fqcn: str) -> dict[str, str] | None:
        """version -> commit, or None when we have no source for the name."""
        with self._lock:
            if fqcn not in self._versions:
                if fqcn not in self.sources:
                    self.unknown.add(fqcn)
                    return None
                url, _ = split_source(self.sources[fqcn])
                found = {}
                for tag, sha in git.tags(git.ls_remote(url)).items():
                    version = tag.removeprefix("v")
                    if SEMVER.fullmatch(version):
                        found.setdefault(version, sha)
                self._versions[fqcn] = found
            return self._versions[fqcn]

    def artifact(self, fqcn: str, version: str) -> Artifact | None:
        with self._lock:
            if (fqcn, version) in self._artifacts:
                return self._artifacts[fqcn, version]
            rev = (self.versions(fqcn) or {}).get(version)
            if rev is None:
                return None
            log(f"  {fqcn} {version}: building from git {rev[:12]}")
            built = self._build(fqcn, version, rev)
            self._artifacts[fqcn, version] = built
            return built

    def _build(self, fqcn: str, version: str, rev: str) -> Artifact:
        url, subdir = split_source(self.sources[fqcn])
        base = self.workdir / f"{fqcn}-{version}"
        tree = git.checkout(url, rev, base / "tree")
        src = tree / subdir
        try:
            info = yaml.safe_load((src / "galaxy.yml").read_text())
        except FileNotFoundError:
            raise LockError(
                f"{fqcn} {version}: no galaxy.yml at {url} (subdir {subdir or '.'}); "
                "this project generates it at release time, so git can't stand in for Galaxy"
            ) from None
        declared = f"{info.get('namespace')}.{info.get('name')} {info.get('version')}"
        if declared != f"{fqcn} {version}":
            raise LockError(
                f"{fqcn} {version}: galaxy.yml at that tag declares {declared!r} instead"
            )
        runtime = src / "meta" / "runtime.yml"
        requires = None
        if runtime.exists():
            requires = (yaml.safe_load(runtime.read_text()) or {}).get("requires_ansible")
        out = base / "out"
        proc = subprocess.run(
            ["ansible-galaxy", "collection", "build", "--output-path", str(out), str(src)],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise LockError(f"{fqcn} {version}: collection build failed:\n{proc.stderr.strip()}")
        (tarball,) = out.glob("*.tar.gz")
        return Artifact(
            url, rev, subdir, tree, info, requires, tarball,
            hashlib.sha256(tarball.read_bytes()).hexdigest(),
        )


def _paginate(path: str, query: dict, items: list, default: int = 10) -> tuple[list, dict]:
    limit = min(int(query.get("limit", [default])[0]), 100)
    offset = int(query.get("offset", [0])[0])

    def link(off: int) -> str:
        return f"{path}?limit={limit}&offset={off}"

    end = offset + limit
    return items[offset:end], {
        "first": link(0),
        "previous": link(max(offset - limit, 0)) if offset else None,
        "next": link(end) if end < len(items) else None,
        "last": link(max(len(items) - limit, 0)),
    }


class _Handler(BaseHTTPRequestHandler):
    server: Shim

    def log_message(self, *args) -> None:
        pass

    def _send(self, status: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        try:
            result = self._route()
        except Exception as e:  # surfaced by the lock tool after the client exits
            self.server.galaxy.errors.append(str(e))
            detail = {"errors": [{"status": "500", "title": "Error", "detail": str(e)}]}
            return self._send(500, json.dumps(detail).encode())
        if result is None:
            detail = {"errors": [{"status": "404", "code": "not_found", "title": "Not found."}]}
            return self._send(404, json.dumps(detail).encode())
        if isinstance(result, Path):
            return self._send(200, result.read_bytes(), "application/gzip")
        self._send(200, json.dumps(result).encode())

    def _route(self) -> dict | Path | None:
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        path = url.path.rstrip("/")
        if path == "/api":
            return {"available_versions": {"v3": "v3/", "v1": "v1/"}}
        # The client uses the short legacy prefix; the hrefs use the long one.
        if m := re.fullmatch(
            r"(?:/api/v3/collections|" + re.escape(INDEX) + r")/(\w+)/(\w+)(/versions(?:/([^/]+))?)?",
            path,
        ):
            ns, name, versions, version = m.groups()
            if version:
                return self._version(ns, name, version)
            return self._versions(ns, name, query) if versions else self._collection(ns, name)
        if m := re.fullmatch(re.escape(ARTIFACTS) + r"/([a-z0-9_]+)-([a-z0-9_]+)-(.+)\.tar\.gz", path):
            art = self.server.galaxy.artifact(f"{m[1]}.{m[2]}", m[3])
            return art and art.tarball
        if path == "/api/v1/roles":
            return self._role(query)
        if m := re.fullmatch(r"/api/v1/roles/(\d+)/versions", path):
            return self._role_versions(int(m[1]))
        return None

    def _collection(self, ns: str, name: str) -> dict | None:
        versions = self.server.galaxy.versions(f"{ns}.{name}")
        if not versions:
            return None
        href = f"{INDEX}/{ns}/{name}/"
        return {
            "href": href, "namespace": ns, "name": name, "deprecated": False,
            "versions_url": f"{href}versions/", "created_at": None, "updated_at": None,
        }

    def _versions(self, ns: str, name: str, query: dict) -> dict | None:
        versions = self.server.galaxy.versions(f"{ns}.{name}")
        if versions is None:
            return None
        base = f"{INDEX}/{ns}/{name}/versions/"
        page, links = _paginate(base, query, list(versions))
        # requires_ansible is null here: knowing it would mean fetching every
        # tag. The client picks it up from the version detail instead.
        data = [{"version": v, "href": f"{base}{v}/", "requires_ansible": None} for v in page]
        return {"meta": {"count": len(versions)}, "links": links, "data": data}

    def _version(self, ns: str, name: str, version: str) -> dict | None:
        art = self.server.galaxy.artifact(f"{ns}.{name}", version)
        if art is None:
            return None
        filename = f"{ns}-{name}-{version}.tar.gz"
        return {
            "version": version,
            "href": f"{INDEX}/{ns}/{name}/versions/{version}/",
            "requires_ansible": art.requires_ansible,
            "artifact": {
                "filename": filename,
                "sha256": art.sha256,
                "size": art.tarball.stat().st_size,
            },
            "collection": {"name": name, "href": f"{INDEX}/{ns}/{name}/"},
            "download_url": f"{self.server.url}{ARTIFACTS}/{filename}",
            "name": name,
            "namespace": {"name": ns, "metadata_sha256": None},
            "signatures": [],
            "metadata": {"dependencies": art.info.get("dependencies") or {}},
            "git_url": art.url,
            "git_commit_sha": art.rev,
        }

    def _role(self, query: dict) -> dict:
        name = f"{query.get('owner__username', [''])[0]}.{query.get('name', [''])[0]}"
        source = self.server.galaxy.sources.get(name)
        results = []
        if source is None:
            self.server.galaxy.unknown.add(name)
        elif m := re.match(r"https://github\.com/([^/]+)/([^/#]+?)(?:\.git)?/?$", source):
            ids = self.server.role_ids
            if name not in ids:
                ids.append(name)
            results = [{
                "id": ids.index(name) + 1, "username": name.split(".")[0], "name": name.split(".")[-1],
                "github_user": m[1], "github_repo": m[2], "github_branch": None,
            }]
        return {"count": len(results), "next": None, "next_link": None, "results": results}

    def _role_versions(self, role_id: int) -> dict | None:
        # From 1, like a database: the client drops a 0 when building URLs.
        if not 0 < role_id <= len(self.server.role_ids):
            return None
        url, _ = split_source(self.server.galaxy.sources[self.server.role_ids[role_id - 1]])
        results = [{"name": tag} for tag in git.tags(git.ls_remote(url))]
        return {"count": len(results), "next": None, "next_link": None, "results": results}


class Shim(ThreadingHTTPServer):
    """`with Shim(GitGalaxy(...)) as shim: use(shim.url)`; loopback only."""

    daemon_threads = True

    def __init__(self, galaxy: GitGalaxy, port: int = 0):
        super().__init__(("127.0.0.1", port), _Handler)
        self.galaxy = galaxy
        self.role_ids: list[str] = []
        self.url = f"http://127.0.0.1:{self.server_port}"

    def __enter__(self) -> Shim:
        threading.Thread(target=self.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        self.shutdown()
        self.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="galaxy2nix-serve",
        description="Serve a git-backed stand-in for galaxy.ansible.com on localhost.",
    )
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(
        "--git-source", action="append", default=[], metavar="NAME=URL[#SUBDIR]",
        help="git repository backing a collection or role (repeatable)",
    )
    args = parser.parse_args(argv)
    try:
        sources = builtin_sources() | parse_source_flags(args.git_source)
    except LockError as e:
        parser.error(str(e))
    with tempfile.TemporaryDirectory(prefix="galaxy2nix-serve-") as tmp:
        with Shim(GitGalaxy(sources, Path(tmp)), args.port) as shim:
            log(f"Serving on {shim.url}; try:\n"
                f"  ansible-galaxy collection install -s {shim.url} community.docker")
            try:
                threading.Event().wait()
            except KeyboardInterrupt:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
