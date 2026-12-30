# The main user-facing builder: galaxy-lock.json -> ansible commands that can
# see exactly the locked collections and roles.
{ lib, loadLock, mkCollection, mkRole }:
{ pkgs
, lockFile                          # path to galaxy-lock.json
, extraPythonPackages ? (_: [ ])    # ps: [ ... ] — libraries modules/filters need
, pythonEnv ? pkgs.python3.withPackages # or bring your own, e.g. a uv2nix venv
    (ps: [ ps.ansible-core ] ++ extraPythonPackages ps) # containing ansible-core
, runtimeInputs ? [ ]               # extra tools for PATH (sshpass, sops, ...)
, name ? "ansible"
}:
let
  lock = loadLock lockFile;

  collections = lib.mapAttrs
    (fqcn: c: mkCollection { inherit pkgs; name = fqcn; inherit (c) version source; })
    lock.collections;

  roles = lib.mapAttrs
    (roleName: r: mkRole { inherit pkgs; name = roleName; inherit (r) version source; })
    lock.roles;

  collectionsPath = pkgs.linkFarm "ansible-collections" (lib.mapAttrsToList
    (fqcn: drv:
      let path = "ansible_collections/${lib.replaceStrings [ "." ] [ "/" ] fqcn}";
      in { name = path; path = "${drv}/${path}"; })
    collections);

  rolesPath = pkgs.linkFarm "ansible-roles"
    (lib.mapAttrsToList (n: drv: { name = n; path = drv; }) roles);
in
pkgs.runCommand name
{
  nativeBuildInputs = [ pkgs.makeWrapper ];
  passthru = { inherit collections roles collectionsPath rolesPath pythonEnv; };
  meta.mainProgram = "ansible-playbook";
} ''
  # Setting the search paths replaces the ~/.ansible and /etc/ansible defaults,
  # so nothing unlocked is picked up from the machine. Content next to the
  # playbook (roles/, collections/) is always searched by Ansible regardless.
  # The store path comes first, so `ansible-galaxy install` fails instead of
  # quietly adding to it.
  #
  # SCAN_SYS_PATH: nixpkgs' ansible-core depends on the `ansible` community
  # package, so ~90 collections nobody locked would otherwise be importable.
  for cmd in ${pythonEnv}/bin/ansible*; do
    makeWrapper "$cmd" "$out/bin/$(basename "$cmd")" \
      --set ANSIBLE_COLLECTIONS_SCAN_SYS_PATH false \
      --prefix ANSIBLE_COLLECTIONS_PATH : ${collectionsPath} \
      --prefix ANSIBLE_ROLES_PATH : ${rolesPath} \
      ${lib.optionalString (runtimeInputs != [ ]) "--prefix PATH : ${lib.makeBinPath runtimeInputs}"}
  done
''
