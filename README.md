# agentbench

Agent Bench: FastAPI app (`agent_web.py`) serving `index.html`, with a
workspace of agents, tools, apps, and data. Chat (one combined General + Director chat,
with Director tools and Agents as collapsibles in the same tab), Media
Studio (Image/Video/Audio/Story), Files (local + GitLab source), Apps
(import, Web IDE, running-app preview with streamed GUI), and Engine tabs.


## Chat + Media Studio parity (2026-12-27)

💬 Chat matches the preview layout (side-by-side screenshot
2026-12-27): ● Auto agent selection pill with the last-route line and
message-colour dots, "Chat input for: 💬 Auto-detect · General" pill
with the Open Media Studio pointer, 🔊 Agent voice panel (enable
read-replies, Voice by country search, voice + Speed + ▶ Test voice,
🎤 Mic row), ✦ Refine prompt panel, "💬 General request" composer with
Send request, session cards with 📁 Add project folder, 2D avatar card
(○ Ready pill, 🎤 Talk / 👋 Greet / 🔇 Voice off, "Send when I finish
speaking" — no country search/select in the avatar card, matching
the preview; country/accent is picked in 🔊 Agent voice), Agent flow
Sankey matching the preview (You → Auto Router → agent avatar
icon-nodes → Text/Image/Video/Actual outcomes, Director excluded,
filled ribbons at real counts, click a node to select it and edit its
avatar in the editor below the diagram, empty-state line when no flow
yet; counts/links/last route persist in the state volume across
recreate instead of resetting to Idle · 0; each agent is Active only
for 30 seconds after its own latest activity, then becomes Idle) and
🖥️ Console. Country/voice search boxes are readonly until focused so
browser email autofill cannot fill them.
General sends as General (no auto media/agent detection); switching
Auto↔General, Chat↔🎬 Media Studio or media mode retains each mode's open
session and transcript — only ➕ New chat starts fresh. Media Studio
(🖼️ Image · 🎬 Video · 🎙️ Audio · 📖 Story) keeps the same right rail:
the same **Agent flow** Sankey diagram + avatar editor with 🖥️ **Console** log below it
(resizable divider kept, refreshed on entering Media Studio); only the
animated avatar is General Chat only and hides in Media Studio. App-shell layout: every chat output
(General, Director, and each Media Studio mode) has no height value — it expands with the response
up to a `max-height` cap (72dvh) only, then scrolls internally. The panel, layout, centre card and
output wrapper do not stretch to the session-list/Agent-flow rail height, so a short response leaves
no big open empty space: ✦ Refine (4 options per category) and the multiline composer
(Enter send, Shift+Enter newline) sit directly below the response.

Media Studio: Story sources come from workspace data
(`GET /api/story`: reference_images, profile_sheets, video_clips,
video_projects; picked ids resolve server-side) with a country-voice
picker; Audio/Story creations persist into their mode's chat session and
folder list. Locally created profile sheets register immediately for
Video/Story with their audio-profile mapping (default None, merged into
`/api/video/character-sheets`). Image/Video camera: Auto angle/view,
range select, 0.5–5x zoom slider (Video keeps zoom motion too), badges
restore per message. Deleted media removes the chat item entirely;
Open full size/original is in-page at original size with Fit/Download;
⏳ hourglass animates on generation; refine-clip carries sheets and
references and shows the result.

## Run

```bash
python3 -m pip install -r requirements.txt
python3 agent_web.py        # http://localhost:8000
```

Dir paths derive from the build environment, never a hardcoded
preview/host path: workspace is `$AGENTBENCH_WORKSPACE` or
`<app dir>/workspace` (`/app/workspace` in Docker, `./workspace` in a
repo checkout), Engine config is `$AGENTBENCH_ENGINE_CONFIG` or
`<app dir>/.agentbench/engine_config.json`, state is
`$AGENTBENCH_STATE_DIR` (Docker volume `/app/state`). **One workspace tree and one Docker root only: tracked
`workspace/` in the repo, `/app/workspace` in Docker.** Host
`./workspace` beside `docker-compose.yml` is bind-mounted to
`/app/workspace`; the Dockerfile copies the same tree to
`/app/workspace` for a plain `docker run`. There is no
`seed-workspace/` and no seed/cache workspace path. Startup only
ensures category dirs and the Mark-LVIII config template exist under
`/app/workspace`; existing files are never overwritten or deleted.
Runtime state (`.logs/`, `.twelfth/`, generated media) and real secret
configs stay untracked/out of the image; the tracked Mark-LVIII
`api_keys.json` is an empty template — never commit it once a real
key is filled in. Localhost
and preview share the same workspace structure/features
(`apps/<project>/` project folders + shared `data/` only); media and sessions stay in
the preview and are not seeded to localhost. A populated localhost
workspace still receives missing structure/builtin-app files
missing-only. Path spellings all resolve to the one live copy:
`apps/Mark-LVIII/config/api_keys.json` (workspace-relative) =
`workspace/apps/Mark-LVIII/config/api_keys.json` (host, beside
`docker-compose.yml`) = `/app/workspace/apps/Mark-LVIII/config/api_keys.json`
(container; `pwd` inside the app is `/app/workspace/apps/Mark-LVIII`).
The nested-duplicate spelling `apps/workspace/apps/Mark-LVIII/config/...`
also folds to the same live file in Files and the Web IDE (workspace
and app scopes) instead of creating a second tree; if an older nested
duplicate config holds the key and the live copy does not, startup
adopts it into the live path (duplicate left untouched, live wins).
Owner-authenticated Files/Web IDE can edit/save/delete that live
config (atomic save, invalid JSON refused, 0600); unauthenticated
callers and app static/relay routes never receive secret configs.

## Project folders (`workspace/apps/<project>/`)

Tools, agents, apps, data and models that belong to the same
application are combined under its project folder (Hoang,
2026-12-30). Each project owns:

```text
apps/<project>/
  manifest.json   links agent(s), tools, app, data_dir, models_dir
  agent.json      its agent (core agents: agents/<id>.json)
  tools/          its tools (<name>.py + <name>.json)
  data/           its app data (app-data.json, deployments, ...)
  models/         its model profiles / local model caches
  index.html | main.py   the app itself
```

- **`apps/_core/`** — core Chat/Director agents (General, Analyst,
  Reporter, Coder, Director, Internet), the shared `web_access`
  tool, shared model profiles (`models/`) and Director runs
  (`data/director-runs/`). Hidden from the Apps list; not runnable.
- **`apps/git_deployer/`** — Git Deployer agent + `git_deployer`
  tool + app page + `data/` (deployments/jobs) + `models/`.
- **`apps/ancestry_tree/`** — Family Ancestry Helper agent + app +
  `data/app-data.json` (the tree) + `tools/` + `models/`.
- **`apps/media_studio/` + `apps/voice_studio/`** — Media Studio
  built-in capability fallbacks; app-data in each `data/`, local
  ZipVoice/Maya1 model caches in `media_studio/models/zipvoice|maya1`,
  runner scripts in `media_studio/tools/`.
- **`apps/Mark-LVIII/`** — standalone, encapsulated: Mark's
  internal `agents/ tools/ memory/ config/` are never merged into
  Agent Bench registries. It carries a `manifest.json`. (The
  `youtube_ai_console` app was deleted 2026-12-31; YouTube upload
  sign-in now happens in the draft upload form itself.)
- **`data/`** — shared data only: chat/media sessions, generated
  images/videos/audio, voice profiles, uploads, notes.
- **Legacy `agents/ tools/ models/ packages/ data/<app>/`** were
  moved into their proper app and deleted (Hoang, 2026-12-30). On a
  populated localhost the first start after pulling migrates any
  remaining legacy copies the same way — a newer legacy edit is
  adopted into the project folder first, pruned-agent/tool
  tombstones are deleted, shared `data/` is untouched — then
  removes the legacy copies and empty folders. Legacy path
  spellings (`agents/<id>.json`, `tools/<name>.py`, ...) fold to
  the proper `apps/<project>/` folder.
- `GET /api/packages` (alias `projects` in the response) serves the
  manifests; Agents list and Apps rows show 📦 project badges.
  New agents/tools/model profiles created in Chat land in
  `apps/_core/agents|tools|models/`.

## Engine provider slots and config files

The Engine tab has **5 slots**, each with its own
API key (masked, never shown again), model, and base URL. **Apply & make
active** on a slot saves it and makes it the provider Chat/Director use;
each slot card shows preview-style summary chips (kind / cost / speed +
credit chip), its **Select a model** dropdown (above the Model field)
lists preset models immediately
(with cost icons, no key or fetch needed) and **↻ Models** merges that
provider's live model list into the same dropdown (a failed fetch keeps
the preset list and names the problem beside it); **Clear key**
removes its saved key; **Capability details** on each slot expands what
that provider can do and what Agent Bench uses it for (table below).
Slots: Google GenAI (Gemini — free tier for selected models),
Anthropic Claude (paid/prepaid, **no free tier** — brought back
2026-12-30 as the one paid exception; default `claude-sonnet-5-6`),
OpenRouter (free models; default model `openrouter/free`), Ollama
(local, no key), and Custom (any OpenAI-compatible endpoint: base URL +
optional key + model — kept because it can point at a free/local
endpoint; its pricing is endpoint-dependent and labelled ❓, so a
paid-only custom endpoint has no free tier).
OpenRouter/Custom route through the OpenAI-compatible
client with that slot's base URL; GenAI and Claude use native SDKs.
(Other engines with no free tier — OpenAI, DeepSeek and
Mistral AI, and earlier Groq, Azure OpenAI, Together AI, xAI (Grok)
and LM Studio — were removed 2026-12-30: a saved config, `.env`
`ENGINE_PROVIDER`/`ENGINE_FAILOVER_ORDER`, or model profile naming them
loads safely with a plain Console note and a fallback to a remaining
provider, and their saved keys are dropped on the next Engine save.
Azure **Speech** country voices — `AZURE_SPEECH_KEY`/`AZURE_SPEECH_REGION`
— are a separate speech-only `.env` integration, not an Engine provider,
and are unaffected.)

### Provider capability details

Every slot also has an expandable **Capability details** panel in the
Engine UI — same layout/style as the hosted preview: rating pills
(Chat / Reasoning / Coding / Vision / Tool use), a Best for / API style /
Context / Speed / Cost / Privacy grid, detail bullets, the
credit / free-tier section, a per-model **cost guide** (relative tier +
terms + one-tap example model id) and the vendor source link — served
from the same server-side metadata
(`PROVIDER_CAPABILITIES` in `agent_web.py`) this table mirrors. Common to
every slot: Chat / Director / Story / prompt-refine text with streaming
chat replies, image attachments sent as vision input, and tool/function
calling attempted in the provider's format (native for GenAI/Claude,
OpenAI-format for the rest) — whether vision/tools actually work depends
on the model in the slot. Context sizes are classes, not exact numbers:
they vary by model. Auto-failover (same as the preview): quota / rate-limit, failure /
temporarily-unavailable (5xx/timeout/overload), blocked (401/403
auth/permission, suspended/revoked key, safety/region), and
model-gone (404/deprecated) errors switch to the next configured slot
(Console-only note; the provider that answers stays active); an
invalid request and context-too-long errors never switch. The Engine
tab shows the failover chain as chips (● Active → 🔀 Next on fail /
limit / block → …), a Failover #n / Next badge on every slot card, and
a **Save failover settings** button that saves the toggle/order without
changing the active provider. Each engine card also has a
**🔀 Failover priority** selector (1 = tried first after the active
provider fails; picking a number another engine holds swaps them and
saves the whole assignment at once, active provider unchanged). Local
slot (Ollama) joins failover only when named in the failover order or
active.

| Provider | Hosting / API key / base URL | Used in Agent Bench for | Capabilities (general vs wired here) | Context | Failover |
|---|---|---|---|---|---|
| Google GenAI (Gemini) | Cloud; key required (`GEMINI_API_KEY`, `GOOGLE_API_KEY` also read); base URL pre-filled | Chat/Director/Story/refine; **image generation + reference editing** (`IMAGE_MODEL`, default `gemini-3.1-flash-lite-image`, about $0.0336/1K image, paid only); **video generation — Gemini Omni 1.2 Flash via Interactions API, the only video provider** (`VIDEO_MODEL`, default `gemini-omni-1.2-flash`, paid only about $0.07/s at 720p; Veo preview endpoints shut down 2026-10-22); speech fallback tier (`SPEECH_MODEL`); reference detection / sheet vision checks | Chat ✓ · vision ✓ · image gen ✓ wired · video gen ✓ wired · TTS ✓ wired (fallback) · embeddings offered, not used · tools ✓ native · streaming ✓ | Large / very large, model-dependent | Eligible |
| Anthropic Claude | Cloud; key required (`ANTHROPIC_API_KEY`); base URL pre-filled | Chat/Director/Story/refine (native streaming + tool use + vision) | Chat ✓ · vision ✓ · image/video/TTS ✗ · embeddings not offered · tools ✓ native · streaming ✓. **Paid only, no free tier** | Large / very large, model-dependent | Eligible |
| OpenRouter | Cloud **aggregator** — one key reaches many vendors' models by `vendor/model` id; key required (`OPENROUTER_API_KEY`); base URL pre-filled | Chat/Director/Story/refine | Chat ✓ · vision/tools only if the routed model supports them · image/video/TTS not wired here · embeddings not used · streaming ✓. Capabilities, context, price and limits follow the routed model | Entirely routed-model-dependent | Eligible as one slot |
| Ollama (Local) | **Local**, no key; `OLLAMA_BASE_URL` (default `http://host.docker.internal:11434`) | Chat/Director/Story/refine with models you pulled; live list of installed models | Chat ✓ · vision only vision models · image/video/TTS ✗ · local embeddings exist, not used · tools model-dependent · streaming ✓. Speed/quality = your hardware + model size; pull the model first | Model + runtime settings; often smaller by default | **Opt-in** (named in failover order or active) |
| Custom (OpenAI-compatible) | Wherever your endpoint runs; **base URL required** (`CUSTOM_AI_BASE_URL`, no default), key optional (`CUSTOM_AI_API_KEY`), model free text (`CUSTOM_AI_MODEL`) | Chat/Director/Story/refine against any OpenAI-format endpoint (gateway, vLLM, another vendor) | Everything endpoint/model-dependent: chat if it speaks OpenAI chat format; vision/tools/streaming only if endpoint + model support them; image/video/TTS not wired; embeddings not used. Unsupported features surface as plain Console provider errors | Entirely endpoint/model-dependent | Eligible once base URL + model set |

Notes: the slot model is the **chat** model — GenAI image/video/speech
use their own `IMAGE_MODEL` / `VIDEO_MODEL` / `SPEECH_MODEL`, and media
generation needs the GenAI key regardless of
which slot is active for chat. Choosing a text-only slot as active does
not change the image/video/TTS routes.


### Credit available, free tier and usage (per provider)

Each slot's **Capability details** also lists its credit / free tier /
usage terms (published terms checked Dec 2026; provider terms can
change — the provider console is the source of truth). Where the
provider exposes a balance/usage read with the normal API key, a
**💳 Check credit / usage** button fetches the live figure with the
slot's configured key (key never shown/logged); elsewhere the note says
plainly that the balance is dashboard-only — Agent Bench never invents
a balance.

Each slot's **selected model** also shows a per-model **cost icon**
under its Model field, updating live as you type or pick, and every
fetched model in the ↻ Models list carries the same icon:
🆓 free model (OpenRouter `:free`), 🆓💲 free tier available
(selected Gemini Flash/Gemma models, within AI Studio quotas),
💲 paid/prepaid (Claude, paid OpenRouter models, Gemini
Pro/image/video/speech),
🏠 local free (Ollama), ❓ endpoint-dependent (Custom). It is a
classification from the terms below, not a per-token price — exact
pricing stays on the provider's pricing page.

- **Google GenAI (Gemini)** — Free tier: selected Gemini models free of
  charge, no credit card; per-project requests/min, tokens/min and
  requests/day limits (exact numbers per model in Google AI Studio;
  daily quota resets midnight Pacific); some models paid-only. No
  dollar credit on Free; paid is prepay/pay-as-you-go (Google AI
  Pro/Ultra subscribers can claim monthly API credits). No
  balance/usage API with a Gemini key — AI Studio Usage/Rate limits.


- **Anthropic Claude** — No free tier/trial/signup credit; prepaid
  usage credits (minimum $5) in the Claude Console; balance is
  dashboard-only with a normal key. Latest models vendor-checked
  2026-12-30: Sonnet 5.6 $2/$10, Opus 5.6 $4/$20, Haiku 5.5
  $0.10/$0.50 (prompts up to 100K tokens, then $0.50/$2.50), Fable
  5.2 $8/$40 per 1M in/out tokens.


- **OpenRouter** — Free models (`:free` ids / `openrouter/free`): 20
  requests/min, 50/day, rising to 1,000/day after buying 10+ credits
  lifetime; paid models draw prepaid credits (1 credit = $1). **Live
  check** (`GET /api/v1/key`): key usage today/week/month/total,
  per-key limit + remaining, free-tier flag; account total
  credits/usage too when the key is a management/admin key
  (`GET /api/v1/credits`), otherwise that line says so.


- **Ollama (Local)** — Free and local: no account, credits or usage
  metering; cost is your hardware/electricity/disk.
- **Custom** — Depends on your endpoint (kept because it can be a
  free/local endpoint; Agent Bench cannot verify its pricing, and a
  paid-only endpoint has no free tier); no standard balance API —
  check that provider's dashboard.

### Latest models and cost (vendor-checked 2026-12-30)

Deprecated models are removed: they never appear in presets, the
model-selection dropdown, or the ↻ Models live list (the fetch reports
how many were removed). A saved/.env/profile selection naming one is
migrated to its current replacement with a Console note, and typing
one in Engine and Applying substitutes the replacement with a warning.
Gemini 2.5 Flash/Pro were deprecated 2026-12-01 (routed to 3.5
Flash-Lite / 3.8 Flash), Veo preview endpoints shut down 2026-10-22,
and 2.5 TTS preview shut down 2026-12-18.

| Slot / use | Current model(s) | Cost |
|---|---|---|
| GenAI chat (default) | `gemini-3.5-flash-lite` | Free tier; paid $0.30 in / $2.50 out per 1M tokens |
| GenAI chat (stronger) | `gemini-3.8-flash`, `gemini-3.6-flash` | Free tier; paid $0.75/$3.75 per 1M through 2026-12-31, then $1.50/$7.50 |
| GenAI chat (newest) | `gemini-helium`, `gemini-4-hydrogen` | Free tier; paid $1.50/$7.50 per 1M |
| GenAI image | `gemini-3.1-flash-lite-image` | Paid only, about $0.0336 per 1K image |
| GenAI video | `gemini-omni-1.2-flash` | Paid only, about $0.023/s 360p, $0.07/s 720p, $0.104/s 1080p, $0.209/s 4K + $1.50/1M input |
| GenAI speech | `gemini-3.8-flash-lite-tts` | Free tier; paid $0.50/$6 per 1M through 2026-12-31, then $1/$12 (about $0.009/min, then $0.018/min) |
| Claude chat (default) | `claude-sonnet-5-6` (presets: Opus 5.6, Haiku 5.5, Fable 5.2, Sonnet/Opus 5.5) | Paid only, no free tier: Sonnet $2/$10, Opus $4/$20, Haiku $0.10/$0.50, Fable $8/$40 per 1M in/out |
| OpenRouter | `openrouter/free` + current `:free` models in the dropdown (list turns over; ↻ Models live fetch wins) | $0; 20/min, 50/day (1,000/day after $10 lifetime credits) |
| Ollama | `qwen3.5:4b` default; `gemma4:e4b`, `qwen3.5:9b`, `gemma4:12b`, `gpt-oss:20b` presets (pull first) | Local, free |
| Custom | Endpoint-defined | Endpoint-dependent |

**Auto-switch on limit / failure / unavailability / block:** with multiple providers configured, if
the active provider hits its quota / usage / rate limit, fails or is
temporarily unavailable (5xx / timeout / high demand / overloaded), or
is blocked (401/403 auth/permission, suspended/revoked key,
safety/region), or its model is gone (404/deprecated), the same chat
(or prompt-refine) request automatically retries on the next configured
provider — active first, then your failover order (Engine tab, default
slot order) — until one succeeds, and the provider that answers stays
active for the next request. Each switch is logged in the Console
log section only (`🔀 Switched provider: … hit its usage/quota limit →
…`) and shown as the last switch in Engine; it is never posted in chat,
so the avatar reads only the final answer. The exhausted provider cools
down (default 300s) so the next request starts past it. An invalid
request and context-too-long errors do not switch. Toggle or
reorder in Engine (**Save failover settings** — saving does not change
the active provider), or via `ENGINE_FAILOVER` / `ENGINE_FAILOVER_ORDER` in
`.env`. Provider error detail — including every configured provider
being at its limit, with the providers tried listed in order — is
recorded in Console only, never posted in chat. The one chat-visible
outcome: in Chat (including Director plain chat), when every selected
provider in the chain hits its usage/quota/rate limit or is temporarily
unavailable and none succeeds, the assistant reply is exactly
“All selected providers' usage limits reached or temporary unavailable.
Try again later.” — persisted in the session and read aloud like any
final answer, with no provider names or error detail in chat. Auth,
invalid-model, and context errors keep the Console-only behavior with
no such default reply; media/audio creation keeps its local-app
fallback below.

**Local-app fallback for media/audio:** if every provider hits its usage
limit during image or video creation, generation switches to the local
`media_studio` app; audio switches to the local `voice_studio` app (there
is no `voice_media` app). The prompt/text and options are carried into
that app (`apps/<app>/data/app-data.json`, `fallback_handoff`, visible when you
open it in Apps), the switch is logged in Console only
(`🔀 Switched to local media_studio app (usage limit)`; never in chat),
and a local result is generated and saved back to the session/Files
(procedural local image / ffmpeg-animated preview frame / espeak voice).
Toggle in Engine or `LOCAL_MEDIA_FALLBACK=false` in `.env` (default on).
If the local app is missing, the error says so plainly and the prompt is
preserved in the session.

There are two config files for the same slots. Precedence:
**environment / `.env` > saved `engine_config.json` > defaults**.

### 1) `.env` (beside `docker-compose.yml`, never commit it)

A temporary sample is tracked as **`.env.example`** (empty placeholders
only) — copy it and fill in the copy: `cp .env.example .env`. Never put
real keys in `.env.example`, and never commit `.env` (gitignored; only
the template is tracked). Fill only the providers you use; leave the
rest blank. After editing, recreate the container
(`docker compose up --build --force-recreate`) — a plain restart does
not reload `.env`.

```env
# --- Active provider (optional; Engine UI Apply also sets this) ---
ENGINE_PROVIDER=genai
MODEL_NAME=gemini-3.5-flash-lite

# --- Provider auto-failover on usage limit (default on) ---
ENGINE_FAILOVER=true
LOCAL_MEDIA_FALLBACK=true
# ENGINE_FAILOVER_ORDER=genai,claude,openrouter,ollama,custom
# ENGINE_FAILOVER_COOLDOWN_SECONDS=300

# --- Provider API keys (one slot each) ---
GEMINI_API_KEY=
OPENROUTER_API_KEY=
OLLAMA_BASE_URL=http://host.docker.internal:11434
CUSTOM_AI_BASE_URL=https://your-endpoint.example/v1
CUSTOM_AI_API_KEY=
CUSTOM_AI_MODEL=your-model-name

# --- Optional base-URL overrides ---
# OPENROUTER_BASE_URL=https://openrouter.ai/api/v1
# GEMINI_BASE_URL=https://generativelanguage.googleapis.com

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
    "openrouter": "openrouter/free",
    "ollama": "qwen3.5:4b",
    "custom": "your-model-name"
  },
  "temperatures": {  // independent per engine; null = unset for that engine only (no temperature sent to it)
    // Claude never receives temperature at all: anthropic SDK 2.x removed the parameter, so its provider default always applies.
    "genai": 0.3, "claude": null, "openrouter": 0.3, "ollama": 0.3, "custom": 0.3
  },
  "temperature": 0.3,  // legacy mirror of the active engine
  "failover_enabled": true,
  "failover_order": ["genai", "openrouter"],
  "urls": {
    "genai": "https://generativelanguage.googleapis.com",
    "openrouter": "https://openrouter.ai/api/v1",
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
#   #   #   AGENTBENCH_OWNER_TOKEN=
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
  -v agentbench-config:/app/.agentbench \
  -v agentbench-state:/app/state agent-bench
```

The image copies **all** root Python modules (`agent_web.py`,
`twelfth_backend.py`, `twelfth_voice_story.py`, `thirteenth_video.py`)
plus `index.html` and the tracked `workspace/` tree at the one
Docker root (`COPY workspace ./workspace` -> `/app/workspace`);
copying only
`agent_web.py`/`index.html` caused startup errors
`No module named 'twelfth_backend' / 'thirteenth_video'`.
`.dockerignore` keeps `.env`, `.venv`, and caches out of the image.

`PYTHONPATH` must contain only `/app` (the code dir) — never
`/app/workspace`. Python lists `sys.path` directories during imports,
so a stale/unreadable workspace bind mount there crashed startup inside
FastAPI with `OSError: [Errno 5] Input/output error: '/app/workspace'`.
App Python environments and the pip wheel cache live on the `agentbench-state` volume at `/app/state` (`AGENTBENCH_STATE_DIR`), not in the bind-mounted workspace `.twelfth` folder. Each app venv is isolated from Agent Bench's own packages (no system site-packages): an app's pinned requirements install into its own venv only, so pip never tries to uninstall a newer system copy (e.g. `Can't uninstall 'google-genai'` / `cryptography`). Existing venvs are repaired in place on next Run; packages an app imports must be in its `requirements.txt` (the import audit appends missing ones).

The entrypoint fixes workspace/config ownership, then drops to the
unprivileged `agentbench` user (uid 10001). Ownership fixing is
top-level only by default (workspace, category dirs, app `config/`
dirs) and the startup file count is capped/pruned — a recursive
`chown`/full count over a workspace holding app `.venv` folders
(30k+ files) on a bind mount used to stall startup for minutes after
the `entrypoint workspace=... files=...` log line. For a deep fix set
`AGENTBENCH_FIX_OWNERSHIP=background` in `.env` (runs while the app
starts) or `=recursive` (blocking, slow on large workspaces). If the workspace mount is
stale, startup now fails with plain recovery steps instead of a
traceback: check the host `./workspace` folder exists, then
`docker compose down` + `docker compose up --build` (keeps your files
and the config volume; on Docker Desktop also try restarting Docker
Desktop). Avoid `docker compose down -v` unless you intend to delete
the Engine config volume (saved API keys).

If the local workspace shows empty: the Docker root is
`/app/workspace`, bind-mounted from host `./workspace` beside
`docker-compose.yml`. An empty Files section means that host folder
is empty or compose was run from a different folder — there is no
second seed/cache copy to restore from. Run compose from the repo
root whose `./workspace` holds your files; if the tracked tree was
deleted/emptied, restore it first with `git restore -- workspace`,
then `docker compose up --build --force-recreate` (never `down -v`).
Startup logs the exact root and warns plainly when it is effectively
empty. `workspace/apps/Mark-LVIII/config/api_keys.json` (container:
`/app/workspace/apps/Mark-LVIII/config/api_keys.json`) is created as
an empty template (`os_system: linux`, 0600) if missing so Mark can
initialise; an Engine/.env key is pulled in, otherwise enter it in
Mark's GUI. Older clones may still have a leftover `seed-workspace/`
folder from the previous layout — it is no longer used; delete that
folder locally (your `workspace/` files are untouched).
Startup always logs `Workspace: /app/workspace (N file(s); host bind
mount ./workspace beside docker-compose.yml)` in the server log and
Console. `--force-recreate` preserves that bind mount and the config
volume, so an empty workspace after recreate means compose was run
from a different directory/project mounting a different `./workspace`
— check `pwd`, `ls ./workspace`, and `docker compose config` on the
host from the repo root that holds your files.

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
profile. Neither model is baked into the image and no download URL/hash is
invented: configure a local runner command + model dir
(`ZIPVOICE_RUNNER_CMD`/`ZIPVOICE_MODEL_DIR`, `MAYA1_RUNNER_CMD`/
`MAYA1_MODEL_DIR` in `.env`, see `.env.example` and `voice_runners.py`
for the request/result JSON protocol), or provision a single model file
from a https URL *with* its SHA-256 (`*_MODEL_URL` + `*_MODEL_SHA256`;
unverified downloads are refused). Unconfigured, clone/style speak
fails plainly with the missing pieces named — never a substitute
voice. Expect minutes per clip on CPU.
A 10–30s voice sample clones closer than a ~3s one.

**Voice styles from a text description:** Audio → Create a voice profile →
Start from → "🎭 Create a new voice style from a text description (Maya1)"
(or Save as voice style in the Maya1 panel) saves a named style
(name + description + language + emotion tags, `kind: "style"` in
`data/voice_profiles.json`). It is selectable in Speak with (its own
"Your voice styles (designed)" group), Story, sheet audio mapping and
agent voice, and speaks only via Maya1 design from its description —
never a clone or a default-voice substitute; if Maya1 is unavailable it
fails plainly. **Turn a style into a profile:** in the Voice profiles
list, a style's "🎙️ Turn into voice profile" button has Maya1 speak a
sample sentence from the description and saves that audio as a new
clone profile's original sample (selectable/cloneable like any profile);
the original style is kept unless you choose to remove it. A voice-style
clip itself also has **"🎙️ Save as voice profile"** (in the Audio chat
bubble and on its Files → Audio card): that exact clip becomes the new
clone profile's sample, auto-selected in Speak with, no regeneration.
Audio clips can be moved with **Move to folder** on the clip / Files →
Audio card (pick a project folder or "＋ New folder…", or drag onto a
folder chip/group). The Voice profiles list in Audio is collapsible
(Collapse/Expand, remembered per browser).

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

## Missing imports auto-install on Run

View/Run audits the app's top-level Python imports against
`requirements.txt` before starting. A distribution the app imports but
never listed is appended to
`requirements.txt` and installed into the app environment on that Run,
instead of the app dying on `ModuleNotFoundError`. A matching
requirements hash stamp no longer skips pip when packages are actually
missing from the app environment. Windows-only distributions listed
without a platform marker (e.g. Mark-LVIII's `pywin32`, which has no
Linux build and made pip fail with "No matching distribution found for
pywin32") are skipped on Linux — logged in the install output, filtered
into a generated `.agentbench-requirements.filtered.txt` copy, with the
app's own `requirements.txt` unchanged — and do not count as missing on
later Runs.

## Interrupted pip installs resume automatically

Web IDE terminal `python -m pip install …`, the IDE **Install
requirements** button, and Apps Run requirements installs stream live
output and enforce their timeout even while pip prints nothing. If an
attempt is interrupted (timeout, killed runner, signal — the old
"terminal runner stopped without reporting an exit code"), it resumes
once automatically with `python -m pip` in the same scope environment:
packages already installed stay installed and downloaded wheels are
reused from the shared pip cache, so no manual re-run is needed. If the
resumed attempt also fails, the terminal/backend log says plainly why
(timeout, signal, or exit code). Bare `pip`/`pip3` and `python3 -m pip`
typed in the terminal are rewritten to the scope python's `-m pip`.

## Mark-LVIII keys from Engine settings

Mark-LVIII's keys pull from **Engine settings for all providers**: on
Clone/Import, Run, and GUI status the server writes every provider key
configured in Engine — saved `engine_config.json` (Engine Apply) or its
`.env` var, env winning as in Engine itself — into
`apps/Mark-LVIII/config/api_keys.json` (0600), `gemini_api_key` from the
Google GenAI slot (`GEMINI_API_KEY`/`GOOGLE_API_KEY`), plus
`openrouter_api_key` and `custom_ai_api_key` when
configured. No key
typing is needed. Manual entry is **GUI-first**: it happens in
Mark-LVIII's own GUI (INITIALISATION REQUIRED overlay — click its
GEMINI API KEY field in the streamed window, type/paste, click
▸ INITIALISE SYSTEMS; that writes the config and releases the wait
in the same process, no restart), and the overlay re-shows/raises/
focuses itself while setup waits so it cannot stay buried behind
INITIALISING. **Fallback:** if first-run setup still waits ~8s
without releasing (overlay not visible/reachable in the streamed
frame), a "Setup fallback" panel appears inside the GUI viewer —
enter the key (or "No key — use a local model") there and it writes
the same `config/api_keys.json` atomically (0600, other fields
preserved); Mark re-reads it within ~1s and leaves INITIALISING
without a restart. "Use the GUI instead" dismisses the fallback for
that run. Keys are never echoed, logged, served unauthenticated, or
committed (owner-authenticated Files/Web IDE edit is allowed). A value typed
manually in the GUI overrides Engine/.env for that field and is never
overwritten; changing a key in Engine (Apply) or `.env` updates an
Engine-initialized config on the next Run/status and restarts a waiting
app once. `os_system` is written as `linux` in Docker. Setup writes a valid
`os_system` (`linux` in Docker; earlier `agentbench` values are repaired
on Run/status). An empty/invalid/missing `config/api_keys.json` is
repaired to valid JSON before Mark starts (atomic temp-file replace,
config dir created, 0600; a read-only file in a writable dir is
replaced so the GUI save can write it, and the entrypoint chowns
`apps/*/config` to the app user) — a failed save is shown plainly as
"Unable to save config: …" in the viewer/Console instead of hanging
on INITIALISING with an empty file, and
the GUI panel shows initializing elapsed time plus the backend-log
diagnosis, flagging stuck after 60s. Mark-LVIII is a Qt window with no
listening port, so ready/initializing is judged by its own log marker
(Initialised/LISTENING/Gemini Live connected) or speaker audio, never
by the assigned backend port. A backend started before the GUI bridge
(display/Pulse/Xauthority) was ready is auto-restarted once per backend
process; one stuck on INITIALISING is NOT auto-restarted (that loops
INITIALISING) — the panel names the specific cause from the backend log
(key rejected, quota, network, audio device, display) with the last log
lines and a manual ↻ Restart button. Only a Gemini-key/`os_system`
change restarts a running app once; re-syncing other provider fields
never restarts it. Switching Agent Bench tabs pauses GUI frame/status
polling and reattaches to the same viewer/backend/audio on return —
it never resets the viewer or restarts the app. **Open in full** fits
the GUI frame to the viewport preserving aspect ratio, centred, with
controls aligned below/above and click/hover coordinates mapped
through the letterboxed displayed image (Esc or Exit full returns). The Xvfb display uses a real
MIT-MAGIC-COOKIE Xauthority file (0600, mirrored to `$HOME/.Xauthority`),
not an empty file, so `Xlib.xauth: warning, no xauthority details
available` should not appear. The virtual display is spawned and
socket-verified on demand (stale X sockets cleared, `-ac` fallback if
cookie auth fails); if the GUI frame grab ever fails, the viewer shows
the plain server reason with retry/backoff instead of a blank image,
and `GET /api/apps/<app>/gui/status` reports `display_error` /
`frame_error`. Pairing is one-time: if no GUI frame has actually
decoded, a watchdog re-arms pairing (`gui/pairing/mint` + `verify`)
and frame/status polling every 8s, bounded at 5 retries, then shows a
plain blank-preview message with **Re-pair** (resets the bound) and
**Restart app** instead of a silent blank page; the frame poll never
stops permanently on a 4xx. Chrome's
`GET /.well-known/appspecific/com.chrome.devtools.json` DevTools
discovery probe is answered `200 {}` by Agent Bench and by the app
backend relay, so it no longer 404s beside the Mark preview.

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
(Director above Agents/Model Profiles/Custom Tools) · **Engine**. *(Superseded 2026-12-30: General Chat + Director combined in the Chat tab — Director mode in the Agent selector, Director tools and Agents as collapsibles under the same Chat tab; no separate Director & Agents tab.)*

In Media Studio → Video, the Video Options, Image Profile and
Character Voice panels are each collapsible and collapsed by default
on first load (header summaries show length/aspect/quality, picked
sheet count and voice name; a toggled open/closed choice is
remembered per device). Video Creation takes up to 6 Image Profiles / Character Sheets; each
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
A landscape import then uses **📱 Convert to portrait (9:16 MP4)** as usual.
Default size limit 2 GB
(`VIDEO_IMPORT_MAX_MB` in `.env`). Owner-token gated.

## Convert video to portrait (2026-12-22)

Files → Videos: a landscape video shows its dimensions and a
"📱 Convert to portrait (9:16 MP4)" button (Center-crop by default, or
Fit + blur pad). One combined ffmpeg pass makes it portrait **and** an
actual MP4 (H.264/yuv420p + AAC, faststart) at the same time, as a
background job with progress, preserving audio, creating a single new
`<name>-portrait.mp4` (720x1280) in the same project folder — the
original is unchanged, with no second conversion needed. Portrait videos show a PORTRAIT 9:16 badge and
no convert button. Owner-token gated like other workspace writes.

## Director chat agent

General and Director are **one combined chat** like the preview: one
session list, one composer, one thread/output, and **no
General/Director toggle or selector** separating them. General
requests auto-route to the sub-agents; Director-type requests
("Director, …", build/create an agent/tool/app, research/investigate,
troubleshoot/fix, approvals/workspace questions, agreeing to a
Director plan) auto-route to the Director **in the same
conversation/session**, so mixed history stays one session. Existing
Director sessions merge into the Chat session list. The composer
carries the Director **Target** and **Auto-approve** checkbox for
Director turns. The chat section carries no “General + 🎯 Director”
title. **🎯 Director tools** collapsible below the chat holds only the
orchestrator, output, approvals and decisions. Tools, code
search/running and applying fixes are owner-gated; without the owner
token the Director still answers plain questions with tools disabled and
says so. Provider failover/quota responses work as in Chat.

Below the General chat input, **🌐 Translate replies** + a country
picker (every country, flag + language + locale, remembered per
device) translates General/Director reply **text** into the selected
country's primary language — headlines included, Markdown and
source links intact, strict formats such as ONLY JSON keeping their
keys with translated values. The finished reply is translated
server-side before it is shown, saved or read aloud (a system
direction alone left replies in English while only the voice
switched), so the agent voice reads the translated text; a
translated reply therefore arrives whole instead of streaming.
Media modes never translate. With no Engine provider configured
(or translation otherwise failing), the reply/headlines are shown
untranslated with a plain note, never silently. Clicking a language (or switching
translation on) also changes the 🔊 Agent voice to that
language/country — the same real server voice (exact, or labelled
nearest/language-only), gender kept, avatar following; a saved
clone profile keeps its exact sample with the country as its
accent locale. The switch is silent (status line only), loading
the saved pick does not re-aim the voice, turning translation off
does not move it back, and dictation language is untouched.

Live news renders for any news ask — "breaking news", "world
news", "tech/sports/business/local news", "news about <topic>",
"latest headlines", "top stories", "what's happening in <place>",
longer current-facts questions ("what is the latest on Iran and
oil prices…"), "what's new…", "current situation in…", and story
follow-ups ("tell me more" fetches more on the session's last
news topic) — fetched live at send time from several independent
sources (Google News, Bing News, BBC/NPR category feeds,
DuckDuckGo News, Guardian/Al Jazeera for top stories) with
retry, broadened-topic retry, labelled top-headlines fallback and
labelled last-good cache if every source is unreachable, and
rendered directly as professional bullets (bold headline, source
name linked, never a full source URL, Published/Summary when the
feed carries them). Per-source failure detail (HTTP status, size,
content type) is in the Console log; a failed fetch says so
plainly and invents nothing. Every headline
in a Chat news reply — breaking/topic/top, translated,
cached/fallback, follow-up and after reload — carries its own
**🎬 Generate YouTube prompt** button (plus 📋 copy) right at that
headline bullet, opening the form with that headline as Topic and
its source; non-news lists get none. Clicking it opens
a popup form showing ONE actual prompt built from the selected
**prompt template** instruction saved under `workspace/data/prompt_template/`
(the template's line items are not listed in the form)
(the form as **Prompt Template #1**, seeded missing-only and never
overwriting your edits; its last two inputs — Title suffix and
Hashtags rule — were removed, hashtags are requested internally in
the structured description and auto-filled at upload). The popup
has a template selector (selection remembered), **✏️ Modify
template** to edit the template instruction itself (Topic/Source
are placeholders filled from the clicked headline), **💾 Update
template**, **＋ Save as new template** and **🗑 Delete template**
(confirm first, owner token required; deleting the last template
offers Restore Prompt Template #1 instead of reseeding silently).
Template line items: intro, target format, Topic (the clicked
headline passes through, with its source as its own field),
bold-challenge angle, 24–30-word/10-second length, stakes rule,
Speaker A (skeptical pragmatist) vs Speaker B (bold optimist)
format, `scene_prompt` rule, viral-question `title` rule, hook
rule, ending/loop rule, who-benefits/who-pays beat, corruption
accountability check, alleged/reportedly wording rules and the
1–3-word keyword rule (no reply-format line item — the structured
script format is supplied internally by the server). Note: editing
Prompt Template #1 modifies its tracked seed file, so `git status`
shows it locally — commit/stash it before a pull that touches it.
Edit the actual prompt itself for this headline — that changes
this draft only, never the saved template (switching template or
↺ Reset from template rebuilds it, 📋 Copy prompt copies it;
the template line items are listed only inside ✏️ Modify
template), then
**🎬 Submit — generate draft video** preselects Portrait 9:16,
Extra long 10s and Low 360p in the Video options and redirects you
to a fresh Media Studio → Video chat — nothing is posted in the
main General chat. The assembled prompt runs as an ephemeral
script turn (`youtube_script` bypass: Director, headlines and live
search never see it, tools disabled, prompt and script reply are
persisted in no chat session; detail in Console). The structured
draft script (`keyword`, `hook`, `scene_prompt`, `turns`, `script`,
`title`, `description`) is parsed and the draft is then posted in
that Video chat as its first prompt, which creates the Video
session itself (titled internally from the headline/Topic — the
Topic is not reposted at the top of the Video-chat post; previous
Video session untouched; narration length defaults to about
24–30 words, breathing room) with the portrait 9:16, 10s, 360p draft preview
generating there; manual option changes still work afterwards. The
script turn is hard-bounded so it cannot hang on the status bubble:
35s per provider with failover to the next configured provider and
90s overall including translation (tunable via
`AGENTBENCH_YT_SCRIPT_PROVIDER_TIMEOUT_SEC` /
`AGENTBENCH_YT_SCRIPT_OVERALL_TIMEOUT_SEC`), live elapsed time and
a **✕ Cancel** button in the Video chat, per-attempt detail in
Console, and a plain error with **↻ Retry draft script** (same
built prompt, same Video chat) on timeout/provider failure/no key.
A prose/non-JSON script reply auto-retries once with a lean repair
prompt inside the same deadline; still unusable shows a plain error
in the Video chat and creates no session and no video. Headline buttons are detected
structurally, so translated headlines keep them. An empty Topic
is refused in the form instead of submitting.

Once the draft's actual video is generated, its player carries an
**⬆ Upload to YouTube** button. It opens an upload form with the
draft video, channel `UC31NPJPYJQ4_X7FtQB9aVog`, the script title
prefilled, and the description auto-filled with its hashtags
(editable; privacy defaults to Private with a **🌐 Go public**
checkbox — unchecked uploads Private, checked uploads Public, and
the Privacy select mirrors the checkbox so they never contradict,
Unlisted still pickable from the select — plus category, tags and a
made-for-kids declaration). The form always shows/uploads the
actual generated video, never its preview still (a preview path
resolves through clip metadata to the clip). Upload is two
explicit steps. **Step 1 — 🎞 Convert to MP4** runs the
registered **mp4_converter** tool (`apps/media_studio/tools/`,
listed in tools and usable by Director/agents): any draft source
(webm/mov/mp4) converts beside the original (original unchanged)
to `<stem>-youtube.mp4` — H.264 + yuv420p + AAC + faststart,
ffprobe/container verified so a renamed file cannot pass; an
already-compliant MP4 is shown as the verified file itself. The
Conversion progress (elapsed seconds) shows in the step-1
panel itself, and the converted file is then **shown before
upload** and scrolled into view: player preview, filename, size,
duration, resolution, codecs, and open/download links, with
↻ Reconvert available; reopening the form shows an existing
verified `<stem>-youtube.mp4` immediately. editing title/description
does not invalidate it, and a conversion failure shows the exact
cause in the step-1 box and Console (missing ffmpeg/ffprobe by
name, source file/codecs, ffmpeg exit code and stderr tail,
timeout, unwritable output folder, or which verification check
failed — never a generic "Something went wrong"), with no
partial file kept and no upload attempt. The Docker image
installs ffmpeg/ffprobe and the build asserts libx264 exists. **Step 2 — ⬆ Upload to YouTube**
enables only after sign-in and the converted file is shown, and
uploads exactly that shown file (the server refuses an upload
with no shown converted MP4). Nothing auto-uploads after
conversion (owner token required); the
signed-in account is verified to be on that channel first, and a
mismatch uploads nothing. Google authentication happens in the
form itself: it checks sign-in status on open, and if the token is
missing/expired/revoked it shows **🔐 Sign in with Google** there
(new tab; the filled title/description/hashtags/privacy stay
as-is, Upload enables once the channel verifies). The form notes
that Google's “app currently being tested / only continue if you
know the developer” warning is expected for your own OAuth app in
Testing mode — click Continue (the developer is you), choose the
channel account, and allow YouTube upload; a blocked account must
be added under Google Cloud Console → APIs & Services → OAuth
consent screen → Test users, publishing the app (Testing → In
production) removes the testing warning long-term (an
unverified-app warning may remain until Google verification), and
Testing-mode refresh tokens expire after 7 days. Auth files live
server-side in `.agentbench/youtube/` beside the Engine config
(gitignored, 0600, never shown/logged/committed); if
`client_secrets.json` is missing the form offers an upload for it
(Google Cloud Console → YouTube Data API v3 → Credentials → OAuth
client ID → Desktop app → download JSON). A Desktop-app client
returns sign-in to `http://localhost:8000/` automatically (loopback
origins are pinned to port 8000, so opening the form through
another local port cannot strand the redirect there); a
Web-app client needs `http://localhost:8000/api/youtube/oauth/callback`
registered as an authorized redirect URI. If the sign-in tab
instead lands on another port or a page that does not load, the
form's paste-back field (opened automatically after Sign in)
accepts the full redirect URL copied from the address bar — paste
it right away, the code expires within minutes and is single-use. On first start after
this update, a leftover `apps/youtube_ai_console/` folder has its
real `client_secrets.json`/`token.json` migrated into
`.agentbench/youtube/` and is then deleted. A successful upload records the video id/link on the clip,
and uploading the same draft again asks first. This is scoped to
generated YouTube Shorts drafts; the Files → Videos upload section
removed earlier stays removed.

## Director research / troubleshoot / fix loop

Chat → 🎯 Director tools (collapsible) → Mode: **🔧 Fix code issue**, **🩺 Troubleshoot**, or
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

## Prompt refinement — short key options per category

The ✦ Refine dropdown shows **only the four key recommendations for the
current category** — General chat, Image, Audio, or Video — never a mixed
list: General (Clear & concise · Step by step · Explain simply · Compare
options), Image (Photorealistic · Cinematic · Product
shot · Illustration), Audio (Natural narration · Warm & friendly ·
Energetic promo · Calm storytelling), Video
(Cinematic · Product demo · Social short · Documentary).
Switching composer swaps the list and remembers each category's pick.
Options show the short label only — no “Key: …” description line.
Refined prompts stay short (one line for Image/Video, spoken words only for
Audio, so no delivery label is ever read aloud). Refine still replaces only
the typed text in place — session, mode, and attachments are untouched.

## Chat parity + agent voice (2026-12-23, refreshed 2026-12-27)

Chat opens like the preview: **Auto-detect · General** mode pills only
(Image/Video/Audio/Story live in Media Studio, with the Open Media Studio
pointer; legacy media buttons are hidden in Chat even before scripts run),
full-height session list with count/New/search/folders, Agent selector
(Auto / Director), a labelled **🔊 Agent voice** panel (enable read-replies,
country/voice search with visible matching ♀/♂ pick buttons, Test voice,
Pause/Resume, Stop, speed, mic device/language + Test mic), Refine prompt,
paperclip-in-composer upload, avatar above **Agent flow**, and **Console**
below it. Avatar controls include Talk, Greet, Pause/Resume, Stop and Voice.

**Voice enable:** the **🔇/🔊 Voice** toggle in Chat (incl. the Director collapsible)
makes the agent read its replies aloud; the choice and the speaking voice
persist across reloads. Auto read-aloud is only for a normal main-Chat
reply: Media Studio generation and the YouTube Shorts draft flow (script
turn, status/error, Video-session creation, script JSON, completion
notices) never trigger the agent/avatar voice automatically, in main
Chat or anywhere else — 🔊 Read to me on a message still reads it when
pressed. The default is a **real server country voice** —
a named neural voice for your browser locale when one exists exactly,
otherwise en-US — never the browser/device language voice. The selector
groups, in order: **🌐 Real server country voices — exact accent** (every
named voice, flag + country A–Z, female and male separately, e.g.
`🇻🇳 Vietnam · vi-VN — HoaiMyNeural ♀` / `NamMinhNeural ♂`),
**🌐 Server — nearest accent** for countries with no exact voice (labelled,
e.g. `🇯🇲 Jamaica · en-JM → nearest en-US (United States) — AriaNeural ♀` /
`GuyNeural ♂`),
**language-only/simulated** entries for languages with no neural voice.
**Every country offers both a female and a male option**: exact where the
catalog has that gender, otherwise a labelled nearest-accent voice of that
gender, otherwise a gendered language-only/simulated option (`Female (F)` /
`Male (M)`, espeak variant / Gemini persona of that gender). A country whose
exact catalog voice exists for only one gender is completed the same way —
the other gender is never silently substituted or missing.
your saved voice profiles/styles (cloned from their exact sample, never a
default substitute), and **🖥 Browser/device voices last** as an explicit
optional group (they depend on this computer and are not a real country
accent). No provider has a native voice for all 250 countries: the voice
panel shows the honest computed coverage (male + female option 250/250
countries, exact pair P · completed by nearest/language-only Q; exact
native voice X/250 countries · nearest accent Y · language-only/simulated
Z) from the live
catalog. The catalog is the live Edge neural voice list (unofficial,
online, no key; cached 24h, with a bundled catalog offline). Optional
**Azure Speech** (`AZURE_SPEECH_KEY` + `AZURE_SPEECH_REGION` in `.env`,
speech-only, not an Engine provider) adds its official voices, labelled
Azure. Selecting a country voice in 🔊 Agent voice switches to that
country's real server voice (keeping your current gender — every country
has both options) and the avatar face/accent follows it; there is no
separate country search/select in the avatar card. A clone profile/Maya1
style keeps its exact sample/design.
Synthesis order: exact Edge/Azure → nearest same-language neural →
gTTS only with an explicit accent TLD → espeak language voice
(language-only) → Gemini prompted accent (simulated); a language with no
neural voice never silently becomes en-US. The status line always names
the actual provider, exact voice, locale and tier. If server/profile
speech fails there is **no automatic browser fallback** — a plain error
with **Retry** and an explicit **Use browser voice instead** button.
Media Studio **Audio → Speak with** and **Video → Country language /
voice profile** both offer the same choice: your saved voice
profiles/styles plus the real server country voices (male + female per
country). The Video pick is remembered, travels with the preview turn,
View actual video, and Refine this clip, and sets the dialogue/narration
country language/accent; a character sheet's mapped voice profile still
wins for that character, and a clone profile is never replaced by a
default voice.
The **Search country / voice…** box beside each voice selector (Chat,
Director, Audio Speak with, Video voice, Refine this clip, avatar
country) filters that selector only — Video and Audio searches are
independent. Matching is strict: the option's own country, language,
locale, voice name and male/female (so "vietnam male" shows only the
Vietnamese male voice, and "united states" does not pull in every
nearest-accent option that points at en-US). The dropdown is rebuilt
with only the matches and a match count; your current pick is kept as
a labelled placeholder while it is hidden by the search, and clearing
the box restores the full list with your pick intact.
Dictation language stays separate — it is the language you speak, not the
avatar's accent. Every assistant message also has **🔊 Read to me / ⏹ Stop**.

**Video camera options.** Media Studio → Video also offers **Camera
angle** (eye-level, low, high, overhead/top-down, dutch tilt,
over-shoulder, POV, aerial/drone), **Camera view** (wide, full, medium,
medium close-up, close-up, extreme close-up), **Range** (close, medium,
long, extreme long) and **Zoom** (none, slow/fast zoom in or out).
Picks are remembered, shown in the options badge, stored on the clip,
and written into the preview-frame prompt (composed from that angle,
view and range) and the View-actual-video motion prompt (starting from
that exact preview frame, then moving only as the camera direction
requires). Refine this clip can change each one (empty = keep). Veo
has no camera API parameters, so these are prompt-level directions,
validated server-side like length/quality/view.

**Image camera options.** Media Studio → Image offers the same
**Camera angle**, **Camera view** and **Range** choices, plus still-photo
**Zoom** framing (0.5x ultra-wide, 0.75x wide, 1x standard, 2x/3x
telephoto, 5x super-telephoto). Picks are remembered, shown in the
options badge, stored on the image message, restored when its session
reopens, and written into the image-generation prompt. For a profile
sheet the four-view layout takes precedence for angle/view, while the
selected range and zoom framing apply consistently to each view.
Validated server-side; an invalid camera value is a plain 400.

**Responsive layout.** Resizing the browser keeps styling intact: stored session/flow pane widths are clamped to the viewport, the Agent flow + Console rail moves below the centre column at narrower widths, and everything stacks to one column on small windows with no horizontal scroll. The avatar stays General Chat only; Media Studio keeps Agent flow + Console.
