{
  description = "galaxy2nix dev flake: uv2nix example and its offline check (dev-only inputs live here, not in consumers' locks)";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
    pyproject-nix = {
      url = "github:pyproject-nix/pyproject.nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    uv2nix = {
      url = "github:pyproject-nix/uv2nix";
      inputs.pyproject-nix.follows = "pyproject-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    pyproject-build-systems = {
      url = "github:pyproject-nix/build-system-pkgs";
      inputs.pyproject-nix.follows = "pyproject-nix";
      inputs.uv2nix.follows = "uv2nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    # Narrow relative-path inputs into the parent repo (Nix >= 2.26), so that
    # changes elsewhere in it don't invalidate anything here.
    galaxy2nix-lib = {
      url = "path:../nix";
      flake = false;
    };
    example-uv = {
      url = "path:../examples/uv";
      flake = false;
    };
  };

  outputs = { self, nixpkgs, pyproject-nix, uv2nix, pyproject-build-systems, galaxy2nix-lib, example-uv }:
    let
      inherit (nixpkgs) lib;
      systems = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
      forAllSystems = f: lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});

      galaxy2nixLib = import galaxy2nix-lib { inherit lib; };

      # examples/uv built with uv2nix + galaxy2nix, like a consumer would.
      exampleFor = pkgs:
        let
          workspace = uv2nix.lib.workspace.loadWorkspace { workspaceRoot = "${example-uv}"; };
          pythonSet =
            (pkgs.callPackage pyproject-nix.build.packages {
              python = pkgs.python313;
            }).overrideScope (lib.composeManyExtensions [
              pyproject-build-systems.overlays.default
              (workspace.mkPyprojectOverlay { sourcePreference = "wheel"; })
            ]);
        in
        galaxy2nixLib.mkAnsibleEnv {
          inherit pkgs;
          pythonEnv = pythonSet.mkVirtualEnv "galaxy2nix-example-uv-env" workspace.deps.default;
          lockFile = "${example-uv}/galaxy-lock.json";
        };
    in
    {
      packages = forAllSystems (pkgs: { example-uv = exampleFor pkgs; });

      checks = forAllSystems (pkgs: {
        e2e-uv = pkgs.runCommand "galaxy2nix-e2e-uv"
          { nativeBuildInputs = [ (exampleFor pkgs) pkgs.jq pkgs.yq-go ]; } ''
          export HOME="$TMPDIR" ANSIBLE_LOCALHOST_WARNING=false
          cd ${example-uv}

          # ansible-core is the one uv.lock pins, not nixpkgs'.
          core=$(yq -p toml -oy '.package[] | select(.name == "ansible-core") | .version' uv.lock)
          ansible --version | grep -F "[core $core]"

          # Both kinds of source are really in play.
          test "$(jq -r '.collections["community.general"].source.type' galaxy-lock.json)" = git
          test "$(jq -r '.collections["community.mongodb"].source.type' galaxy-lock.json)" = galaxy

          ansible-playbook playbook.yml -e out="$TMPDIR"
          grep -q '^works = yes' "$TMPDIR/demo.ini"

          ansible-galaxy collection list --format json \
            | jq -S 'add | map_values(.version)' > "$TMPDIR/got"
          jq -S '.collections | map_values(.version)' galaxy-lock.json > "$TMPDIR/want"
          diff "$TMPDIR/want" "$TMPDIR/got"
          touch $out
        '';
      });
    };
}
