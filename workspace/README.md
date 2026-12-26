# Agent Bench workspace

This directory is mounted into the app as `/app/workspace`
(see `docker-compose.yml`: `./workspace:/app/workspace`).

- `agents/` — sub-agent definitions, one `<id>.json` per agent. The four
  built-in agents (General Assistant, File Analyst, News Reporter, Python
  Developer) plus Text-to-Speech and Voice Profile are seeded by
  `agent_web.py` if their files are missing; the files here add the
  Text-to-Image, Text-to-Video and Voice Recorder agents, the Internet
  Access Agent (live web search/fetch via the `web_access` tool), the
  Ancestry Helper agent (for the ancestry_tree app), and the Git Deployer
  Agent (assess/clone/install/run repos via the `git_deployer` tool —
  owner/token-gated, see below).
- `models/` — model profiles, one `<name>.json` per profile. Empty for now.
  Local voice models (ZipVoice clone, Maya1 expressive design) are
  downloaded/cached at runtime by the server, not committed here.
- `tools/` — custom Python tools: `<name>.py` defines `run(**kwargs)` and
  `<name>.json` holds its description + parameters. They are re-read on
  every call, so new and edited tools are live immediately. Note there are
  two voice-profile tools: `voice_profile` (used by the Voice Profile
  Agent) and `voice_profile_manager` (used by the Voice Recorder and
  Text-to-Speech Agents) — both read/write `data/voice_profiles.json`.
  `git_deployer.py` clones/runs repositories under `apps/<name>/` and
  refuses every action unless an owner token is configured (below).
- `apps/` — one folder per app: `main.py` = server on `$PORT`, or
  `index.html` = static page. `media_studio`, `voice_studio`,
  `ancestry_tree` and `git_deployer` are static, each with its script
  **inline** in `index.html` (no external script files), so they run in the
  sealed Apps viewer frame. The Apps viewer runs an app's stored front-end
  live in the browser; a server app's Python backend is not live in the
  browser — it runs under uvicorn on its port when run locally. Folder
  apps with files but no app record auto-register under their exact name.
- `data/` — everything else: `media_agents_registry.json` (the media
  agents/tools registry), `voice_profiles.json` (clone-semantics voice
  profiles, below), `internet_access_agent.md`, `sample_family.json`
  (sample family for ancestry_tree), per-app data folders (below), and
  `git_deployer/` (deployment registry + token-gate notes).

Files created at runtime (uploads, generated images/videos/audio, the
`.logs/` folder, cloned apps, model caches) are not committed.

## Per-app data (`data/<app>/app-data.json`)

`ancestry_tree`, `media_studio` and `voice_studio` autosave their state to
`data/<app>/app-data.json`, readable/editable in Files and loaded back on
the next run (saved toast + last-saved line in each app):

- `data/ancestry_tree/app-data.json` — the family tree (`people` map,
  side filter, view). The app is interactive: drag-pan, Ctrl+wheel/+/- zoom,
  Fit tree, click a card to edit, Esc closes the editor, sidebar folds in a
  narrow pane, photos downscaled so they save. Credential-like keys are
  never written.
- `data/media_studio/app-data.json` — form state + request history.
  Generate does **not** generate in the app: it opens Chat → Image/Video
  with prompt/style/size prefilled for review, and Chat's generator makes
  the media. Video options are Veo-aligned (4/6/8s, 16:9 or 9:16,
  720p/1080p/4K).
- `data/voice_studio/app-data.json` — voice profile metadata + form state.
  Record (mic permitting) or import an audio file
  (mp3/wav/m4a/ogg/webm/flac/aac, ≤6 MB); Speak with a clone profile hands
  off to Chat → Audio so synthesis clones the exact sample.

App-data protocol (all three apps, inline): save via parent
`postMessage {type:'agentbench:app-data:save', app, path, data}` plus
`PUT /api/apps/<app>/app-data {app, path, data}`; load via
`postMessage {type:'agentbench:app-data:load', app, path}` (parent replies
`{type:'agentbench:app-data', app, data}`) plus `GET /api/apps/<app>/app-data`.
localStorage is only an offline fallback. Chat handoffs use
`postMessage {type:'agentbench:open-chat', mode:'image'|'video'|'audio', prompt, style, size, ...}`.

## Voice profiles clone the original sample

A profile with a sample has `voice_id: "clone"` and `clone: true` — it
speaks by cloning its exact original sample (ZipVoice, word-for-word),
never through a preset/default voice, and Maya1 expressive voice *design*
(from a description, in Chat → Audio) never replaces a profile.
Descriptive seed profiles have `voice_id: null` until a sample is recorded
or imported. Profiles live in Files → Audio's pinned Voice Profile folder
and appear in every voice dropdown (Chat Audio Speak with, Video Character
voice, Story, profile-sheet mapping, clone source, clip refinement).

`data/voice_profiles.json` carries Hoang's **Dudu - male** profile metadata
(id `vp-1797383367310-zd0zor`, 3.413s WAV sample). The sample binary itself
cannot travel in the UTF-8-only snapshot: it is inventoried in
`data/preview_export.json` (`binary_artifacts_not_pushed`,
`voice-profiles/vp-1797383367310-zd0zor.wav`) and must be re-imported
(10–30s clones closest) to restore synthesis. No secret is stored.

## Owner / token gate (Web IDE, Import, git_deployer, app backends)

Anything that runs code — the Web IDE terminal, Apps Import, starting
server-app backends (including streamed-GUI bridges with input injection
and audio/mic relay), and the git_deployer clone/run routing — is
**owner/token-gated and disabled by default** in the repo app, which has no
platform owner gate of its own:

- The operator sets `AGENTBENCH_OWNER_TOKEN` (or
  `AGENTBENCH_WEB_IDE_TOKEN`) in the server environment; unset = those
  endpoints/tools refuse. The token is never committed, stored in the
  workspace, typed into chat, or passed to child app processes.
- Without this gate a reachable deployment would be a remote-code-execution
  endpoint. See `data/git_deployer/README.md`.

## Preview export (eleventh batch, 2026-12-14; twelfth batch in progress)

`data/preview_export.json` is the full metadata export from the hosted
Agent Bench preview: chat sessions/messages, chat/media project folders
(Race to Mars), agents, tools, apps, approvals, voice profiles, workspace
file inventory with timestamps, and a binary-artifact inventory. Binary
media blobs (preview frames, actual videos, the Race to Mars movie, last
frame, chat uploads, voice-profile samples) cannot travel in the
UTF-8-only GitHub snapshot push, so their files are not in this commit;
their names/specs/session links are preserved in the export.

Live-loadable when this directory is mounted as `/app/workspace`:
`data/chat_sessions.json`, `data/chat_project_folders.json`,
`data/media_project_folders.json`, and `data/movies.json` (movie spec with
per-clip start times; its binary file is inventoried, not included).
