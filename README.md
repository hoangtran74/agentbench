# agentbench

Agent Bench: FastAPI app (`agent_web.py`) serving `index.html`, with a
workspace of agents, tools, apps, and data. Chat (General/Image/Video/Audio/
Story), Agents, Files (local + GitLab source), Apps (import, Web IDE,
running-app preview with streamed GUI), Director, and Engine tabs.

## Run

```bash
pip install -r requirements.txt
python3 agent_web.py        # http://localhost:8000
```

Workspace defaults to `/app/workspace` (Docker layout); set
`AGENTBENCH_WORKSPACE=/path/to/workspace` to use the repo `workspace/`
folder locally. LLM/video/TTS keys come from environment variables
(`GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`) or from the
Engine tab: paste a key and Apply — it takes effect immediately and is
saved (mode 0600) outside the workspace at
`~/.agentbench/engine_config.json` (override with
`AGENTBENCH_ENGINE_CONFIG`, e.g. a mounted volume path in Docker) so it
survives restart; environment variables win over the saved file. Never
commit keys. If `AGENTBENCH_OWNER_TOKEN` is set, applying Engine settings
requires that owner token (the UI prompts for it); with no token set,
Engine Apply works for local first-run setup while code-running features
stay disabled.

## Docker

```bash
# Optional .env beside docker-compose.yml (never commit it):
#   GEMINI_API_KEY=
#   OPENAI_API_KEY=
#   ANTHROPIC_API_KEY=
#   AGENTBENCH_OWNER_TOKEN=
docker compose up --build        # http://localhost:8000
```

Compose publishes 8000 (Agent Bench) and 8100-8110 (server apps it
runs), bind-mounts `./workspace` to `/app/workspace`, and stores
Engine-applied keys in the `agentbench-config` volume
(`/app/.agentbench/engine_config.json`) so they survive container
recreation. Without Compose:

```bash
docker build -t agent-bench .
docker run --rm -p 8000:8000 -p 8100-8110:8100-8110 --env-file .env \
  -v agentbench-workspace:/app/workspace \
  -v agentbench-config:/app/.agentbench agent-bench
```

The image copies **all** root Python modules (`agent_web.py`,
`twelfth_backend.py`, `twelfth_voice_story.py`, `thirteenth_video.py`)
plus `index.html` and the `workspace/` seed; copying only
`agent_web.py`/`index.html` caused startup errors
`No module named 'twelfth_backend' / 'thirteenth_video'`.
`.dockerignore` keeps `.env`, `.venv`, and caches out of the image.

`PYTHONPATH` must contain only `/app` (the code dir) — never
`/app/workspace`. Python lists `sys.path` directories during imports,
so a stale/unreadable workspace bind mount there crashed startup inside
FastAPI with `OSError: [Errno 5] Input/output error: '/app/workspace'`.
The entrypoint fixes workspace/config ownership, then drops to the
unprivileged `agentbench` user (uid 10001). If the workspace mount is
stale, startup now fails with plain recovery steps instead of a
traceback: check the host `./workspace` folder exists, then
`docker compose down` + `docker compose up --build` (keeps your files
and the config volume; on Docker Desktop also try restarting Docker
Desktop). Avoid `docker compose down -v` unless you intend to delete
the Engine config volume (saved API keys).

If startup fails with
`exec /app/docker-entrypoint.sh: no such file or directory`, the script
reached the image with Windows CRLF line endings (git `core.autocrlf`
on checkout), so its shebang pointed at a nonexistent `/bin/sh\r`.
`.gitattributes` now pins `*.sh` to LF, the Dockerfile strips CR at
build time, and the entrypoint is invoked via `/bin/sh` — pull, then
`docker compose up --build --force-recreate` (never `down -v`).

## Owner token gate (required for code-running features)

The hosted preview gates code-running features to the owner. This repo app
has no equivalent built-in account, so those features are **disabled unless
`AGENTBENCH_OWNER_TOKEN` is set**, and then require that token:

```bash
AGENTBENCH_OWNER_TOKEN='choose-a-long-random-token' python3 agent_web.py
```

Use at least 32 random characters (e.g. `openssl rand -hex 32`), no quotes
or spaces around it in `.env`. Secrets are read from `.env` via compose
`env_file` only — they are deliberately not re-listed under `environment:`,
where an empty shell variable would override and wipe the `.env` value.
**After editing `.env` you must recreate the container** —
`docker compose up --force-recreate` (a plain restart does not reload
`.env`). Then click **🔑 Owner** in the UI and enter that exact token
once; it is verified against the server, kept in sessionStorage for that
browser session, and reused by every gated feature. The button shows
"Owner ✓ unlocked" when accepted, or "not set on server" when the server
has no token. A rejected token means the entered value does not match
`.env` exactly (check spaces/quotes and that the container was recreated). Gated:
Web IDE terminal/editor writes/run-file, Apps Import (git clone/ZIP),
server-app backend start/stop, GUI grab/click/key/scroll/hover, speaker/mic
relay, app setup/pairing, git_deployer clone/run/assess, native/PowerShell
provisioning downloads, and workspace file writes/deletes. With no token
set those endpoints refuse with a plain 403 explanation; a wrong token is
refused too. Never expose this server publicly with the token unset and
expect code-running features to work — that is deliberate.

## Voice cloning and Maya1 (local models)

A voice profile is the user's original sample: creations clone that exact
sample locally (full ZipVoice, several scored takes, transcript verified
word-for-word) and never substitute a default voice. Maya1 in Audio
"Speak with" is expressive voice *design* from a description with emotion
tags, running on CPU; it cannot clone a sample and never replaces a
profile. Both provision model files into a local cache on first use
(ZipVoice; Maya1 Q4 GGUF ~2.3 GB + SNAC decoder), pinned by size/SHA-256
where the provisioning code records them; expect minutes per clip on CPU.
A 10–30s voice sample clones closer than a ~3s one.

## Preview export and binary artifacts

`workspace/data/preview_export.json` (plus chat sessions/folders, media
folders, movies) is a snapshot of the hosted preview state. **Binary
artifacts are inventoried there (`binary_artifacts_not_pushed`) but are not
in this repo**: the GitHub snapshot push route is UTF-8 only, so images,
videos, audio clips, and the voice-profile sample must be re-created or
copied separately. Imported third-party apps (e.g. Mark-LVIII) are
inventoried by path/size only and should be re-imported/cloned in Apps;
their config secrets are never committed.


## Thirteenth batch (2026-12-18)

Navigation: **Chat** (Auto-detect · General only) · **Media Studio**
(Image/Video/Audio/Story) · **Files** · **Apps** · **Director & Agents**
(Director above Agents/Model Profiles/Custom Tools) · **Engine**.

Video Creation takes up to 6 Image Profiles / Character Sheets; each
sheet's mapped voice profile is included automatically (no Character
voice selection when a sheet voice exists, sheet voice wins server-side).
Dialogue is attributed subject-aware and cloned per character from that
profile's original sample, mixed over audible scene audio in the actual
video (verified audible; silent only with no dialogue; never a default
voice). Better lip sync is word-timed; the speaker is identified
visually and other mouths stay closed. Reference features stay locked
(e.g. a car's dual cockpits/windshield). Prompt continue refinement
refines the latest clip; ready clips offer "↻ Regenerate with audio +
voice"; generation hourglasses spin continuously.

Agents pruned to 7 (General, File Analyst, Python Developer, News
Reporter, Internet Access, Git Deployer, Family Ancestry Helper) and
tools to 2 (git_deployer, web_access) — Media Studio does
image/video/audio/story. Removed agent/tool files remain as tombstones
only because the GitHub snapshot route cannot delete files.

Code-running/workspace-writing features remain token-gated: disabled
unless `AGENTBENCH_OWNER_TOKEN` is set, then that token is required.

Binary artifacts (uploads, preview frames, actual videos, last frames,
movie, voice samples, sheet images) are inventoried in
`workspace/data/preview_export.json` (`binary_artifacts_not_pushed`) and
are **not in the repo** — the snapshot route is UTF-8 only. Mark-LVIII
is inventoried by path/size, not vendored; re-import/clone it in Apps.
