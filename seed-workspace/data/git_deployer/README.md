# Git Deployer Agent — guide

Clone a git repository and run/deploy its app locally or in Docker, across
Python, Node/React, PowerShell, Go, Rust, PHP, .NET and Java.

## Quick start
1. Chat tab → select **Git Deployer Agent**.
2. Say: `Check my environment, then clone https://github.com/user/repo and run it on port 8080`
   or `... and deploy it with Docker instead` / `... with docker compose`.
3. The agent checks runtimes, clones into `deployments/<name>`, inspects the
   framework, shows the install/run plan for confirmation, then reports the
   exact PID/container, URL (http://localhost:<port>) and log location.
4. Follow-ups: `show logs`, `pull latest and restart`, `stop it`, `list deployments`.

Or use Apps tab → **git_deployer** to build a ready-to-paste prompt.

## How detection works (git_deployer tool)
| Marker | Framework | Install | Run |
|---|---|---|---|
| manage.py / requirements.txt (django) | Django | venv + pip | manage.py runserver 0.0.0.0:PORT |
| requirements.txt (fastapi) | FastAPI | venv + pip | uvicorn main:app (or app:app) |
| requirements.txt / app.py / main.py | Flask/Python | venv + pip | python app.py/main.py (PORT env) |
| package.json (react/vite/next) | React/Node | npm/yarn/pnpm install | npm run dev/start (Vite/Next get host+port flags) |
| *.ps1 | PowerShell | — | pwsh -File script.ps1 (powershell fallback) |
| go.mod / Cargo.toml / composer.json / *.csproj / pom.xml | Go/Rust/PHP/.NET/Java | mod download / cargo fetch / composer / restore | go run . / cargo run / php -S / dotnet run / mvn spring-boot:run |
| Dockerfile | Docker | docker build | docker run -d -p HOST:EXPOSE |
| docker-compose.yml / compose.yaml | Compose | — | docker compose up -d --build |

Overrides: `script=` (main.py, app.ps1, server.js), `command=` (explicit
install/run command), `port=`, `container_port=`, `env={...}`, `branch=`,
`force=true` (restart / replace container).

## Tool actions
check_env · clone · pull · inspect · install · run · stop · logs · list/status ·
docker_build · docker_run · docker_compose_up · docker_compose_down · docker_logs · docker_ps

State (PID, port, container, log path) is kept in `deployments/.registry.json`;
app output goes to `deployments/<name>.log`.

## Requirements & troubleshooting
- git always; node/npm for JS apps; pwsh (or Windows PowerShell) for .ps1;
  Docker Desktop/Engine **running** for Docker modes — `check_env` reports this.
- App exits immediately: check `logs` — usually install was skipped, a `.env`
  is missing (copy `.env.example` and fill values), or the entry point differs
  (pass `script=`). Monorepos: point `path=` at the subfolder app.
- Port in use: pick another `port=` or `stop` the old deployment first.
- Container name/port clash: retry `docker_run` with `force=true`.

## Safety
Running a repo executes its code locally. Only deploy trusted repos, confirm
the plan before first install/run, keep secrets in `.env` (never in prompts),
and prefer Docker mode for untrusted code.
