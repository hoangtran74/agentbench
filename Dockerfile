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
    AGENTBENCH_STATE_DIR=/app/state \
    APP_PORT_RANGE=8100-8110 \
    PYTHONPATH=/app \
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
#   python3-tk      tkinter/Tcl-Tk libs: pyautogui's MouseInfo sys.exit()s
#                   at import without it, killing Mark-LVIII action loading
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
      libxcb-xinerama0 libportaudio2 python3-tk \
 && rm -rf /var/lib/apt/lists/* \
 && ffmpeg -version >/dev/null \
 && ffprobe -version >/dev/null \
 && ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libx264

# Dependencies first so this layer is cached unless requirements change.
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

# Application code: agent_web.py imports/registers the twelfth- and
# thirteenth-batch modules beside it — ALL root Python modules must be
# copied, not just agent_web.py, or registration fails at startup with
# "No module named 'twelfth_backend' / 'thirteenth_video'".
COPY *.py index.html docker-entrypoint.sh ./
# Workspace ONLY, one Docker root: tracked workspace/ -> /app/workspace.
# Compose bind-mounts host ./workspace over /app/workspace, so the live
# files are the host tree; the image copy covers a plain `docker run`
# with a named volume. No seed/cache workspace path exists.
# .dockerignore keeps runtime state and real secret configs out.
COPY workspace ./workspace

# Non-root runtime. /app/workspace and /app/.agentbench must stay writable:
# workspace files/apps and Engine-applied keys (engine_config.json, 0600)
# persist there via volumes so they survive container recreation.
# System-wide ALSA default -> Pulse bridge, so every child (even one
# started before backend env is built) routes to the null sink/source.
# Explicit named devices per direction (agentbench_speaker/mic): a
# device= on pcm.!default itself would break one leg, since one
# default serves both playback and capture. Keep in sync with
# ASOUND_CONF in twelfth_backend.py (child ALSA_CONFIG_PATH copy).
RUN printf '%s\n' \
      'pcm.!default {' \
      '  type pulse' \
      '  hint { show on description "AgentBench Pulse bridge" }' \
      '}' \
      'ctl.!default { type pulse }' \
      'pcm.pulse { type pulse }' \
      'ctl.pulse { type pulse }' \
      'pcm.agentbench_speaker {' \
      '  type pulse' \
      '  device "agentbench_null"' \
      '  hint { show on description "agentbench_speaker" }' \
      '}' \
      'ctl.agentbench_speaker {' \
      '  type pulse' \
      '  device "agentbench_null"' \
      '}' \
      'pcm.agentbench_mic {' \
      '  type pulse' \
      '  device "agentbench_mic"' \
      '  hint { show on description "agentbench_mic" }' \
      '}' \
      'ctl.agentbench_mic {' \
      '  type pulse' \
      '  device "agentbench_mic"' \
      '}' \
      > /etc/asound.conf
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
