# ligand on tin — DRAFT for Sylvia to read, adapt and apply. Not applied anywhere.
#
# Two services:
#   ligand         system user `ligand`. HTTP API + SSE on 127.0.0.1:8790, owns /var/lib/ligand
#                  (SQLite, hash-chained event log, blobs). Sessions can't write any of it.
#   ligand-worker  runs as ${username}. Executes tool calls the server sends over a unix socket, so sessions
#                  act as Sylvia on tin (real files, git, nix). Accepts only the ligand uid (SO_PEERCRED).
#
# The code comes from a pinned commit of the public GitHub repo into the Nix store: read-only, and an agent
# can't change the server it is recorded by. Updating = bump `rev` + `hash` here and rebuild.
#
# Exposure: add to modules/tailnet-https `services`, e.g.
#   ligand = { port = 8790; extra = "proxy_buffering off; proxy_read_timeout 1h;"; };   # SSE
# so it is tailnet-only like app.intentiondense.net.
#
# First run (as root):
#   sudo -u ligand python3 -I -m ligand init /var/lib/ligand      (via the wrapper below: `ligand-admin init`)
#   edit /var/lib/ligand/config.json: "worker_socket": "/run/ligand-worker/worker.sock", provider key spec
#   ligand-admin add-participant sylvia --kind human               -> key, shown once
{ pkgs, username, ... }:
let
  ligandUid = 3790;  # fixed so the worker can allowlist it; check it's free on tin
  src = pkgs.fetchFromGitHub {
    owner = "intentionallydense";
    repo = "ligand";
    rev = "REPLACE_WITH_COMMIT";
    hash = pkgs.lib.fakeHash;   # first build prints the real hash
  };
  py = "${pkgs.python3}/bin/python3";
  admin = pkgs.writeShellScriptBin "ligand-admin" ''
    cd ${src}/server && exec /run/wrappers/bin/sudo -u ligand ${py} -I -c \
      'import sys; sys.path.insert(0, "."); from ligand.__main__ import main; sys.exit(main())' \
      "$1" /var/lib/ligand "''${@:2}"
  '';
  launcher = mod: args: "${pkgs.writeShellScript "ligand-${mod}" ''
    cd ${src}/server && exec ${py} -I -c \
      'import sys; sys.path.insert(0, "."); import runpy; sys.argv[0] = "${mod}"; runpy.run_module("${mod}", run_name="__main__")' ${args}
  ''}";
in
{
  users.groups.ligand = { };
  users.users.ligand = {
    isSystemUser = true;
    uid = ligandUid;
    group = "ligand";
    home = "/var/lib/ligand";
  };

  environment.systemPackages = [ admin ];

  systemd.services.ligand = {
    description = "ligand server (sessions, log, SSE)";
    after = [ "network-online.target" "ligand-worker.service" ];
    wants = [ "network-online.target" "ligand-worker.service" ];
    wantedBy = [ "multi-user.target" ];
    environment.PYTHONUNBUFFERED = "1";
    path = [ "/run/wrappers" "/run/current-system/sw" ];   # with-secret for the provider key
    serviceConfig = {
      User = "ligand";
      Group = "ligand";
      ExecStart = launcher "ligand" "serve /var/lib/ligand";
      StateDirectory = "ligand";
      StateDirectoryMode = "0700";
      UMask = "0077";
      Restart = "on-failure";
      RestartSec = 5;
      MemoryMax = "1G";
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      NoNewPrivileges = false;   # with-secret uses sudo; drop once the broker replaces it
      ReadWritePaths = [ "/var/lib/ligand" ];
    };
  };

  systemd.services.ligand-worker = {
    description = "ligand worker (runs tool calls as ${username})";
    wantedBy = [ "multi-user.target" ];
    environment.PYTHONUNBUFFERED = "1";
    path = [ "/run/wrappers" "/run/current-system/sw" ];
    serviceConfig = {
      User = username;
      ExecStart = launcher "ligand.worker"
        "--socket /run/ligand-worker/worker.sock --mode 666 --allow-uid ${toString ligandUid}";
      RuntimeDirectory = "ligand-worker";
      RuntimeDirectoryMode = "0711";   # socket 0666 so ligand can connect; SO_PEERCRED uid allowlist is the gate
      Restart = "on-failure";
      RestartSec = 5;
      # Deliberately unsandboxed: this IS Sylvia's shell on tin (DESIGN v2: sessions act as iodide).
      # It cannot reach /var/lib/ligand (0700, owned by ligand).
    };
  };
}
