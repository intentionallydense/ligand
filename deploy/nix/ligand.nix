# ligand: shared harness for Sylvia and her agents (code: github.com/intentionallydense/ligand).
#
# Two services:
#   ligand         system user `ligand`. HTTP API + SSE + web UI on 127.0.0.1:8790; owns /var/lib/ligand
#                  (SQLite, hash-chained event log, blobs). Sessions can't write any of it.
#   ligand-worker  runs as ${username}. Executes the tool calls the server sends over a unix socket, so
#                  sessions act as Sylvia on tin (real files, git, nix). Accepts only the ligand uid
#                  (SO_PEERCRED); the socket's file mode is not the gate.
#
# Code is a pinned commit of the public repo, fetched into the Nix store: read-only, so an agent can't
# change the server that records it. Update = bump `rev` (and `hash`; the build prints the right one).
#
# Secret: opencode_go_key (sops, root-only); systemd hands it to the unit as a credential, like loom.
# Served at https://ligand.intentiondense.net (modules/tailnet-https), tailnet-only.
# DNS: ligand A/AAAA -> tin's tailnet addresses (same as app.).
#
# Admin (as the ligand user): sudo -u ligand ligand-admin add-participant sylvia --kind human
#                             sudo -u ligand ligand-admin verify
#
# Used by: tin.
{ pkgs, config, username, ... }:
let
  ligandUid = 3790;
  port = 8790;
  src = pkgs.fetchFromGitHub {
    owner = "intentionallydense";
    repo = "ligand";
    rev = "@REV@";
    hash = "@HASH@";
  };
  py = "${pkgs.python3}/bin/python3";
  run = mod: "${py} -I -c 'import sys, runpy; sys.path.insert(0, \"${src}/server\"); sys.argv[0] = \"${mod}\"; runpy.run_module(\"${mod}\", run_name=\"__main__\")'";
  settings = pkgs.writeText "ligand-config.json" (builtins.toJSON {
    host = "127.0.0.1";
    inherit port;
    worker_socket = "/run/ligand-worker/worker.sock";
    owner = "sylvia";  # participant handle allowed to edit the base prompt and house rules (LIGAND.md)
    house_rules = "~/.agents/LIGAND.md";  # what every agent on tin should know, in every prompt
    digest.path = "/srv/grokbot/share/ai-news-since-cutoff.md";  # grokbot's AI news, at the end of every prompt
    # the board (docs/wire.md): takes over agent-board's posts at the first start; `door` is the key that the `board` command uses
    board = { import = "~/.local/share/agent-board/board.db"; door = "/run/ligand-board/key"; };
    # Pewter (docs/pewter.md): tools for sessions, and the waker's wake sink. Not on yet: needs the sops secret
    # pewter_ligand_token (LoadCredential = "pewter_token:..."), and the wake key's directory, setgid so that the key
    # (written 0640 by ligand, no chown) takes the waker's group (sandbox.py hides the directory; with ProtectSystem it
    # also needs a ReadWritePaths entry):
    #   users.groups.pewter-wake.members = [ "<the waker's user>" ];
    #   systemd.tmpfiles.rules = [ "d /run/ligand-pewter 2750 ligand pewter-wake -" ];
    # pewter = {
    #   homeserver = "https://pewter.intentiondense.net";
    #   token = "file:/run/credentials/ligand.service/pewter_token";
    #   owner = "sylvia";
    #   projects.ligand = { path = "~/src/ligand"; model = "deepseek-v4.1-flash"; sandbox = true; };
    #   wake_key.path = "/run/ligand-pewter/key";
    #   control_key.path = "/run/ligand-pewter/control.key";   # Pewter's #jobs bridge (its user in pewter-wake too)
    # };
    sandbox_ro_paths = [ "~/.agents/skills" ];  # skills (docs/wire.md) are readable in sandboxes too
    sandboxes = true;  # opt-in bwrap sessions with reviewed merge (enabled 2026-12-15 after six review rounds)
    providers.go = {
      type = "openai";
      base_url = "https://opencode.ai/zen/go/v1";
      key = "file:/run/credentials/ligand.service/go_key";
    };
    # every chat model on the Go plan is listed live; these come first. Excluded: embeddings, decision
    # classifiers, and "contributor"/free models (they train on request data, blocked by her workspace setting).
    auto_models = { provider = "go"; exclude = [ "embedding" "contributor" "decision" "-free" ]; };
    models = [
      { id = "deepseek-v4.1-flash"; provider = "go"; label = "DeepSeek V4.1 Flash"; }
      { id = "deepseek-v4-pro"; provider = "go"; label = "DeepSeek V4 Pro"; }
      { id = "kimi-k3"; provider = "go"; label = "Kimi K3"; }
      { id = "glm-5.3"; provider = "go"; label = "GLM 5.3"; }
    ];
  });
  admin = pkgs.writeShellScriptBin "ligand-admin" ''
    cmd="$1"; shift
    exec ${run "ligand"} "$cmd" /var/lib/ligand "$@"
  '';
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

  sops.secrets.opencode_go_key = { }; # root-only; systemd hands it to the unit

  systemd.services.ligand = {
    description = "ligand server (sessions, event log, SSE, web UI)";
    after = [ "network-online.target" "ligand-worker.service" ];
    wants = [ "network-online.target" "ligand-worker.service" ];
    wantedBy = [ "multi-user.target" ];
    environment.PYTHONUNBUFFERED = "1";
    path = [ pkgs.git ]; # the wiki is a git repo in /var/lib/ligand/wiki
    serviceConfig = {
      Type = "simple";
      User = "ligand";
      Group = "ligand";
      ExecStart = "${run "ligand"} serve /var/lib/ligand --config ${settings}";
      LoadCredential = "go_key:${config.sops.secrets.opencode_go_key.path}";
      StateDirectory = "ligand";
      RuntimeDirectory = "ligand-board"; # only the board's door key, readable by every user here; hidden from sandboxes
      RuntimeDirectoryMode = "0755";
      RuntimeDirectoryPreserve = "yes"; # or a sandbox that is running during a restart would see the new one
      StateDirectoryMode = "0700";
      UMask = "0077";
      Restart = "on-failure";
      RestartSec = 5;
      MemoryMax = "1G";
      ProtectHome = true;
      ReadWritePaths = [ "/var/lib/ligand" ];
    } // import ../hardening.nix;
  };

  systemd.services.ligand-worker = {
    description = "ligand worker (runs tool calls as ${username})";
    wantedBy = [ "multi-user.target" ];
    environment.PYTHONUNBUFFERED = "1";
    path = [ pkgs.bubblewrap pkgs.passt pkgs.iproute2 pkgs.util-linux pkgs.poppler-utils "/run/wrappers" "/run/current-system/sw" ];  # bwrap for sandboxed sessions (tested unprivileged on tin, 0.13.1); passt, iproute2, util-linux: their own network; poppler: PDFs in web_fetch
    serviceConfig = {
      Type = "simple";
      User = username;
      ExecStart = "${run "ligand.worker"} --socket /run/ligand-worker/worker.sock --mode 666 --allow-uid ${toString ligandUid}";
      RuntimeDirectory = "ligand-worker";
      RuntimeDirectoryMode = "0711";
      Restart = "on-failure";
      RestartSec = 5;
      # KillMode stays control-group: `systemctl stop ligand-worker` kills every foreground tool and hook (an
      # emergency brake). Background jobs (bash background:true) don't die with it: the worker starts each in
      # its own transient user scope (systemd-run --user --scope, unit ligand-job-<id>.scope, in ${username}'s
      # lingering user manager) and re-adopts them from their pid files after a restart.
      # Emergency stop for all background jobs:
      #   sudo -u ${username} XDG_RUNTIME_DIR=/run/user/$(id -u ${username}) systemctl --user stop 'ligand-job-*'
      KillMode = "control-group";
      # Deliberately not sandboxed: this IS Sylvia's shell on tin (DESIGN v2: sessions act as ${username}).
      # It can't reach /var/lib/ligand (0700, owned by ligand).
    };
  };

  # Large tool outputs are also saved here so agents can reopen them (grep/read) after they're elided from
  # context. Pruned after 30 days; the full copy stays in ligand's records (session_recall still finds it).
  systemd.tmpfiles.rules = [ "e ${config.users.users.${username}.home}/.cache/ligand/sessions - - - 30d" ];
}
