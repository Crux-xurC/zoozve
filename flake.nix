{
  description = "zoozve — a local authenticated gate for Citlalpol";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/6201e203d09599479a3b3450ed24fa81537ebc4e";

  outputs = { self, nixpkgs }:
    let
      system = "x86_64-linux";
      pkgs = import nixpkgs { inherit system; };

      zoozve = pkgs.writeShellScriptBin "zoozve" ''
        exec ${pkgs.python3}/bin/python3 ${./bin/zoozve} "$@"
      '';
    in
    {
      packages.${system} = {
        default = zoozve;
        inherit zoozve;
      };

      apps.${system} = {
        default = {
          type = "app";
          program = "${zoozve}/bin/zoozve";
        };
        zoozve = {
          type = "app";
          program = "${zoozve}/bin/zoozve";
        };
      };

      devShells.${system}.default = pkgs.mkShell {
        packages = [ pkgs.python3 zoozve ];

        shellHook = ''
          echo "zoozve development shell"
          echo "  key:   zoozve key"
          echo "  serve: zoozve serve"
        '';
      };
    };
}
