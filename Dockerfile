# Agent Bench — FastAPI app (agent_web.py) + index.html + local modules.
# Build:  docker build -t agent-bench .
# Run:    docker run --rm -p 8000:8000 -p 8100-8110:8100-8110 \
#           --env-file .env \
#           -v agentbench-workspace:/app/workspace \
#           -v agentbench-config:/app/.agentbench \
#           agent-bench
# Or simply: docker compose up --build
FROM python:3.12.3-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AGENTBENCH_WORKSPACE=/app/workspace \
    AGENTBENCH_SEED_APPS=/app/seed-workspace/apps \
    AGENTBENCH_SEED_WORKSPACE=/app/seed-workspace \
    AGENTBENCH_ENGINE_CONFIG=/app/.agentbench/engine_config.json \
    AGENTBENCH_STATE_DIR=/app/state \
    APP_PORT_RANGE=8100-8110 \
    PYTHONPATH=/app \
    XDG_RUNTIME_DIR=/tmp/agentbench-runtime \
    HOME=/home/agentbench

WORKDIR /app

# System packages the code actually probes for (shutil.which / subprocess):
#   ffmpeg/ffprobe  movie join, clone mux, GUI x11grab screenshots
#   git             Apps Import clone + git_deployer
#   xvfb + xauth + xdotool  streamed GUI bridge (Mark-LVIII): display + click/type/scroll
#   pulseaudio      GUI speaker/mic bridge (pactl/pacat/parec null sink/source)
#   libasound2-plugins  ALSA "pulse" PCM plugin: without it sounddevice/
#                   PortAudio has NO default device in Docker (Mark-LVIII
#                   silent on localhost while preview worked)
#   alsa-utils      aplay/arecord for audio diagnostics
#   dbus            PulseAudio/Qt session bus in-container
#   espeak-ng       local TTS fallback
#   nodejs + npm    Web IDE Node shell + Node app deploys
#   Qt/EGL/PortAudio libs  imported GUI apps (PyQt, sounddevice) at runtime
#   curl/ca-certificates/unzip  provisioning downloads, ZIP import tooling
# PowerShell (pwsh) is NOT in Debian repos and is NOT provisioned in
# this image: .ps1 in Docker fails plainly; install pwsh on the host
# or add it to the image explicitly.
# Playwright browsers and ZipVoice/Maya1 models likewise provision at
# runtime into the workspace/config volumes, never baked into the image.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ffmpeg git curl ca-certificates unzip scrot brightnessctl imagemagick \
      xvfb xauth xdotool pulseaudio pulseaudio-utils alsa-utils \
      libasound2-plugins dbus espeak-ng \
      nodejs npm \
      libegl1 libgl1 libglib2.0-0 libdbus-1-3 libfontconfig1 \
      libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 libxcb-image0 \
      libxcb-keysyms1 libxcb-randr0 libxcb-render-util0 libxcb-shape0 \
      libxcb-xinerama0 libportaudio2 \
 && rm -rf /var/lib/apt/lists/*

# Dependencies first so this layer is cached unless requirements change.
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

# Application code: agent_web.py imports/registers the twelfth- and
# thirteenth-batch modules beside it — ALL root Python modules must be
# copied, not just agent_web.py, or registration fails at startup with
# "No module named 'twelfth_backend' / 'thirteenth_video'".
COPY *.py index.html docker-entrypoint.sh ./
# Workspace seed (agents, tools, apps, data). A compose/bind/named volume
# mounted at /app/workspace replaces this on first use with your own files.
# No COPY workspace: host folder at build time can be empty/stale/secret-bearing;
# seed-workspace below is canonical and seeds missing-only at startup.
# Seed copy OUTSIDE the workspace mount: compose bind-mounts host
# ./workspace over /app/workspace, shadowing builtin apps; the server
# seeds missing builtins (youtube_ai_console etc.) from here.
# Full seed OUTSIDE the mount, from the tracked seed-workspace/ tree --
# NOT from host ./workspace. Copying ./workspace here mirrored whatever
# the host folder held at build time, so building while the local
# workspace was empty baked an EMPTY seed and startup had nothing to
# restore. seed-workspace/ is independent of the bind-mounted folder.
COPY seed-workspace ./seed-workspace

# Non-root runtime. /app/workspace and /app/.agentbench must stay writable:
# workspace files/apps and Engine-applied keys (engine_config.json, 0600)
# persist there via volumes so they survive container recreation.
# System-wide ALSA default -> Pulse bridge, so every child (even one
# started before backend env is built) routes to the null sink/source.
RUN printf 'pcm.!default { type pulse }\nctl.!default { type pulse }\npcm.pulse { type pulse }\nctl.pulse { type pulse }\n' > /etc/asound.conf
RUN useradd --create-home --uid 10001 --groups audio agentbench \
 && mkdir -p /app/workspace /app/.agentbench /app/state /tmp/agentbench-runtime \
 && chmod 700 /tmp/agentbench-runtime \
 && chown -R agentbench:agentbench /app /tmp/agentbench-runtime /home/agentbench \
 && sed -i 's/\r$//' /app/docker-entrypoint.sh \
 && chmod 755 /app/docker-entrypoint.sh
# No USER here: the entrypoint starts as root only to fix ownership of
# the bind-mounted workspace / config volume, then drops to the
# unprivileged agentbench user before exec'ing the app.
# Invoke via /bin/sh explicitly, never via the script's shebang: a
# Windows checkout (core.autocrlf) can turn docker-entrypoint.sh CRLF,
# making the shebang "#!/bin/sh\r" and startup fail with
# "exec /app/docker-entrypoint.sh: no such file or directory" even
# though the file is right there. The sed above strips any CR that
# slipped through (.gitattributes pins eol=lf as well), and /bin/sh
# invocation makes the exec bit / shebang irrelevant.
ENTRYPOINT ["/bin/sh", "/app/docker-entrypoint.sh"]

# 8000 = Agent Bench. 8100-8110 = server apps it creates/runs.
EXPOSE 8000 8100-8110

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/engine', timeout=4)" || exit 1

CMD ["python", "agent_web.py"]
