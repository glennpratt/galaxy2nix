# galaxy2nix-lock

Generates `galaxy-lock.json` from an Ansible `requirements.yml`. Collections
are resolved by the real `ansible-galaxy`; see the [main README](../README.md).

```sh
nix run github:glennpratt/galaxy2nix#galaxy2nix-lock
```

Also contains `galaxy2nix-serve`, a git-backed stand-in for
galaxy.ansible.com.

`src/galaxy2nix_lock/collection-sources.json` maps collection names to git
repositories. It was generated from the `repository` field of each collection
manifest in the `ansible` 15.1.0 wheel on PyPI.
