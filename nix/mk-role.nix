# Lay out one role the way `ansible-galaxy role install` would, including the
# marker file that lets `ansible-galaxy role list` report its version.
# No fixup phase, for the reason given in mk-collection.nix.
{ lib, fetchSource }:
{ pkgs, name, version, source }:
let
  src = fetchSource { inherit pkgs source name; };
  info = pkgs.writeText "galaxy_install_info" ''
    install_date: Thu Jan  1 00:00:00 1970
    version: ${builtins.toJSON version}
  '';
in
pkgs.runCommand (lib.strings.sanitizeDerivationName "ansible-role-${name}-${version}")
{
  passthru = { inherit src; };
} ''
  tree=${src}
  if [ -f "$tree" ]; then
    mkdir tree
    tar -xf "$tree" -C tree
    tree=tree
  fi

  # The shallowest meta/main.yml marks the root (archives add a top-level dir).
  meta=$(find "$tree" -path '*/meta/main.y*ml' -printf '%d %p\n' | sort -n | head -n1 | cut -d' ' -f2-)
  if [ -z "$meta" ]; then
    echo "galaxy2nix: role ${name} has no meta/main.yml" >&2
    exit 1
  fi
  cp -r --no-preserve=ownership "$(dirname "$(dirname "$meta")")" "$out"
  chmod -R u+w "$out"
  cp ${info} "$out/meta/.galaxy_install_info"
''
