# Agent Bench workspace

This directory is mounted into the app as `/app/workspace`
(see `docker-compose.yml`: `./workspace:/app/workspace`).

- `agents/` — sub-agent definitions, one `<id>.json` per agent. The four
  built-in agents (General Assistant, File Analyst, News Reporter, Python
  Developer) plus Text-to-Speech and Voice Profile are seeded by
  `agent_web.py` if their files are missing; the files here add the
  Text-to-Image, Text-to-Video and Voice Recorder agents, plus the
  Internet Access Agent (live web search/fetch via the `web_access` tool)
  and the Ancestry Helper agent (for the ancestry_tree app).
- `models/` — model profiles, one `<name>.json` per profile. Empty for now.
- `tools/` — custom Python tools: `<name>.py` defines `run(**kwargs)` and
  `<name>.json` holds its description + parameters. They are re-read on
  every call, so new and edited tools are live immediately. Note there are
  two voice-profile tools: `voice_profile` (used by the Voice Profile
  Agent) and `voice_profile_manager` (used by the Voice Recorder and
  Text-to-Speech Agents) — both read/write `data/voice_profiles.json`.
- `apps/` — one folder per app: `main.py` = server on `$PORT`, or
  `index.html` = static page. `media_studio`, `voice_studio` and
  `ancestry_tree` are static. The Apps viewer runs an app's stored
  front-end live in the browser; a server app's Python backend is not
  live in the browser — it runs under uvicorn on its port when run locally.
- `data/` — everything else: `media_agents_registry.json` (the media
  agents/tools registry) and `voice_profiles.json` (seeded example voice
  profiles — descriptive profiles with no recordings; real recordings land
  under `data/audio/voice-profiles/` when a user records one).
  `data/internet_access_agent.md` documents the Internet Access Agent and
  `data/sample_family.json` is the sample family for ancestry_tree.

Files created at runtime (uploads, generated images/videos/audio, the
`.logs/` folder) are not committed.

## Preview export (eleventh batch, 2026-12-14)

`data/preview_export.json` is the full metadata export from the hosted
Agent Bench preview: 5 chat sessions, 23 chat messages, chat/media project
folders (Race to Mars), agents, tools, apps, approvals, voice profiles
(none recorded), workspace file inventory with timestamps, and a
`binary_artifacts_not_in_snapshot` inventory. Binary media blobs (preview
frames, actual videos, the Race to Mars movie, last frame, chat uploads)
cannot travel in the UTF-8-only GitHub snapshot push, so their files are
not in this commit; their names/specs/session links are preserved in the
export. The `jarvis` app exists in the preview as metadata only (server,
port 8100) with no stored files, so there is no `apps/jarvis/` here.
Workspace text files are synced byte-identical from the preview except
`tools/voice_profile.py` / `tools/voice_profile_manager.py`, which keep
the repo `WORKSPACE_DIR` fix.

Live-loadable when this directory is mounted as `/app/workspace`:
`data/chat_sessions.json`, `data/chat_project_folders.json`,
`data/media_project_folders.json`, and `data/movies.json` (movie spec with
per-clip start times; its binary file is inventoried, not included).
