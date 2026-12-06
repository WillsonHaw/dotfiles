{
  config,
  lib,
  pkgs,
  ...
}:

{
  options = {
    noodles.apps.moonlight.enable = lib.mkEnableOption "Enable Moonlight.";
  };

  config = lib.mkIf config.noodles.apps.moonlight.enable {
    environment.systemPackages = [ pkgs.moonlight-qt ];
  };
}
