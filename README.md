# agentbench

Agent Bench: FastAPI app (`agent_web.py`) serving `index.html`, with a
workspace of agents, tools, apps, and data. Chat (General/Image/Video/Audio/
Story), Agents, Files (local + GitLab source), Apps (import, Web IDE,
running-app preview with streamed GUI), Director, and Engine tabs.

## Run

```bash
python3 -m pip install -r requirements.txt
python3 agent_web.py        # http://localhost:8000
```

Workspace defaults to `/app/workspace` (Docker layout); set
`AGENTBENCH_WORKSPACE=/path/to/workspace` to use the repo `workspace/`
folder locally.

## Engine provider slots and config files

The Engine tab has one **slot per AI provider**, each with its own API
key (masked, never shown again), model, and base URL. **Apply & make
active** on a slot saves it and makes it the provider Chat/Director use;
**↻ Models** fetches that provider's live model list; **Clear key**
removes its saved key. Slots: Google GenAI (Gemini), OpenAI, Anthropic
Claude, OpenRouter, Groq, DeepSeek, xAI (Grok), Mistral AI, Azure OpenAI
(model = deployment name, base URL = Azure endpoint), Ollama (local, no
key), and Custom (any OpenAI-compatible endpoint: base URL + key +
model). OpenRouter/Groq/DeepSeek/xAI/Mistral/Custom route through the
OpenAI-compatible client with that slot's base URL; Azure uses the
AzureOpenAI client; GenAI/Claude use their native SDKs.

**Auto-switch on usage limit / unavailability:** with multiple providers configured, if
the active provider hits its quota / usage / rate limit or is temporarily
unavailable (503 UNAVAILABLE / high demand / overloaded), the same chat
(or prompt-refine) request automatically retries on the next configured
provider — active first, then your failover order (Engine tab, default
slot order) — until one succeeds. Each switch is logged in Console
(`🔀 Switched provider: … hit its usage/quota limit → …`), noted in the
chat response, and shown as the last switch in Engine; the exhausted
provider cools down (default 300s) so the next request starts past it.
Auth, invalid-model, and context-too-long errors do not switch. Toggle
or reorder in Engine, or via `ENGINE_FAILOVER` / `ENGINE_FAILOVER_ORDER`
in `.env`. If every configured provider is at its limit, chat shows the
quota response listing the providers tried, in order.

**Local-app fallback for media/audio:** if every provider hits its usage
limit during image or video creation, generation switches to the local
`media_studio` app; audio switches to the local `voice_studio` app (there
is no `voice_media` app). The prompt/text and options are carried into
that app (`data/<app>/app-data.json`, `fallback_handoff`, visible when you
open it in Apps), the switch is logged in Console
(`🔀 Switched to local media_studio app (usage limit)`) and noted in chat,
and a local result is generated and saved back to the session/Files
(procedural local image / ffmpeg-animated preview frame / espeak voice).
Toggle in Engine or `LOCAL_MEDIA_FALLBACK=false` in `.env` (default on).
If the local app is missing, the error says so plainly and the prompt is
preserved in the session.

There are two config files for the same slots. Precedence:
**environment / `.env` > saved `engine_config.json` > defaults**.

### 1) `.env` (beside `docker-compose.yml`, never commit it)

Fill only the providers you use; leave the rest blank. After editing,
recreate the container (`docker compose up --build --force-recreate`) —
a plain restart does not reload `.env`.

```env
# --- Active provider (optional; Engine UI Apply also sets this) ---
ENGINE_PROVIDER=genai
MODEL_NAME=gemini-3.5-flash-lite

# --- Provider auto-failover on usage limit (default on) ---
ENGINE_FAILOVER=true
LOCAL_MEDIA_FALLBACK=true
# ENGINE_FAILOVER_ORDER=genai,openai,claude,openrouter,groq,deepseek,xai,mistral,azure,ollama,custom
# ENGINE_FAILOVER_COOLDOWN_SECONDS=300

# --- Provider API keys (one slot each) ---
GEMINI_API_KEY=
OPENAI_API_KEY=
ANTHROPIC_API_KEY=
OPENROUTER_API_KEY=
GROQ_API_KEY=
DEEPSEEK_API_KEY=
XAI_API_KEY=
MISTRAL_API_KEY=
AZURE_OPENAI_API_KEY=
AZURE_OPENAI_ENDPOINT=https://YOUR-RESOURCE.openai.azure.com
# AZURE_OPENAI_API_VERSION=2024-10-21
OLLAMA_BASE_URL=http://host.docker.internal:11434
CUSTOM_AI_BASE_URL=https://your-endpoint.example/v1
CUSTOM_AI_API_KEY=
CUSTOM_AI_MODEL=your-model-name

# --- Optional base-URL overrides ---
# OPENAI_BASE_URL=https://api.openai.com/v1
# OPENROUTER_BASE_URL=https://openrouter.ai/api/v1
# GROQ_BASE_URL=https://api.groq.com/openai/v1
# DEEPSEEK_BASE_URL=https://api.deepseek.com/v1
# XAI_BASE_URL=https://api.x.ai/v1
# MISTRAL_BASE_URL=https://api.mistral.ai/v1
# GEMINI_BASE_URL=https://generativelanguage.googleapis.com
# ANTHROPIC_BASE_URL=https://api.anthropic.com

# --- YouTube upload (your own Google OAuth client; see below) ---
YOUTUBE_CLIENT_ID=
YOUTUBE_CLIENT_SECRET=
YOUTUBE_REFRESH_TOKEN=
YOUTUBE_CHANNEL_ID=UC31NPJPYJQ4_X7FtQB9aVog

# --- Owner token gate for code-running features (32+ random chars) ---
AGENTBENCH_OWNER_TOKEN=
```

### 2) `engine_config.json` (created by Engine Apply — you don't create it)

Applying a slot in Engine saves outside the workspace (the Files API
serves workspace files, so a key must never live there), mode 0600, at
`~/.agentbench/engine_config.json` locally, or
`/app/.agentbench/engine_config.json` in Docker (the `agentbench-config`
volume, so it survives container recreation). Override the location
with `AGENTBENCH_ENGINE_CONFIG`. Its structure (placeholders only —
never commit real keys):

```json
{
  "provider": "genai",
  "model": "gemini-3.5-flash-lite",
  "models": {
    "genai": "gemini-3.5-flash-lite",
    "openai": "gpt-4o-mini",
    "claude": "claude-sonnet-4-5",
    "openrouter": "openai/gpt-4o-mini",
    "groq": "llama-3.3-70b-versatile",
    "deepseek": "deepseek-chat",
    "xai": "grok-4",
    "mistral": "mistral-large-latest",
    "azure": "your-deployment-name",
    "ollama": "llama3.1",
    "custom": "your-model-name"
  },
  "temperature": 0.3,
  "failover_enabled": true,
  "failover_order": ["genai", "openai", "claude"],
  "urls": {
    "genai": "https://generativelanguage.googleapis.com",
    "openai": "https://api.openai.com/v1",
    "claude": "https://api.anthropic.com",
    "openrouter": "https://openrouter.ai/api/v1",
    "groq": "https://api.groq.com/openai/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "xai": "https://api.x.ai/v1",
    "mistral": "https://api.mistral.ai/v1",
    "azure": "https://YOUR-RESOURCE.openai.azure.com",
    "ollama": "http://host.docker.internal:11434",
    "custom": "https://your-endpoint.example/v1"
  },
  "keys": {
    "genai": "YOUR_GEMINI_API_KEY",
    "openrouter": "YOUR_OPENROUTER_API_KEY"
  }
}
```

Only slots with a saved key appear under `keys`. A key set in `.env`
wins over the saved one on restart, so to permanently change an
env-provided key, edit `.env` (the Engine UI warns when this applies).
If `AGENTBENCH_OWNER_TOKEN` is set, applying Engine settings requires
that owner token (the UI prompts for it); with no token set, Engine
Apply works for local first-run setup while code-running features stay
disabled.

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

## Hybrid apps (index.html + main.py)

An app folder with both `index.html` and `main.py` is a hybrid: adding
`main.py` to a static app upgrades it automatically on the next Apps
refresh. View/Run starts `main.py` (requirements install first) and loads
the page through the same-origin backend proxy
(`/api/apps/<name>/backend/proxy/`), never as a standalone static file,
so button `fetch('/api/...')`, relative `fetch('api/...')`, forms, and
WebSockets reach the backend. If `main.py` is API-only and does not serve
the page/assets itself, the proxy serves `index.html` and static files
from the app folder as a fallback. Static-only apps still open directly;
server-only apps load their own page through the same proxy. The relay
requires the owner token: a verified Owner/Run call sets an HttpOnly
cookie the iframe page uses, since in-app requests cannot send the
owner header.

## Mark-LVIII Gemini key from .env

If `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) is set in `.env`, Mark-LVIII's
key is initialized from it automatically on Clone/Import, Run, and GUI
status: the server writes `apps/Mark-LVIII/config/api_keys.json` (0600)
itself, so no key typing is needed in the 🔑 Initialize key form. The
form shows "initialized from .env" without the value; the key is never
echoed, logged, served by Files/IDE, or committed. A key typed manually
in the form overrides `.env` and is never overwritten by it; changing
`GEMINI_API_KEY` in `.env` + `docker compose up --build --force-recreate`
updates an env-initialized config on the next Run.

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

## Import a video file (2026-12-22)

Files → Videos: **⬆ Import video** uploads a video file from your device
(mp4, mov, webm, mkv, avi, m4v, mpeg/mpg, wmv, flv, 3gp, ogv, ts/m2ts,
vob; multiple files allowed) into `data/videos/`, optionally into a chosen
Videos project folder, with upload progress. The server probes dimensions
and duration, makes a thumbnail poster, and the card shows a
LANDSCAPE/PORTRAIT badge, dimensions, duration and IMPORTED badge.
Importing the identical file again keeps the existing copy (no duplicate);
a different file with the same name gets a `-2` suffix, never an overwrite.
A landscape import then uses **📱 Convert to portrait (9:16 MP4)** as usual,
and the portrait result gets ▶️ Upload to YouTube. Default size limit 2 GB
(`VIDEO_IMPORT_MAX_MB` in `.env`). Owner-token gated.

## Convert video to portrait (2026-12-22)

Files → Videos: a landscape video shows its dimensions and a
"📱 Convert to portrait (9:16 MP4)" button (Center-crop by default, or
Fit + blur pad). One combined ffmpeg pass makes it portrait **and** an
actual MP4 (H.264/yuv420p + AAC, faststart) at the same time, as a
background job with progress, preserving audio, creating a single new
`<name>-portrait.mp4` (720x1280) in the same project folder — the
original is unchanged, and YouTube upload needs no second conversion. Portrait videos show a PORTRAIT 9:16 badge and
no convert button. Owner-token gated like other workspace writes.


## Rotate portrait video to landscape (2026-12-22)

Files → Videos: any **portrait** video (created clip, portrait copy,
imported portrait, or portrait movie) shows a direction picker
(90° clockwise / counter-clockwise), **↻ Rotate to landscape (MP4)**,
and **⟳ Rotate view** (player-only rotation, no file created).
Rotate makes one combined ffmpeg pass — transpose 90° **and** actual
MP4 (H.264/yuv420p + AAC, faststart) — as a background job with
progress, preserving audio, creating `<name>-landscape-cw.mp4` (or
`-ccw`) in the same project folder with a thumbnail; the original is
unchanged. Rotating the same video in the same direction again reuses
that copy (no duplicate). The landscape result follows landscape
rules: no ▶️ Upload to YouTube until 📱 Convert to portrait.
Owner-token gated.

## Upload to YouTube (2026-12-22)

Files → Videos: only **portrait** actual videos (height > width,
e.g. portrait copies) have **▶️ Upload to YouTube** — landscape and
square videos show no button and the API refuses them ("convert to
portrait first"). The upload form's title defaults to the file name
(extension and `-portrait`/`-youtube` suffixes stripped, separators
become spaces) and its tags/description hashtags are generated from
the file-name words plus `#Shorts`; all editable before upload.
A portrait MP4 from Convert-to-portrait is already an **actual MP4
(H.264/yuv420p + AAC, faststart)** and uploads as-is — no duplicate
`-youtube.mp4` copy. A legacy portrait file that is not a compliant MP4
is converted once in place to the same portrait file name with `.mp4`
(the old non-MP4 file is removed), so only one portrait file remains;
upload progress shows on the card. The
form takes title, description, tags, privacy (**Private by default**),
and category. Before uploading, the authorized channel is verified to
be `UC31NPJPYJQ4_X7FtQB9aVog` (`YOUTUBE_CHANNEL_ID`); a mismatch is
refused plainly. The resulting `https://www.youtube.com/watch?v=…`
link is saved on the video card. Owner-token gated.

### One-time Google setup (you do this; no key is built in)

1. Go to <https://console.cloud.google.com/> and create (or pick) a
   project.
2. **APIs & Services → Library**: enable **YouTube Data API v3**.
3. **APIs & Services → OAuth consent screen**: choose **External**,
   fill app name/support email, add scopes
   `https://www.googleapis.com/auth/youtube.upload` and
   `https://www.googleapis.com/auth/youtube.readonly`, and add your
   own Google account (the one that owns channel
   `UC31NPJPYJQ4_X7FtQB9aVog`) under **Test users**. (While the app is
   in Testing, refresh tokens expire after 7 days — publish the app
   or re-issue the token when uploads start failing sign-in.)
4. **APIs & Services → Credentials → Create credentials → OAuth
   client ID**: type **Web application**, add authorized redirect URI
   `https://developers.google.com/oauthplayground`. Copy the
   **Client ID** and **Client secret**.
5. Get a refresh token: open
   <https://developers.google.com/oauthplayground>, click the gear
   (⚙) → tick **Use your own OAuth credentials** → paste Client ID and
   secret. In the left list select **YouTube Data API v3** scopes
   `youtube.upload` and `youtube.readonly`, click **Authorize APIs**,
   sign in with the channel-owning account, then **Exchange
   authorization code for tokens** and copy the **Refresh token**.
6. Put them in `.env` beside `docker-compose.yml` (never commit it):

   ```env
   YOUTUBE_CLIENT_ID=your-client-id
   YOUTUBE_CLIENT_SECRET=your-client-secret
   YOUTUBE_REFRESH_TOKEN=your-refresh-token
   YOUTUBE_CHANNEL_ID=UC31NPJPYJQ4_X7FtQB9aVog
   ```

   Then `docker compose up --build --force-recreate` (never
   `down -v`). Alternatively paste the three values into the Upload
   to YouTube form once — they are saved server-side in
   `engine_config.json` (0600, outside the workspace) and never shown
   again. `.env` values win over saved ones.

Note: uploads made through an unverified/testing OAuth app may be
locked to **private** by YouTube until the API project passes
YouTube's audit; the link still works for you signed in. Daily API
quota also applies (an upload costs ~1600 units of the default
10,000/day).

## Director chat agent

The Director is also a chat agent. **Director & Agents → 🧭 Director chat**
is a multi-turn conversation (session list; a new session is created only
when the first message is sent, and it persists across reloads). Ask plain
questions, or say **research …**, **troubleshoot …**, **fix …** (paste an
error log) and the Director runs the loop below inside the conversation,
showing the proposed diff with **Approve / Reject / Rollback** buttons.
**build an agent/app …** builds/orchestrates. In the main **Chat** tab,
pick **🧭 Director (chat agent)** in the Agent selector (Auto-detect also
routes research/troubleshoot/diagnose requests to the Director). Tools,
code search/running and applying fixes are owner-gated; without the owner
token the Director still answers plain questions with tools disabled and
says so. Provider failover/quota responses work as in Chat.

## Director research / troubleshoot / fix loop

Director & Agents → Mode: **🔧 Fix code issue**, **🩺 Troubleshoot**, or
**🔎 Research** (Build keeps the original agent/app builder). Paste a goal
or an error log. The Director then, with every step in the timeline and
Console:

1. **Researches** — live web search / pasted-URL fetch with sources, plus
   code search over the target (Workspace or Agent Bench repo).
2. **Reproduces** — runs the reproduce/verify command for a real exit code.
3. **Hypothesis + proposed diff** — smallest exact-match edit, shown as a
   unified diff.
4. **Approval gate** — Approve applies, Reject leaves files unchanged;
   ticking Auto-apply skips approval (backup + verify still run).
5. **Backup → apply → verify** — pre-fix backup under
   `workspace/.logs/director-backups/<run>/`, then the verify command
   (or `python -m py_compile` on edited Python files). On failure it
   iterates with the failure output (up to 3 iterations) and proposes the
   next diff. **⏪ Rollback** restores the backup byte-for-byte.

Owner token required (code-running/workspace-writing). Secrets are never
touched: `.env`, keys, credentials and `engine_config.json` are refused,
commands use `python -m pip` (never bare pip), and provider
quota/unavailable errors fail over to the next configured Engine provider
with the switch logged. Runs persist in `workspace/data/director-runs/`.
It is only as capable as the configured model + tools: it cannot browse
logged-in sites, see your screen, or fix what it cannot reproduce/verify.
