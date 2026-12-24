# YouTube AI Control Console

Streamlit console: RSS headline -> Gemini/Claude script -> edge-tts voiceover
-> moviepy Short -> review queue -> YouTube OAuth upload.

## Files

| File | Purpose |
|---|---|
| `app.py` | The Streamlit console (3 tabs) |
| `main.py` | Launcher (`python main.py`, Streamlit on `$PORT`, default 8000) |
| `requirements.txt` | Python dependencies (installed into the app environment on Run) |
| `config.json` | Saved settings (provider, API keys, channel, schedule). Seeded with empty keys — fill in Tab 1, or edit directly. Never commit real keys. |
| `queue.json` | Review/approval queue (`[]` when empty) |
| `runs.json` | Generation run history (`[]` when empty) |
| `drafts/` | Generated/imported draft videos |
| `bg.jpg` | Background image for Shorts (placeholder generated if missing; replace with your own 1080x1920 image) |
| `run.ps1` | Windows launcher (creates `.venv`, installs requirements, runs) |
| `.venv/` | Local Python environment — created by `run.ps1` locally; in Agent Bench the app environment is managed for you, so no `.venv` folder is needed here |
| `client_secrets.json` | **Your** Google OAuth client secrets — see below |
| `token.json` | **Your** saved YouTube OAuth token — created after first sign-in |

## client_secrets.json / token.json (placeholders)

The console renders and works for drafting **without** these files. They are
only needed to connect/upload to YouTube. Agent Bench seeds empty
placeholders so the folder layout matches a local checkout; replace them
with your real files (copy them into this folder) — never commit the real
values to git.

1. Google Cloud Console -> APIs & Services -> enable **YouTube Data API v3**.
2. Credentials -> Create OAuth client ID -> **Desktop app** -> download JSON.
3. Save it here as `client_secrets.json` (replacing the placeholder).
4. Tab 2 -> **Connect / Verify YouTube OAuth** -> sign in choosing your
   channel. This writes the real `token.json` (replacing the placeholder).

## Run

- Agent Bench: Apps -> `youtube_ai_console` -> Run/View.
- Locally: `python main.py` (or `.\run.ps1` on Windows), then open
  http://localhost:8000
