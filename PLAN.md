# galaxy2nix — plan and findings

## Decisions

- **Drive `ansible-galaxy`, don't reimplement it.** The lock tool installs into
  a scratch directory and reads back the `GALAXY.yml` markers the client
  leaves. The Nix side installs with the same command.
- **Roles are walked here** because `ansible-galaxy role install` leaves no
  trace of where a role came from, and there is no solver to match: first
  mention wins.
- **Role tags are pinned to commits**, hashed as git trees. GitHub's generated
  archives, which the client downloads, are not guaranteed byte-stable.
- **`--check` compares requirements, unlike `pulumi2nix-lock --check`**, which
  regenerates. `uv.lock` fully determines a Pulumi lock; `requirements.yml` has
  ranges, so regenerating would fail CI on every upstream release.
- **`--from-git` never guesses a repository** (name squatting).

## Ideas

- [ ] Compare a Galaxy tarball with its upstream tag at lock time. The survey
      in the README suggests this is quiet for most collections.
- [ ] Keep existing pins when re-locking, with an explicit upgrade option.
- [ ] Authenticated servers (Automation Hub).
- [ ] Report the Python requirements collections declare in
      `meta/execution-environment.yml`.
- [ ] Verification on macOS and aarch64 (only x86_64-linux so far).

## Findings

- Real tags include invalid SemVer (`ansible.utils` 0.0.02). The client aborts
  on the first one it sees, so the stand-in filters them.
- The client drops an ID of 0 when building role URLs, then silently installs
  `master`.
- `ansible-galaxy collection build` lists files in directory order, so
  `FILES.json` varies between filesystems. `mkCollection` sorts it.
- In Nix, `runCommand n { } "a" + "b"` appends to the derivation, not the script.
