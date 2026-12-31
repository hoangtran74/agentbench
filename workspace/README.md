# Agent Bench workspace

This directory is mounted into the app as `/app/workspace`
(see `docker-compose.yml`: `./workspace:/app/workspace`).

- `apps/<project>/` — one project folder per application, owning its
  `manifest.json`, agent(s), `tools/`, `data/`, `models/` and app entry
  (`main.py` = server on `$PORT`, or `index.html` = static page):
  - `apps/_core/` — core Chat/Director agents (`agents/<id>.json`:
    General, Analyst, Reporter, Coder, Director, Internet), shared
    `tools/web_access.*`, shared model profiles (`models/`), Director
    runs (`data/director-runs/`). Hidden from Apps; not runnable.
  - `apps/git_deployer/` — Git Deployer agent (`agent.json`) +
    `tools/git_deployer.*` (clones/runs repos, owner/token-gated) +
    static app page + `data/` (deployments/jobs/guide) + `models/`.
  - `apps/ancestry_tree/` — Family Ancestry Helper (`agent.json`) +
    static app + `data/app-data.json` (the tree) + `tools/` + `models/`.
  - `apps/media_studio/` + `apps/voice_studio/` — Media Studio
    fallback pages (inline scripts, sealed viewer frame), app-data in
    each `data/`; ZipVoice/Maya1 caches in `media_studio/models/`,
    runner scripts in `media_studio/tools/`.
  - `apps/Mark-LVIII/`, `apps/youtube_ai_console/` — standalone and
    encapsulated (own agents/tools/config/data inside the folder).
  Folder apps with files but no app record auto-register under their
  exact name (`_core` excluded).
- `data/` — shared data only: chat/media sessions, generated
  images/videos/audio, `voice_profiles.json`, character sheets,
  uploads, notes, `preview_export.json`.
- Legacy `agents/`, `tools/`, `models/`, `packages/`, `data/<app>/` —
  read-only fallbacks shadowed by the project folders above (kept
  because the snapshot push route cannot delete files; a legacy file
  edited after the move wins until the next save, per-app data is
  adopted copy-if-newer, nothing is deleted).

Files created at runtime (uploads, generated images/videos/audio, the
`.logs/` folder, cloned apps, model caches) are not committed.

## Per-app data (`apps/<app>/data/app-data.json`)

`ancestry_tree`, `media_studio` and `voice_studio` autosave their state to
`apps/<app>/data/app-data.json`, readable/editable in Files and loaded back on
the next run (saved toast + last-saved line in each app):

- `apps/ancestry_tree/data/app-data.json` — the family tree (`people` map,
  side filter, view). The app is interactive: drag-pan, Ctrl+wheel/+/- zoom,
  Fit tree, click a card to edit, Esc closes the editor, sidebar folds in a
  narrow pane, photos downscaled so they save. Credential-like keys are
  never written.
- `apps/media_studio/data/app-data.json` — form state + request history.
  Generate does **not** generate in the app: it opens Chat → Image/Video
  with prompt/style/size prefilled for review, and Chat's generator makes
  the media. Video options are Veo-aligned (4/6/8s, 16:9 or 9:16,
  720p/1080p/4K).
- `apps/voice_studio/data/app-data.json` — voice profile metadata + form state.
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
