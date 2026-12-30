"""The few git operations we need, all against remotes."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from . import LockError

FULL_SHA = re.compile(r"[0-9a-f]{40}")


def _git(*args: str, cwd: Path | None = None) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise LockError(f"git {' '.join(args)} failed:\n{proc.stderr.strip()}")
    return proc.stdout


def ls_remote(url: str) -> dict[str, str]:
    """Ref name -> commit. Annotated tags are peeled to the commit."""
    refs: dict[str, str] = {}
    peeled: dict[str, str] = {}
    for line in _git("ls-remote", "--", url).splitlines():
        sha, ref = line.split("\t", 1)
        if ref.endswith("^{}"):
            peeled[ref.removesuffix("^{}")] = sha
        else:
            refs[ref] = sha
    return refs | peeled


def tags(refs: dict[str, str]) -> dict[str, str]:
    prefix = "refs/tags/"
    return {r.removeprefix(prefix): s for r, s in refs.items() if r.startswith(prefix)}


def resolve(url: str, version: str | None) -> str:
    """A tag, branch, HEAD or full SHA -> commit SHA."""
    version = version or "HEAD"
    if FULL_SHA.fullmatch(version):
        return version
    refs = ls_remote(url)
    for ref in (f"refs/tags/{version}", f"refs/heads/{version}", version):
        if ref in refs:
            return refs[ref]
    raise LockError(
        f"{url}: no tag or branch named {version!r} "
        "(abbreviated commit SHAs can't be resolved remotely; use the full one)"
    )


def checkout(url: str, rev: str, dest: Path) -> Path:
    """Materialize `rev` in `dest` without .git — byte-for-byte what
    nixpkgs' fetchgit (fetchSubmodules = false) puts in the store."""
    dest.mkdir(parents=True)
    _git("init", "-q", cwd=dest)
    try:
        _git("fetch", "-q", "--depth=1", "--", url, rev, cwd=dest)
    except LockError:
        # Servers may refuse to serve arbitrary SHAs; get everything instead.
        _git("fetch", "-q", "--tags", "--", url, "+refs/heads/*:refs/remotes/origin/*", cwd=dest)
    _git("-c", "advice.detachedHead=false", "checkout", "-q", rev, cwd=dest)
    shutil.rmtree(dest / ".git")
    return dest
