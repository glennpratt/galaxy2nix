"""Hash a directory the way Nix does (NAR serialization + sha256).

Lets the lock tool emit fetchgit-compatible hashes without shelling out to
nix, so it also runs in CI images and sandboxes that don't have one.
"""

from __future__ import annotations

import base64
import hashlib
import os
import stat
from pathlib import Path


def sri(digest: bytes) -> str:
    return "sha256-" + base64.b64encode(digest).decode()


def nar_hash(path: Path) -> str:
    digest = hashlib.sha256()

    def put(*items: bytes) -> None:
        for data in items:
            digest.update(len(data).to_bytes(8, "little"))
            digest.update(data)
            digest.update(b"\0" * (-len(data) % 8))

    def node(p: bytes) -> None:
        mode = os.lstat(p).st_mode
        put(b"(", b"type")
        if stat.S_ISLNK(mode):
            put(b"symlink", b"target", os.readlink(p))
        elif stat.S_ISDIR(mode):
            put(b"directory")
            for name in sorted(os.listdir(p)):
                put(b"entry", b"(", b"name", name, b"node")
                node(os.path.join(p, name))
                put(b")")
        else:
            put(b"regular")
            if mode & stat.S_IXUSR:
                put(b"executable", b"")
            with open(p, "rb") as f:
                put(b"contents", f.read())
        put(b")")

    put(b"nix-archive-1")
    node(os.fsencode(path))
    return sri(digest.digest())
