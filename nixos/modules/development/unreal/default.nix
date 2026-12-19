# ut - Unreal Engine project helpers (build, project file generation, clean) for any project.
{
  config,
  lib,
  pkgs,
  ...
}:

let
  ut = pkgs.writers.writePython3Bin "ut" {
    flakeIgnore = [
      "E501"
      "W503"
    ];
  } (builtins.readFile ./ut.py);

  # For `ut gen clangd`. Unwrapped so Nix's include paths don't clash with the --sysroot from
  # Unreal's toolchain, and a wrapper so only clangd (not an unusable bare clang) lands on PATH.
  clangd = pkgs.writeShellScriptBin "clangd" ''
    exec ${pkgs.llvmPackages.clang-unwrapped}/bin/clangd "$@"
  '';
in
{
  options.noodles.development.unreal.enable = lib.mkEnableOption "Unreal Engine project helpers (ut)";

  config = lib.mkIf config.noodles.development.unreal.enable {
    environment.systemPackages = [
      ut
      clangd
    ];
  };
}
