# P4V - Perforce Helix visual client for version control.
{
  config,
  lib,
  pkgs,
  ...
}:

let
  qtwebengine = pkgs.qt6Packages.qtwebengine;

  desktopItem = pkgs.makeDesktopItem {
    name = "p4v";
    desktopName = "P4V";
    genericName = "Perforce Visual Client";
    exec = "p4v";
    icon = "p4v";
    categories = [
      "Development"
      "RevisionControl"
    ];
  };

  p4v = pkgs.runCommand "p4v-wrapped" { nativeBuildInputs = [ pkgs.makeWrapper ]; } ''
    plugins="$(dirname "$(readlink -f ${pkgs.p4v}/bin/p4v)")/../lib/plugins"

    for f in p4admin p4merge p4v p4vc; do
      makeWrapper ${pkgs.p4v}/bin/$f $out/bin/$f \
        --set P4VHOST "env QT_PLUGIN_PATH=$plugins:${pkgs.qt6Packages.qtsvg}/lib/qt-6/plugins" \
        --set QTWEBENGINE_RESOURCES_PATH ${qtwebengine}/resources \
        --set QTWEBENGINE_LOCALES_PATH ${qtwebengine}/qtwebengine_locales \
        --set QTWEBENGINE_PROCESS_PATH ${qtwebengine}/libexec/QtWebEngineProcess
    done

    icons="$(dirname "$(readlink -f ${pkgs.p4v}/bin/p4v)")/../lib/P4VResources/icons"
    install -Dm644 "$icons/p4v.svg" $out/share/icons/hicolor/scalable/apps/p4v.svg
    install -Dm644 ${desktopItem}/share/applications/p4v.desktop $out/share/applications/p4v.desktop
  '';

  pit = pkgs.writers.writePython3Bin "pit" {
    flakeIgnore = [
      "E501"
      "W503"
    ];
  } (builtins.readFile ./pit.py);

  # For `pit gen clangd`. Unwrapped so Nix's include paths don't clash with the --sysroot from
  # Unreal's toolchain, and a wrapper so only clangd (not an unusable bare clang) lands on PATH.
  clangd = pkgs.writeShellScriptBin "clangd" ''
    exec ${pkgs.llvmPackages.clang-unwrapped}/bin/clangd "$@"
  '';
in
{
  options = {
    noodles.apps.p4v.enable = lib.mkEnableOption "Enable P4V.";
  };

  config = lib.mkIf config.noodles.apps.p4v.enable {
    environment.systemPackages = [
      p4v
      pit
      clangd
      pkgs.p4
    ];
  };
}
