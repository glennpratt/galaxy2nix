# galaxy2nix

Pure Nix Ansible environments driven by `requirements.yml`. A sibling of
[pulumi2nix](https://github.com/glennpratt/pulumi2nix).

`ansible-galaxy` has no lock file: version ranges, transitive dependencies and
role tags are resolved again on every install, against a registry that has to
be up at that moment. `galaxy2nix` resolves once, pins every collection and
role by hash, and gives you `ansible-playbook` with exactly those available.

```
[ requirements.yml ] ──galaxy2nix-lock──► [ galaxy-lock.json ] ──mkAnsibleEnv──► wrapped `ansible-*`
                             │
            galaxy.ansible.com, or upstream git tags (--from-git)
```

## Usage

1. Generate `galaxy-lock.json` next to your `requirements.yml`:

   ```sh
   nix run github:glennpratt/galaxy2nix#galaxy2nix-lock
   ```

   Collections are resolved by running the real `ansible-galaxy`, so ranges,
   pre-releases, `source:` and the `server_list` in your `ansible.cfg` mean
   what they always do. Run it again to move to newer versions within your
   ranges.

   In CI, `galaxy2nix-lock --check` exits 1 if `requirements.yml` was edited
   without re-locking. It is offline and ignores new upstream releases.

2. Build the environment:

   ```nix
   {
     inputs.galaxy2nix.url = "github:glennpratt/galaxy2nix";

     outputs = { nixpkgs, galaxy2nix, ... }: {
       packages.x86_64-linux.ansible = galaxy2nix.lib.mkAnsibleEnv {
         pkgs = nixpkgs.legacyPackages.x86_64-linux;
         lockFile = ./galaxy-lock.json;
         # Python libraries your modules and filters import:
         extraPythonPackages = ps: [ ps.netaddr ];
       };
     };
   }
   ```

3. Put it in a dev shell, or `nix run` it. The wrapped commands find everything
   through Ansible's normal search paths, so playbooks don't change.

[examples/basic](examples/basic) is a complete project. `nix flake check` runs
its playbook inside the build sandbox, with no network.

## With uv

If you manage Python with [uv](https://docs.astral.sh/uv/), pass a
[uv2nix](https://github.com/pyproject-nix/uv2nix) environment as `pythonEnv`
instead of using `extraPythonPackages`:

```nix
galaxy2nix.lib.mkAnsibleEnv {
  inherit pkgs;
  pythonEnv = pythonSet.mkVirtualEnv "ansible-python" workspace.deps.default;
  lockFile = ./galaxy-lock.json;
};
```

`uv.lock` then pins ansible-core and Python libraries, and `galaxy-lock.json`
pins collections and roles. This is also how to get an ansible-core version
that nixpkgs doesn't have.

- Depend on `ansible-core`, not `ansible`, which bundles its own collections.
- Run the wrapped commands, not `uv run ansible-playbook`: uv's own `.venv`
  doesn't know about the locked collections.

[examples/uv](examples/uv) does this, with collections from git and Galaxy side
by side; [dev/flake.nix](dev/flake.nix) has the full uv2nix setup and an offline
check (`nix flake check ./dev`).

## Without Galaxy: `--from-git`

```sh
galaxy2nix-lock --from-git
```

This never contacts Galaxy. It starts a small local server that speaks the
Galaxy API but takes its content from upstream git tags, and points the real
`ansible-galaxy` resolver at it. The lock then pins git commits, and Nix builds
the collections from source.

Use it when the registry is down, or when you would rather trust the upstream
repository. Galaxy was offline from 26 December 2026 following a reported
[compromise](https://www.stepsecurity.io/blog/ansible-galaxy-compromise-what-we-verified-how-to-check-exposure).
A lock protects you from content changing *after* you lock it; it can't tell you
that what you locked was good.

Repositories for the 92 collections in the `ansible` community package are
built in. For anything else, including every role, name the repository in
`galaxy-sources.yml` next to your requirements:

```yaml
geerlingguy.ntp: https://github.com/geerlingguy/ansible-role-ntp
acme.widgets: https://git.example.com/ansible/monorepo#collections/widgets
```

Names without a known repository are an error, never a guess: owning a Galaxy
namespace doesn't mean owning the GitHub account of the same name.

**How close is it to the real thing?** Each of those 92 collections was rebuilt
from its git tag and compared with the Galaxy-published copy in the `ansible`
15.1.0 wheel, by file checksum:

| Result | Collections |
| --- | --- |
| Every file identical | 66 |
| Some files differ | 17 |
| Can't be built from git | 9 |

The differences are mostly changelogs, CI files and stray build output, but
some are in shipped content (`check_point.mgmt`, `dellemc.openmanage`,
`netapp.ontap`). The last group has no matching tag, or generates `galaxy.yml`
at release time; `openstack.cloud` is counted there only because its host
wasn't reachable for the test.

`galaxy2nix-serve` runs the same server standalone, for a plain
`ansible-galaxy collection install -s http://127.0.0.1:8080 community.docker`.

## What can be locked

Entries can be mixed freely in one file. A collection taken from git, such as a
fork, also satisfies other collections' dependencies on it.

| `requirements.yml` entry | Locked as |
| --- | --- |
| Collection from Galaxy or a compatible server | tarball, with the server's sha256 |
| Collection from `git+https://…`, optionally `#subdir` | commit |
| Collection from a tarball URL | tarball |
| Role from Galaxy | commit in the GitHub repository Galaxy points to |
| Role from git, or a tarball URL | commit, or tarball |

Local paths are rejected; keep in-repo content in `roles/` or `collections/`
next to the playbook, where Ansible finds it without installing. Servers that
need a token, Mercurial roles and signature verification aren't supported.

## Library API (`galaxy2nix.lib`)

| Function | Purpose |
| --- | --- |
| `mkAnsibleEnv { pkgs, lockFile, extraPythonPackages?, pythonEnv?, runtimeInputs?, name? }` | lock file → wrapped `ansible*` commands |
| `mkCollection { pkgs, name, version, source, ansible? }` | one collection from a lock entry |
| `mkRole { pkgs, name, version, source }` | one role from a lock entry |
| `loadLock lockFile` | parse/validate a `galaxy-lock.json` |

## Notes & gotchas learned the hard way

- **nixpkgs' `ansible-core` contains ~90 collections.** It depends on the
  `ansible` community package, so a playbook can use collections you never
  locked. The wrapper sets `ANSIBLE_COLLECTIONS_SCAN_SYS_PATH=false`.
- **Module shebangs must not be patched.** Ansible replaces a literal
  `#!/usr/bin/python` with each target host's interpreter. `patchShebangs`
  would turn it into a store path that doesn't exist there.
- **The wrapper overrides `collections_path` and `roles_path` in
  `ansible.cfg`.** Content next to the playbook is still found.
- **Resolution honours `requires_ansible`** using the ansible-core the lock
  tool was built with, not the one in your environment.
