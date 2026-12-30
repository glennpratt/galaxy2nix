{
  description = "galaxy2nix — pure Nix Ansible environments driven by requirements.yml";

  # Deliberately the only input: `lib` is pkgs-agnostic.
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";

  outputs = { self, nixpkgs }:
    let
      inherit (nixpkgs) lib;
      systems = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
      forAllSystems = f: lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});

      galaxy2nixLib = import ./nix { inherit lib; };

      exampleFor = pkgs: galaxy2nixLib.mkAnsibleEnv {
        inherit pkgs;
        lockFile = ./examples/basic/galaxy-lock.json;
        extraPythonPackages = ps: [ ps.netaddr ]; # ansible.utils.ipaddr
      };
    in
    {
      lib = galaxy2nixLib;

      packages = forAllSystems (pkgs: rec {
        galaxy2nix-lock = pkgs.python3Packages.buildPythonApplication {
          pname = "galaxy2nix-lock";
          version = "0.1.0";
          pyproject = true;
          src = ./lock;
          build-system = [ pkgs.python3Packages.hatchling ];
          dependencies = [ pkgs.python3Packages.ansible-core pkgs.python3Packages.pyyaml ];
          # Both are run as subprocesses.
          makeWrapperArgs = [ "--prefix" "PATH" ":" (lib.makeBinPath [ pkgs.ansible pkgs.git ]) ];
          # Hermetic: git repositories and the Galaxy stand-in are local.
          nativeCheckInputs = [ pkgs.ansible pkgs.git pkgs.nix ];
          checkPhase = ''
            runHook preCheck
            HOME=$TMPDIR python -m unittest discover -s tests -v
            runHook postCheck
          '';
          __darwinAllowLocalNetworking = true;
          meta.mainProgram = "galaxy2nix-lock";
        };
        default = galaxy2nix-lock;
        example-basic = exampleFor pkgs;
      });

      apps = forAllSystems (pkgs:
        let pkg = self.packages.${pkgs.stdenv.hostPlatform.system}.galaxy2nix-lock;
        in {
          galaxy2nix-lock = { type = "app"; program = lib.getExe pkg; };
          galaxy2nix-serve = { type = "app"; program = lib.getExe' pkg "galaxy2nix-serve"; };
        });

      checks = forAllSystems (pkgs: {
        # Building the package runs the lock tool's tests.
        lock-tests = self.packages.${pkgs.stdenv.hostPlatform.system}.galaxy2nix-lock;

        # Run a playbook against the example lock inside the build sandbox, so
        # any attempt to reach a registry fails.
        e2e-playbook = pkgs.runCommand "galaxy2nix-e2e-playbook"
          { nativeBuildInputs = [ (exampleFor pkgs) pkgs.jq ]; } ''
          export HOME="$TMPDIR" ANSIBLE_LOCALHOST_WARNING=false
          cd ${./examples/basic}

          ansible-playbook playbook.yml -e out="$TMPDIR" | tee "$TMPDIR/log"
          grep -q '^works = yes' "$TMPDIR/demo.ini"

          # Everything in the lock is visible at its locked version.
          ansible-galaxy collection list --format json \
            | jq -S 'add | map_values(.version)' > "$TMPDIR/got"
          jq -S '.collections | map_values(.version)' galaxy-lock.json > "$TMPDIR/want"
          diff "$TMPDIR/want" "$TMPDIR/got"
          jq -r '.roles | to_entries[] | "- \(.key), \(.value.version)"' galaxy-lock.json \
            | while read -r line; do ansible-galaxy role list | grep -qxF -- "$line"; done

          # Files match their manifests, as ansible-galaxy itself sees it.
          ansible-galaxy collection verify --offline \
            $(jq -r '.collections | keys[]' galaxy-lock.json)

          # ...and nothing else is: nixpkgs' ansible-core bundles amazon.aws.
          ansible-doc -t module community.general.ini_file > /dev/null
          if ansible-doc -t module amazon.aws.ec2_instance 2>/dev/null | grep -q EC2; then
            echo "FAIL: an unlocked collection is visible" >&2
            exit 1
          fi

          # Module shebangs must reach target hosts unpatched.
          grep -qx '#!/usr/bin/python' ${(exampleFor pkgs).collectionsPath
            }/ansible_collections/community/general/plugins/modules/ini_file.py

          # The environment can't be modified behind Nix's back.
          if ansible-galaxy collection install --offline ./nope.tar.gz 2>/dev/null; then exit 1; fi
          touch $out
        '';
      });

      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShell {
          packages = [
            (pkgs.python3.withPackages (ps: [ ps.ansible-core ps.pyyaml ]))
            pkgs.git
            pkgs.nixpkgs-fmt
          ];
        };
      });

      formatter = forAllSystems (pkgs: pkgs.nixpkgs-fmt);
    };
}
