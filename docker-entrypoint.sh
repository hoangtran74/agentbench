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
mkdir -p "$WS" "$CFG_DIR" 2>/dev/null || fail_plain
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
if [ "$(id -u)" = "0" ]; then
  chown -R agentbench:agentbench "$RUNTIME_DIR" "$HOME" 2>/dev/null || true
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
echo "[agentbench] entrypoint workspace=$WS files=$(find "$WS" -type f 2>/dev/null | wc -l) seed=${AGENTBENCH_SEED_WORKSPACE:-/app/seed-workspace} seed_files=$(find "${AGENTBENCH_SEED_WORKSPACE:-/app/seed-workspace}" -type f 2>/dev/null | wc -l)"

if [ "$(id -u)" = "0" ]; then
  # Top-level ownership first; recursive only if the app user still
  # cannot write (bind-mounted host files). Best-effort: Docker Desktop
  # virtualises ownership, where chown may be a no-op or fail harmlessly.
  chown agentbench:agentbench "$WS" "$CFG_DIR" 2>/dev/null || true
  # Recursive chown if ANY subdir/file is unwritable by the app user
  # (bind-mounted host tree: top level may pass while agents/ etc. fail).
  for dir in "$WS" "$CFG_DIR"; do
    if [ -n "$(runuser -u agentbench -- sh -c 'find "$1" \( -type d -o -type f \) ! -writable -print -quit 2>/dev/null' _ "$dir")" ]; then
      chown -R agentbench:agentbench "$dir" 2>/dev/null || true
    fi
  done
  # Mark-LVIII (and any GUI app) saves its own config from inside
  # the GUI: apps/*/config must be writable by the app user, or the
  # GUI save fails ("unable to save config") and api_keys.json is
  # left empty. Host bind-mount files may be root/host-owned, so
  # chown those config dirs/files explicitly (best-effort; Docker
  # Desktop virtualises ownership and may no-op harmlessly).
  if [ -d "$WS/apps" ]; then
    find "$WS/apps" -maxdepth 2 -type d -name config \
      -exec chown -R agentbench:agentbench {} + 2>/dev/null || true
    find "$WS/apps" -maxdepth 3 -type f -name api_keys.json \
      -exec chown agentbench:agentbench {} + -exec chmod 600 {} + 2>/dev/null || true
  fi
  runuser -u agentbench -- test -r "$WS" 2>/dev/null || fail_plain
  runuser -u agentbench -- test -w "$WS" 2>/dev/null || fail_plain
  exec runuser -u agentbench -- "$@"
fi

# Already unprivileged (e.g. docker run --user): just check and go.
test -r "$WS" && test -w "$WS" || fail_plain
exec "$@"
