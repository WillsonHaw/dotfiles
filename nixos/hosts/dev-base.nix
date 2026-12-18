# Shared "dev" role — headless remote dev box accessed via VSCode SSH.
# Per-machine entries under hosts/dev-*/ import this and add their own
# hardware-configuration, hostname, stateVersion, boot loader, and any
# machine-specific service flags (nginx, postgres, etc.).
{
  config,
  lib,
  pkgs,
  ...
}:

{
  imports = [
    ./common.nix
  ];

  zramSwap.enable = true;

  # Headless by default. Hosts that combine this role with a desktop env
  # (e.g. a dev laptop) can override `noodles.desktops.environment`.
  noodles.desktops.environment = lib.mkDefault null;
  noodles.services.vscode-server.enable = true;

  # Docker for containerized dev workflows.
  virtualisation.docker.enable = true;
  users.users.${config.noodles.user}.extraGroups = [
    "docker"
    "kvm"
  ];

  # Common dev ports
  networking.firewall = {
    allowedTCPPorts = [
      3333
      5173
      5037
      5555
      5901
      6080
    ];
    allowedTCPPortRanges = [
      {
        from = 3000;
        to = 3010;
      }
      {
        from = 3200;
        to = 3210;
      }
      {
        from = 8000;
        to = 8010;
      }
      {
        from = 8080;
        to = 8090;
      }
      {
        from = 5099;
        to = 5110;
      }
      {
        from = 5200;
        to = 5250;
      }
    ];
    trustedInterfaces = [ "docker0" ];
  };

  services.envfs = {
    enable = true;
    extraFallbackPathCommands = "ln -s ${pkgs.bash}/bin/bash $out/bash";
  };

  environment.systemPackages = with pkgs; [
    gh
    ripgrep
    fd
    fzf
    bat
    eza
    lsof
    nixd
    direnv
    nix-direnv
  ];

  home-manager.users.${config.noodles.user} = {
    programs.direnv = {
      enable = true;
      nix-direnv.enable = true;
    };
  };
}
