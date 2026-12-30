# The three source types a lock can contain. "galaxy" and "url" are both
# plain tarballs; they are kept apart in the lock only for the reader.
{ lib }:
{ pkgs, name, source }:
{
  galaxy = pkgs.fetchurl { inherit (source) url hash; };

  url = pkgs.fetchurl { inherit (source) url hash; };

  git = pkgs.fetchgit {
    name = lib.strings.sanitizeDerivationName "${name}-source";
    inherit (source) url rev hash;
    # ansible-galaxy doesn't clone submodules either.
    fetchSubmodules = false;
  };
}.${source.type} or (throw "galaxy2nix: ${name}: unknown source type '${source.type}'")
