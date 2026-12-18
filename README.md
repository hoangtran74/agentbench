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
folder locally. LLM/video/TTS keys come from environment variables only
(`GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`); never commit keys.

## Owner token gate (required for code-running features)

The hosted preview gates code-running features to the owner. This repo app
has no equivalent built-in account, so those features are **disabled unless
`AGENTBENCH_OWNER_TOKEN` is set**, and then require that token:

```bash
AGENTBENCH_OWNER_TOKEN='choose-a-long-random-token' python3 agent_web.py
```

Enter the same token in the UI when prompted; the browser sends it as the
`X-AgentBench-Owner-Token` header (kept in sessionStorage only). Gated:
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
