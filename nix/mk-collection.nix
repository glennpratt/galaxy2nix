# Install one collection with the real `ansible-galaxy collection install`.
#
# That gives tarballs and git trees the same treatment a normal install would:
# every file in a tarball is checked against its embedded FILES.json, and a
# git tree goes through the collection build step (galaxy.yml, build_ignore,
# generated MANIFEST.json).
#
# This is a runCommand, not mkDerivation, because there must be no fixup
# phase: Ansible recognizes a module's literal `#!/usr/bin/python` and swaps
# in each target host's interpreter. patchShebangs would replace it with a
# store path that doesn't exist over there.
{ lib, fetchSource }:
{ pkgs
, name              # "namespace.collection"
, version
, source            # `source` attrset from the lock
, ansible ? pkgs.ansible # only used to run the install
}:
let
  src = fetchSource { inherit pkgs source; name = "${name}-${version}"; };
  path = lib.replaceStrings [ "." ] [ "/" ] name;

  # The build step lists files in directory order, which varies by filesystem.
  # Sort them (and refresh the checksum of the list) to be reproducible.
  sortManifest = ''
    cd "$out/ansible_collections/${path}"
    jq -S '.files |= sort_by(.name)' FILES.json > "$TMPDIR/files"
    cat "$TMPDIR/files" > FILES.json
    jq --arg sum "$(sha256sum FILES.json | cut -d' ' -f1)" \
      '.file_manifest_file.chksum_sha256 = $sum' MANIFEST.json > "$TMPDIR/manifest"
    cat "$TMPDIR/manifest" > MANIFEST.json
  '';
in
pkgs.runCommand "ansible-collection-${name}-${version}"
{
  nativeBuildInputs = [ ansible pkgs.jq ];
  passthru = { inherit src; };
} ''
  export HOME="$TMPDIR" ANSIBLE_LOCAL_TEMP="$TMPDIR/ansible"
  export ANSIBLE_COLLECTIONS_PATH="$out"
  # nixpkgs' ansible-core carries the whole `ansible` community package on its
  # sys.path; without this the install is skipped as "already installed".
  export ANSIBLE_COLLECTIONS_SCAN_SYS_PATH=false
  mkdir "$out"
  ansible-galaxy collection install --offline --no-deps -p "$out" \
    ${lib.escapeShellArg "${src}${lib.optionalString (source ? subdir) "/${source.subdir}"}"}

  # The lock's name and version are what everything else is keyed on.
  got=$(jq -r '.collection_info | "\(.namespace).\(.name) \(.version)"' \
    "$out"/ansible_collections/*/*/MANIFEST.json)
  if [ "$got" != ${lib.escapeShellArg "${name} ${version}"} ] \
     || [ ! -d "$out/ansible_collections/${path}" ]; then
    echo "galaxy2nix: expected ${name} ${version}, but the source contains $got" >&2
    exit 1
  fi
  ${lib.optionalString (source.type == "git") sortManifest}
''
