#!/bin/sh
# Agent Bench container entrypoint.
#
# Starts as root ONLY to fix ownership of the workspace/config volumes,
# then drops to the unprivileged `agentbench` user (uid 10001) for the
# app itself. This matters because docker-compose bind-mounts the host
# ./workspace folder: its files are owned by the host user, so the
# container user often cannot write them (and a stale Docker Desktop
# bind mount can fail even to list, which used to crash Python imports
# when /app/workspace was also on PYTHONPATH — it no longer is).
set -u

WS="${AGENTBENCH_WORKSPACE:-/app/workspace}"
CFG_FILE="${AGENTBENCH_ENGINE_CONFIG:-/app/.agentbench/engine_config.json}"
CFG_DIR=$(dirname "$CFG_FILE")

fail_plain() {
  echo "" >&2
  echo "ERROR: Agent Bench cannot read/write its workspace:" >&2
  echo "  $WS" >&2
  echo "" >&2
  echo "This is usually a stale Docker bind mount or ownership problem," >&2
  echo "not an app bug. To recover without deleting your files:" >&2
  echo "  1. Make sure the host ./workspace folder exists beside" >&2
  echo "     docker-compose.yml and is readable/writable." >&2
  echo "  2. Recreate the container (keeps workspace + config volume):" >&2
  echo "       docker compose down" >&2
  echo "       docker compose up --build" >&2
  echo "  3. On Docker Desktop, if it persists, restart Docker Desktop" >&2
  echo "     (stale file-sharing mount), then repeat step 2." >&2
  echo "  4. Linux ownership: sudo chown -R 10001:10001 ./workspace" >&2
  echo "Do NOT run 'docker compose down -v' unless you intend to delete" >&2
  echo "the Engine config volume (saved API keys)." >&2
  exit 1
}

# A stale bind mount fails here, plainly, instead of mid-import.
mkdir -p "$WS" "$CFG_DIR" "${AGENTBENCH_STATE_DIR:-/app/state}" 2>/dev/null || fail_plain
# PulseAudio/Xauthority runtime: private dir owned by the app user, or
# pa_context_connect() fails and Xlib warns about xauthority details.
RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/agentbench-runtime}"
mkdir -p "$RUNTIME_DIR" 2>/dev/null || true
chmod 700 "$RUNTIME_DIR" 2>/dev/null || true
export HOME="${HOME:-/home/agentbench}"
# Real MIT-MAGIC-COOKIE entry, not an empty file: python-xlib warns
# "no xauthority details available" for an empty Xauthority, and Qt/X
# clients can hang initializing without a cookie for the display.
make_xauth() {
  # $1 = command prefix runner is handled by caller via env vars
  touch "$RUNTIME_DIR/Xauthority" 2>/dev/null || return 0
  chmod 600 "$RUNTIME_DIR/Xauthority" 2>/dev/null || true
  if command -v xauth >/dev/null 2>&1; then
    cookie=$(head -c 16 /dev/urandom 2>/dev/null | od -An -tx1 | tr -d ' \n')
    if [ -n "$cookie" ]; then
      xauth -f "$RUNTIME_DIR/Xauthority" add :99 MIT-MAGIC-COOKIE-1 "$cookie" 2>/dev/null || true
      xauth -f "$RUNTIME_DIR/Xauthority" add "$(hostname)/unix:99" MIT-MAGIC-COOKIE-1 "$cookie" 2>/dev/null || true
    fi
  fi
  chmod 600 "$RUNTIME_DIR/Xauthority" 2>/dev/null || true
  cp "$RUNTIME_DIR/Xauthority" "$HOME/.Xauthority" 2>/dev/null && chmod 600 "$HOME/.Xauthority" 2>/dev/null || true
}
echo "[agentbench] entrypoint: preparing runtime/audio (fast, no recursive scan)..."
if [ "$(id -u)" = "0" ]; then
  # Top-level only: a recursive chown over HOME/runtime (caches, venvs)
  # on a bind mount can stall startup for minutes.
  chown agentbench:agentbench "$RUNTIME_DIR" "$HOME" 2>/dev/null || true
  runuser -u agentbench -- env HOME="$HOME" RUNTIME_DIR="$RUNTIME_DIR" sh -c '
    touch "$RUNTIME_DIR/Xauthority"; chmod 600 "$RUNTIME_DIR/Xauthority"
    if command -v xauth >/dev/null 2>&1; then
      cookie=$(head -c 16 /dev/urandom | od -An -tx1 | tr -d " \n")
      [ -n "$cookie" ] && xauth -f "$RUNTIME_DIR/Xauthority" add :99 MIT-MAGIC-COOKIE-1 "$cookie" 2>/dev/null
      [ -n "$cookie" ] && xauth -f "$RUNTIME_DIR/Xauthority" add "$(hostname)/unix:99" MIT-MAGIC-COOKIE-1 "$cookie" 2>/dev/null
    fi
    chmod 600 "$RUNTIME_DIR/Xauthority"
    cp "$RUNTIME_DIR/Xauthority" "$HOME/.Xauthority" 2>/dev/null && chmod 600 "$HOME/.Xauthority"
  ' 2>/dev/null || true
else
  make_xauth
fi
export XDG_RUNTIME_DIR="$RUNTIME_DIR"
export XAUTHORITY="${XAUTHORITY:-$RUNTIME_DIR/Xauthority}"
# Start PulseAudio BEFORE the app (as the app user) so GUI apps spawned
# later inherit a live daemon/socket; backend ensure_pulse() verifies,
# builds null sink/source, and restarts it if it died. Best-effort:
# failure is logged plainly and diagnostics in the GUI panel explain it.
# IMPORTANT: do NOT export PULSE_SERVER yet. PulseAudio treats that as a
# user-configured client server and refuses to start/autospawn a daemon
# ("User-configured server at unix:.../pulse/native, refusing to
# start/autospawn"). Unset it for the daemon spawn (env -u, in case the
# compose/host env supplied one), then export it below for clients.
if command -v pulseaudio >/dev/null 2>&1; then
  if [ "$(id -u)" = "0" ]; then
    runuser -u agentbench -- env -u PULSE_SERVER HOME="$HOME" XDG_RUNTIME_DIR="$RUNTIME_DIR" \
      pulseaudio --start --exit-idle-time=-1 --daemonize=yes \
      --disallow-exit=yes --log-target=stderr 2>&1 | head -5 || true
  else
    env -u PULSE_SERVER HOME="$HOME" XDG_RUNTIME_DIR="$RUNTIME_DIR" \
      pulseaudio --start --exit-idle-time=-1 --daemonize=yes \
      --disallow-exit=yes --log-target=stderr 2>&1 | head -5 || true
  fi
fi
# Daemon spawn attempted; now point clients (app, GUI apps, pactl) at it.
export PULSE_SERVER="unix:$RUNTIME_DIR/pulse/native"
ls "$WS" >/dev/null 2>&1 || fail_plain
# One-glance diagnosis: exact workspace + seed paths and file counts.
# An empty count here with a populated seed means the bind mount is a
# different/empty host folder; startup seeding (missing-only) restores it.
# Counts are CAPPED and prune venv/node_modules/etc.: a workspace with
# app .venv folders easily holds 30k+ files, and a full find/chown over
# a Docker Desktop bind mount stalls startup for minutes (the log line
# below used to be the last thing seen). "2000+" means populated.
count_files_capped() {
  n=$(find "$1" \( -name .venv -o -name node_modules -o -name __pycache__ \
        -o -name .git -o -name .logs -o -name .twelfth \) -prune \
        -o -type f -print 2>/dev/null | head -n 2001 | wc -l)
  n=$(echo "$n" | tr -d ' ')
  if [ "$n" -gt 2000 ] 2>/dev/null; then echo "2000+"; else echo "$n"; fi
}
SEED_DIR="${AGENTBENCH_WORKSPACE_IMAGE:-/app/workspace-image}"
# Seed missing-only from the image copy of tracked workspace/ into
# the LIVE bind-mounted
# workspace at container start -- empty, partial or populated alike.
# Root cause of "localhost workspace still empty": the entrypoint only
# counted/chowned, and the server gate skipped seeding once any one
# category held a file (partial mount) while structure seeding waited
# for Files/Apps to be opened, so host ./workspace stayed empty.
# Never overwrite/delete user files; media/session metadata stays in
# the preview; only secret copied is the EMPTY Mark-LVIII template at
# apps/Mark-LVIII/config/api_keys.json (0600), which Mark needs at
# that exact live path to initialise (Engine/.env key-pull or manual
# GUI entry fills it; existing config untouched). Seeded files are
# chowned to the app user when running as root.
WS="$WS" SEED_DIR="$SEED_DIR" python3 - <<'PYEOF' || echo "[agentbench] entrypoint seed skipped (server will retry missing-only at startup)" >&2
import json, os, shutil
ws, seed = os.environ["WS"], os.environ["SEED_DIR"]
skip_dirs = {"__pycache__", ".venv", ".logs", ".twelfth", ".git"}
skip_files = {"api_keys.json", "engine_config.json", "token.json",
              "client_secrets.json"}
skip_rels = {"data/chat_sessions.json", "data/chat_project_folders.json",
             "data/media_project_folders.json", "data/movies.json",
             "data/character_sheets.json", "data/voice_profiles.json",
             "data/preview_export.json"}
mark_rel = "apps/Mark-LVIII/config/api_keys.json"
copied = 0
if os.path.isdir(seed) and os.path.realpath(seed) != os.path.realpath(ws):
    for root, dirs, names in os.walk(seed):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        rel_root = os.path.relpath(root, seed)
        dest_root = ws if rel_root == "." else os.path.join(ws, rel_root)
        os.makedirs(dest_root, exist_ok=True)
        for name in names:
            rel = name if rel_root == "." else \
                rel_root.replace(os.sep, "/") + "/" + name
            if rel in skip_rels or name.startswith(".env") or \
                    (name in skip_files and rel != mark_rel):
                continue
            src, dest = os.path.join(root, name), os.path.join(dest_root, name)
            if os.path.islink(src) or os.path.exists(dest):
                continue  # missing-only
            if rel.startswith(("agents/", "tools/")):
                meta = src if name.endswith(".json") else \
                    (src[:-3] + ".json" if name.endswith(".py") else "")
                try:
                    if json.load(open(meta, encoding="utf-8")).get("removed"):
                        continue  # pruned tombstone stays in seed only
                except Exception:
                    pass
            try:
                shutil.copy2(src, dest)
                copied += 1
                if rel == mark_rel:
                    os.chmod(dest, 0o600)
                if os.getuid() == 0:
                    os.chown(dest, 10001, 10001)
            except OSError as exc:
                print(f"[agentbench] entrypoint seed skipped {rel}: {exc}")
    if os.getuid() == 0:  # created dirs must be app-writable
        for root, dirs, _n in os.walk(ws):
            dirs[:] = [d for d in dirs if d not in skip_dirs]
            if os.path.relpath(root, ws).count(os.sep) > 3:
                dirs[:] = []
            try:
                os.chown(root, 10001, 10001)
            except OSError:
                pass
# Exact Mark config path exists even if seed tree lacks it.
cfg = os.path.join(ws, "apps", "Mark-LVIII", "config", "api_keys.json")
if os.path.exists(cfg):
    try:  # tighten only; existing/manual config content untouched
        os.chmod(cfg, 0o600)
    except OSError:
        pass
if not os.path.exists(cfg):
    os.makedirs(os.path.dirname(cfg), exist_ok=True)
    with open(cfg, "w", encoding="utf-8") as fh:
        json.dump({"os_system": "linux", "gemini_api_key": "",
                   "local_only": False}, fh, indent=2)
        fh.write("\n")
    os.chmod(cfg, 0o600)
    if os.getuid() == 0:
        for d in (os.path.join(ws, "apps"), os.path.join(ws, "apps", "Mark-LVIII"),
                  os.path.dirname(cfg), cfg):
            try:
                os.chown(d, 10001, 10001)
            except OSError:
                pass
    copied += 1
print(f"[agentbench] entrypoint seed: workspace={ws} seed={seed} "
      f"copied_missing={copied} mark_config={cfg} "
      f"exists={os.path.isfile(cfg)} (missing-only)")
PYEOF
echo "[agentbench] entrypoint workspace=$WS files=$(count_files_capped "$WS") seed=$SEED_DIR seed_files=$(count_files_capped "$SEED_DIR")"

if [ "$(id -u)" = "0" ]; then
  echo "[agentbench] entrypoint: fixing top-level ownership only (no recursive chown; set AGENTBENCH_FIX_OWNERSHIP=background for a deep fix)..."
  # Top-level + known category dirs only. A recursive chown (or even a
  # full-tree find for unwritable files) over a 30k-file bind-mounted
  # workspace hangs startup; Docker Desktop virtualises ownership so
  # it is usually a no-op anyway. Deep files the app cannot write
  # surface as plain per-file errors, not a silent startup hang.
  chown agentbench:agentbench "$WS" "$CFG_DIR" "${AGENTBENCH_STATE_DIR:-/app/state}" 2>/dev/null || true
  for sub in agents apps tools models data .logs; do
    [ -d "$WS/$sub" ] && chown agentbench:agentbench "$WS/$sub" 2>/dev/null || true
  done
  [ -f "$CFG_FILE" ] && chown agentbench:agentbench "$CFG_FILE" 2>/dev/null || true
  # Mark-LVIII (and any GUI app) saves its own config from inside
  # the GUI: apps/*/config must be writable by the app user, or the
  # GUI save fails ("unable to save config") and api_keys.json is
  # left empty. Bounded depth, no recursion into app trees/venvs.
  if [ -d "$WS/apps" ]; then
    # chown alone is not enough: a 0555 app/config dir stays
    # read-only for its new owner and defeats the atomic
    # temp+replace config save and the app GUI's own save
    # ("unable to save apps/Mark-LVIII/config/api_keys.json").
    # Add owner rwx to app + config dirs, u+rw to config files,
    # 600 on api_keys.json. Bounded depth, no app-tree recursion.
    # (On a Windows bind mount chown/chmod can no-op; the backend
    # probes real writability on Run/status and reports plainly.)
    find "$WS/apps" -maxdepth 1 -mindepth 1 -type d \
      -exec chown agentbench:agentbench {} + \
      -exec chmod u+rwx {} + 2>/dev/null || true
    find "$WS/apps" -maxdepth 2 -type d -name config \
      -exec chown agentbench:agentbench {} + \
      -exec chmod u+rwx {} + 2>/dev/null || true
    find "$WS/apps" -maxdepth 3 -path '*/config/*' -type f \
      -exec chown agentbench:agentbench {} + \
      -exec chmod u+rw {} + 2>/dev/null || true
    find "$WS/apps" -maxdepth 3 -type f -name api_keys.json \
      -exec chmod 600 {} + 2>/dev/null || true
  fi
  # Opt-in deep ownership fix, never blocking startup by default.
  case "${AGENTBENCH_FIX_OWNERSHIP:-}" in
    background)
      echo "[agentbench] entrypoint: deep ownership fix running in background (app starts now)..."
      ( chown -R agentbench:agentbench "$WS" "$CFG_DIR" 2>/dev/null; \
        echo "[agentbench] entrypoint: background ownership fix done" ) &
      ;;
    recursive|full)
      echo "[agentbench] entrypoint: AGENTBENCH_FIX_OWNERSHIP=$AGENTBENCH_FIX_OWNERSHIP — recursive chown over $WS, this can take minutes on a large workspace..."
      chown -R agentbench:agentbench "$WS" "$CFG_DIR" 2>/dev/null || true
      echo "[agentbench] entrypoint: recursive ownership fix done"
      ;;
  esac
  runuser -u agentbench -- test -r "$WS" 2>/dev/null || fail_plain
  runuser -u agentbench -- test -w "$WS" 2>/dev/null || fail_plain
  echo "[agentbench] entrypoint: starting app..."
  exec runuser -u agentbench -- "$@"
fi

echo "[agentbench] entrypoint: starting app..."

# Already unprivileged (e.g. docker run --user): best-effort chmod
# app/config dirs we own so GUI config saves can write, then check.
chmod u+rwx "$WS"/apps/*/ "$WS"/apps/*/config/ 2>/dev/null || true
test -r "$WS" && test -w "$WS" || fail_plain
exec "$@"
