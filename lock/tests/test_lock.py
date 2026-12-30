"""End-to-end tests against the real ansible-galaxy client, with local git
repositories as upstreams and the shim standing in for galaxy.ansible.com."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from galaxy2nix_lock import cli, git, shim
from galaxy2nix_lock.nar import nar_hash

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
}


def run_git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                          text=True, env={**os.environ, **GIT_ENV}).stdout.strip()


def commit(repo: Path, files: dict[str, str], tag: str | None = None) -> str:
    """Commit `files` (creating the repo if needed) and optionally tag it."""
    if not repo.exists():
        repo.mkdir(parents=True)
        run_git(repo, "init", "-q", "-b", "main")
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "--allow-empty", "-m", "x")
    if tag:
        run_git(repo, "tag", "-a", tag, "-m", tag)  # annotated: must be peeled
    return run_git(repo, "rev-parse", "HEAD")


def collection(fqcn: str, version: str, deps: dict | None = None, prefix: str = "") -> dict:
    ns, name = fqcn.split(".")
    meta = {"namespace": ns, "name": name, "version": version, "readme": "README.md",
            "authors": ["t"], "dependencies": deps or {}}
    return {
        f"{prefix}galaxy.yml": yaml.safe_dump(meta),
        f"{prefix}README.md": f"{fqcn} {version}\n",
        f"{prefix}meta/runtime.yml": "requires_ansible: '>=2.9'\n",
    }


def role(deps: list | None = None) -> dict:
    return {"meta/main.yml": yaml.safe_dump({"dependencies": deps or []}),
            "tasks/main.yml": "[]\n"}


class LockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repos = self.tmp / "repos"
        self.project = self.tmp / "project"
        self.project.mkdir()
        self.sources: dict[str, str] = {}
        self.enterContext(mock.patch.object(shim, "builtin_sources", lambda: {}))
        self.enterContext(mock.patch.object(cli, "builtin_sources", lambda: {}))
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.tmp)}))

    def publish(self, fqcn, version, deps=None, tag=None):
        self.sources[fqcn] = f"file://{self.repos / fqcn}"
        return commit(self.repos / fqcn, collection(fqcn, version, deps), tag or version)

    def lock(self, requirements, *args, expect=0):
        (self.project / "requirements.yml").write_text(yaml.safe_dump(requirements))
        (self.project / "galaxy-sources.yml").write_text(yaml.safe_dump(self.sources))
        self.err = io.StringIO()
        with contextlib.redirect_stderr(self.err):
            code = cli.main(["-r", str(self.project / "requirements.yml"), *args])
        self.assertEqual(code, expect, self.err.getvalue())
        path = self.project / "galaxy-lock.json"
        return json.loads(path.read_text()) if path.exists() else None

    def versions(self, lock, kind="collections"):
        return {k: v["version"] for k, v in lock[kind].items()}

    # -- resolution through the shim --

    def test_from_git_resolves_ranges_and_transitive_dependencies(self):
        self.publish("acme.base", "1.0.0")
        rev = self.publish("acme.base", "1.5.0", tag="v1.5.0")
        self.publish("acme.base", "2.0.0")
        self.publish("acme.app", "3.0.0", {"acme.base": ">=1.0.0,<2.0.0"})
        lock = self.lock({"collections": ["acme.app"]}, "--from-git")
        self.assertEqual(self.versions(lock), {"acme.app": "3.0.0", "acme.base": "1.5.0"})
        self.assertEqual(lock["collections"]["acme.base"]["source"], {
            "type": "git", "url": self.sources["acme.base"], "rev": rev,
            "hash": nar_hash(git.checkout(self.sources["acme.base"], rev, self.tmp / "co")),
        })

    def test_prereleases_and_non_semver_tags_are_not_picked(self):
        self.publish("acme.base", "1.0.0")
        self.publish("acme.base", "1.1.0-beta.1")
        commit(self.repos / "acme.base", {}, "9.0.09")  # leading zero: not SemVer
        commit(self.repos / "acme.base", {}, "nightly")
        lock = self.lock({"collections": ["acme.base"]}, "--from-git")
        self.assertEqual(self.versions(lock), {"acme.base": "1.0.0"})

    def test_pagination(self):
        # The client asks for pages of 100.
        first = self.publish("acme.base", "0.0.1")
        repo = self.repos / "acme.base"
        for n in range(2, 150):
            run_git(repo, "tag", f"0.1.{n}", first)
        self.publish("acme.base", "0.0.2")
        lock = self.lock({"collections": [{"name": "acme.base", "version": "<0.1.0"}]},
                         "--from-git")
        self.assertEqual(self.versions(lock), {"acme.base": "0.0.2"})

    def test_unknown_source_is_reported_not_guessed(self):
        self.publish("acme.app", "1.0.0", {"acme.mystery": "*"})
        self.lock({"collections": ["acme.app"]}, "--from-git", expect=1)
        self.assertIn("acme.mystery: https://github.com/...", self.err.getvalue())

    def test_tag_that_disagrees_with_galaxy_yml(self):
        self.publish("acme.app", "1.0.0", tag="1.0.1")
        self.lock({"collections": ["acme.app"]}, "--from-git", expect=1)
        self.assertIn("declares 'acme.app 1.0.0' instead", self.err.getvalue())

    # -- the registry path, with the shim playing galaxy.ansible.com --

    def test_registry_mode_locks_tarballs(self):
        self.publish("acme.base", "1.0.0")
        self.publish("acme.app", "1.0.0", {"acme.base": "*"})
        with shim.Shim(shim.GitGalaxy(self.sources, self.tmp / "srv")) as server:
            lock = self.lock({"collections": ["acme.app"]}, "--server", server.url)
            source = lock["collections"]["acme.base"]["source"]
            self.assertEqual(source["type"], "galaxy")
            body = cli.http_get(source["url"])
        self.assertEqual(source["hash"], cli.sri(cli.hashlib.sha256(body).digest()))

    def test_registry_roles_go_through_v1_api(self):
        self.sources["bob.web"] = "https://github.com/bobcorp/ansible-role-web"
        repo = self.repos / "bobcorp/ansible-role-web"
        commit(repo, role(), "1.9.0")
        rev = commit(repo, role(), "1.10.0")  # latest, though not by string order
        local = f"file://{self.repos}"
        real = git.ls_remote
        with (
            mock.patch.object(cli, "GITHUB", local),
            mock.patch.object(git, "ls_remote",
                              lambda u: real(u.replace("https://github.com", local))),
            shim.Shim(shim.GitGalaxy(self.sources, self.tmp / "srv")) as server,
        ):
            lock = self.lock({"roles": ["bob.web"]}, "--server", server.url)
        self.assertEqual(self.versions(lock, "roles"), {"bob.web": "1.10.0"})
        self.assertEqual(lock["roles"]["bob.web"]["source"]["rev"], rev)

    def test_shim_serves_roles_to_the_real_client(self):
        self.sources["bob.web"] = "https://github.com/bobcorp/ansible-role-web"
        with (
            mock.patch.object(git, "ls_remote", lambda u: {"refs/tags/1.9.0": "0" * 40,
                                                           "refs/tags/1.10.0": "1" * 40}),
            shim.Shim(shim.GitGalaxy(self.sources, self.tmp / "srv")) as server,
        ):
            # Role content comes from GitHub itself, so stop short of that: for
            # a version that doesn't exist, the client prints those that do.
            proc = subprocess.run(
                ["ansible-galaxy", "role", "install", "-s", server.url,
                 "-p", str(self.tmp / "roles"), "bob.web,7.7.7"],
                capture_output=True, text=True)
        output = " ".join((proc.stdout + proc.stderr).split())
        self.assertIn("(7.7.7) of bob.web was not found", output)
        self.assertIn("1.10.0", output)

    # -- direct sources --

    def test_direct_git_entries(self):
        repo = self.repos / "mono"
        rev = commit(repo, collection("acme.one", "1.0.0", prefix="sub/one/")
                     | collection("acme.two", "2.0.0", prefix="sub/two/"), "release")
        url = f"file://{repo}"
        lock = self.lock({"collections": [
            {"name": f"git+{url}#/sub/one", "version": "release"}]}, "--from-git")
        self.assertEqual(lock["collections"]["acme.one"]["source"]["rev"], rev)
        self.assertEqual(lock["collections"]["acme.one"]["source"]["subdir"], "sub/one")
        # A directory of collections yields all of them.
        lock = self.lock({"collections": [
            {"name": f"{url}#sub", "type": "git", "version": "main"}]}, "--from-git")
        self.assertEqual(self.versions(lock), {"acme.one": "1.0.0", "acme.two": "2.0.0"})

    def test_direct_git_entry_satisfies_dependencies(self):
        self.publish("acme.app", "1.0.0", {"acme.base": ">=1.0.0"})
        commit(self.repos / "fork", collection("acme.base", "1.2.3"))
        lock = self.lock({"collections": [
            "acme.app", {"source": f"file://{self.repos / 'fork'}", "type": "git"}]},
            "--from-git")
        self.assertEqual(self.versions(lock), {"acme.app": "1.0.0", "acme.base": "1.2.3"})
        self.assertIn("/fork", lock["collections"]["acme.base"]["source"]["url"])

    def test_direct_url_entry(self):
        self.publish("acme.base", "1.0.0")
        with shim.Shim(shim.GitGalaxy(self.sources, self.tmp / "srv")) as server:
            url = f"{server.url}{shim.ARTIFACTS}/acme-base-1.0.0.tar.gz"
            lock = self.lock({"collections": [url]}, "--from-git")
        self.assertEqual(lock["collections"]["acme.base"]["source"]["url"], url)
        self.assertEqual(lock["collections"]["acme.base"]["source"]["type"], "url")

    def test_local_entries_are_rejected(self):
        self.lock({"collections": [{"name": "./here", "type": "dir"}]}, expect=1)
        self.assertIn("can't be locked", self.err.getvalue())

    # -- roles --

    def test_roles_first_mention_wins_and_dependencies_follow(self):
        self.sources["bob.dep"] = f"file://{self.repos / 'dep'}"
        commit(self.repos / "dep", role(), "1.0.0")
        commit(self.repos / "dep", role(), "2.0.0")
        commit(self.repos / "web", role([{"role": "bob.dep", "version": "2.0.0"}, "sibling"]))
        lock = self.lock({"roles": [
            {"src": f"git+file://{self.repos / 'web'}", "name": "web"},
            {"name": "bob.dep", "version": "1.0.0"}]}, "--from-git")
        self.assertEqual(lock["roles"]["bob.dep"]["version"], "1.0.0")
        self.assertEqual(set(lock["roles"]), {"web", "bob.dep"})  # "sibling" is local

    def test_role_name_cannot_escape(self):
        self.lock([{"src": "git+file:///x", "name": "../../evil"}], expect=1)
        self.assertIn("not usable as a directory name", self.err.getvalue())

    # -- lock file handling --

    def test_check(self):
        self.publish("acme.base", "1.0.0")
        reqs = {"collections": ["acme.base"]}
        self.lock(reqs, "--check", expect=1)
        self.lock(reqs, "--from-git")
        self.publish("acme.base", "1.1.0")  # an upstream release isn't drift
        self.lock(reqs, "--check")
        self.lock({"collections": [{"name": "acme.base", "version": "1.1.0"}]},
                  "--check", expect=1)


@unittest.skipUnless(shutil.which("nix-hash"), "needs nix")
class NarTest(unittest.TestCase):
    def test_matches_nix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "t"
            (root / "dir/empty").mkdir(parents=True)
            (root / "dir/zero").write_bytes(b"")
            (root / "eight").write_bytes(b"12345678")
            (root / "ünï-code").write_text("x")
            (root / "run").write_text("#!/bin/sh\n")
            (root / "run").chmod(0o755)
            (root / "link").symlink_to("dir/../nowhere")
            want = subprocess.run(
                ["nix-hash", "--type", "sha256", "--sri", str(root)],
                check=True, capture_output=True, text=True).stdout.strip()
            self.assertEqual(nar_hash(root), want)


if __name__ == "__main__":
    unittest.main()
