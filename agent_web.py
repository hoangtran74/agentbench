import os
import sys

# --- Import-path hygiene (must run before any third-party import) -------
# The workspace holds user files/apps, NOT importable app code. If it is
# on sys.path (old docker-compose set PYTHONPATH=/app:/app/workspace),
# Python lists that directory while resolving every import; a stale or
# unreadable bind mount then kills startup inside fastapi/pydantic with
# "OSError: [Errno 5] Input/output error: '/app/workspace'". Strip the
# workspace (and any unreadable path entry) before importing anything
# else. Only the app code directory belongs on sys.path (added below).
def _derive_dir(env_name, *parts):
    """Dir path for THIS build environment: env override wins, else
    derived from this file's directory (Docker /app, repo checkout, or
    preview build dir) -- never a hardcoded preview/host path."""
    override = (os.environ.get(env_name) or "").strip()
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), *parts)

def _sanitize_sys_path():
    ws = os.path.realpath(_derive_dir("AGENTBENCH_WORKSPACE", "workspace"))
    kept = []
    for entry in sys.path:
        if entry:
            try:
                real = os.path.realpath(entry)
            except OSError:
                continue
            if real == ws or real.startswith(ws + os.sep):
                continue  # workspace is data, never an import directory
            # Drop entries Python cannot list: import machinery would
            # raise OSError scanning them mid-import (stale bind mount).
            if os.path.isdir(entry):
                try:
                    os.listdir(entry)
                except OSError:
                    continue
        kept.append(entry)
    sys.path[:] = kept
_sanitize_sys_path()

import re
import html
import json
import glob
import time
import uuid
import shlex
import shutil
import atexit
import base64
import socket
import threading
import concurrent.futures
import subprocess
import httpx
import xml.etree.ElementTree as ET
from datetime import datetime
from fastapi import FastAPI, UploadFile, File, Form
from fastapi.responses import FileResponse, StreamingResponse, RedirectResponse, JSONResponse
from pydantic import BaseModel
from google import genai
from google.genai import types
from openai import OpenAI
import anthropic
from ddgs import DDGS
import uvicorn

# Local modules (twelfth_backend, twelfth_voice_story, thirteenth_video)
# live beside this file. Put that directory on sys.path explicitly so
# registration works regardless of the current working directory
# (repo root, Docker WORKDIR, or an IDE launching from elsewhere).
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

app = FastAPI()

# Plain, logged validation errors: a bare 422 in the browser console with
# no endpoint/field is undebuggable ("lots of 422" while running an app).
from fastapi.exceptions import RequestValidationError as _ReqValErr
from fastapi import Request as _ValRequest
from fastapi.responses import JSONResponse as _ValJSONResponse

@app.exception_handler(_ReqValErr)
async def _validation_error_handler(request: _ValRequest, exc: _ReqValErr):
    fields = []
    for e in exc.errors():
        loc = ".".join(str(x) for x in e.get("loc", []) if x != "body")
        fields.append(f"{loc or 'body'}: {e.get('msg', 'invalid')}")
    detail = "; ".join(fields) or "invalid request"
    message = (f"422 {request.method} {request.url.path} — {detail}. "
               "The UI sent a field the server does not accept; "
               "this is logged in Console with the endpoint and field.")
    try:
        log_console("API", message)
    except Exception:
        pass
    print("[agentbench] " + message, flush=True)
    return _ValJSONResponse(status_code=422, content={
        "error": message, "detail": exc.errors(),
        "endpoint": request.url.path, "fields": fields})

# --- Owner token gate (twelfth batch, Hoang decision B) ---------------------
# Code-running / workspace-writing features are DISABLED unless
# AGENTBENCH_OWNER_TOKEN is set, and then require that token
# (X-AgentBench-Owner-Token header or Authorization: Bearer <token>).
import hmac as _hmac
from fastapi import Request as _Request
from fastapi.responses import JSONResponse as _JSONResponse

def _owner_token_value() -> str:
    """Owner token from env, read per-request; trim whitespace/CRLF/BOM
    and one pair of surrounding quotes .env files often carry."""
    value = (os.environ.get("AGENTBENCH_OWNER_TOKEN") or "").strip().strip("\ufeff").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("\"", "'"):
        value = value[1:-1].strip()
    return value

OWNER_TOKEN = _owner_token_value()  # startup snapshot only
_OWNER_GATED_PREFIXES = (
    "/api/ide", "/api/apps/import", "/api/git-deployer", "/api/terminal",
    "/api/provision", "/api/app-data", "/api/director/loop", "/api/director/chat",
)
_OWNER_GATED_EXACT = {
    "/api/files/save", "/api/files/rename", "/api/files/move",
    "/api/files/delete", "/api/files/folders", "/api/upload",
    "/api/agents", "/api/console/clear", "/api/videos/convert-portrait", "/api/videos/import",
    "/api/youtube/upload", "/api/youtube/convert",
    "/api/youtube/auth/start",
    "/api/youtube/auth/complete", "/api/youtube/auth-status",
    "/api/youtube/client-secrets",
}

def owner_token_ok(request) -> bool:
    expected = _owner_token_value()
    if not expected:
        return False
    supplied = (request.headers.get("x-agentbench-owner-token", "") or "").strip()
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        supplied = auth[7:].strip()
    if not supplied:
        # HttpOnly cookie set by a verified owner call; iframe app pages
        # cannot send the header, so their relay fetch/form posts use it.
        supplied = (request.cookies.get("agentbench_owner", "") or "").strip()
    return bool(supplied) and _hmac.compare_digest(supplied, expected)

def owner_gate_response():
    if not _owner_token_value():
        return _JSONResponse(status_code=403, content={
            "error": "Owner features are disabled: set AGENTBENCH_OWNER_TOKEN in the server environment to enable code-running/workspace-writing features, then enter that token in the UI.",
            "owner_gate": "disabled"})
    return _JSONResponse(status_code=403, content={
        "error": "Owner token rejected: the token entered in the UI does not match AGENTBENCH_OWNER_TOKEN in the server .env exactly. Check extra spaces/quotes, recreate the container after editing .env (docker compose up --force-recreate), then enter the same token once via the Owner button.",
        "owner_gate": "token_required"})

@app.middleware("http")
async def _owner_gate_middleware(request: _Request, call_next):
    path = request.url.path
    gated = path.startswith(_OWNER_GATED_PREFIXES) or \
        path == "/api/youtube/auth-status"
    # Engine settings: applying an API key must work on a local first run
    # (no owner token configured yet), but once AGENTBENCH_OWNER_TOKEN is
    # set, changing provider/base-url/key requires that token. Previously
    # POST /api/engine was unconditionally gated while the UI sent no token
    # and ignored the 403, so Apply silently did nothing.
    if path in ("/api/engine", "/api/engine/models", "/api/engine/credit", "/api/engine/failover") and request.method == "POST":
        gated = bool(_owner_token_value())
    elif not gated and request.method in ("POST", "PUT", "DELETE", "PATCH"):
        if path.startswith("/api/prompt-templates"):
            gated = True  # template create/update/delete/select writes workspace
        elif path in _OWNER_GATED_EXACT:
            gated = True
        elif path.startswith("/api/apps/") and any(x in path for x in ("/run", "/stop", "/backend", "/gui", "/audio", "/mic", "/pairing", "/rename")):
            gated = True
        elif path.startswith("/api/director/approvals/"):
            gated = True
        elif path.startswith("/api/agents/") and path.endswith("/avatar"):
            gated = True  # avatar change writes agents/<id>.json
        elif path.startswith("/api/files/") and request.method == "DELETE":
            gated = True
    if gated and not owner_token_ok(request):
        return owner_gate_response()
    return await call_next(request)

@app.get("/api/owner-gate")
def api_owner_gate(request: _Request):
    ok = owner_token_ok(request)
    resp = _JSONResponse({
        "enabled": bool(_owner_token_value()), "authenticated": ok,
        "env_var": "AGENTBENCH_OWNER_TOKEN",
        "note": "Code-running features are disabled unless AGENTBENCH_OWNER_TOKEN is set; then the UI must send it as X-AgentBench-Owner-Token."})
    if ok:
        resp.set_cookie("agentbench_owner", _owner_token_value(),
                        httponly=True, samesite="lax", path="/api/")
    return resp

# ---------------------------------------------------------------------------
# WORKSPACE LAYOUT
# ---------------------------------------------------------------------------
WORKSPACE_DIR = _derive_dir("AGENTBENCH_WORKSPACE", "workspace")

CATEGORIES = {
    "apps":   "Project folders. One folder per project: apps/<project>/ holds its manifest.json, agent(s), tools/, data/, models/ and app entry (main.py = server on $PORT, or index.html = static page). Core Chat/Director agents, shared tools and model profiles live in apps/_core/ (hidden from Apps).",
    "data":   "Shared data only: chat/media sessions, generated images/videos/audio, voice profiles, uploads, notes. Per-app data lives in apps/<project>/data/.",
}
_WORKSPACE_SEED_NOTICE = ""

def _check_workspace_root():
    """One workspace root only: /app/workspace in Docker.

    Tracked workspace/ in the repo is bind-mounted to /app/workspace
    by compose (and copied there in the image for plain docker run).
    There is no seed/cache workspace path. If that root is effectively
    empty, say so plainly with the recovery -- never silently show an
    empty Files section. Existing files are never overwritten/deleted.
    """
    global _WORKSPACE_SEED_NOTICE
    try:
        def _category_has_files(cat):
            base = os.path.join(WORKSPACE_DIR, cat)
            if not os.path.isdir(base):
                return False
            for root, dirs, names in os.walk(base):
                dirs[:] = [d for d in dirs if d not in
                           (".logs", ".twelfth", "__pycache__", ".venv")]
                if any(n not in (".gitkeep", ".write-probe") for n in names):
                    return True
            return False
        if not any(_category_has_files(c)
                   for c in ("apps", "data")):
            _WORKSPACE_SEED_NOTICE = (
                f"WARNING: workspace root {WORKSPACE_DIR} is effectively "
                "empty. In Docker that root is host ./workspace "
                "bind-mounted to /app/workspace; run compose from the "
                "repo root whose ./workspace holds your files, or "
                "restore the tracked tree with 'git restore -- "
                "workspace', then 'docker compose up --build "
                "--force-recreate'. Do NOT run 'docker compose down -v'.")
            print("[agentbench] " + _WORKSPACE_SEED_NOTICE, flush=True)
        else:
            print(f"[agentbench] workspace root: {WORKSPACE_DIR}",
                  flush=True)
    except OSError as exc:
        print(f"[agentbench] workspace root check skipped: {exc}",
              flush=True)

def _ensure_workspace():
    """Create workspace category dirs, or fail plainly (no traceback).

    An unreadable workspace almost always means the Docker bind mount
    (./workspace -> /app/workspace) is stale or not writable by the
    container user. Name the fix instead of dying in a stack trace.
    """
    try:
        for _c in CATEGORIES:
            os.makedirs(os.path.join(WORKSPACE_DIR, _c), exist_ok=True)
        # Same structure as preview: per-app data folders + media dirs.
        for _sub in (".logs", "data/images", "data/videos",
                     "data/audio",
                     # Project folders (Hoang, 2026-12-30): each project
                     # owns its agent/tools/data/models under apps/.
                     "apps/_core/agents", "apps/_core/tools",
                     "apps/_core/models", "apps/_core/data",
                     "apps/git_deployer/tools", "apps/git_deployer/data",
                     "apps/git_deployer/models",
                     "apps/ancestry_tree/tools", "apps/ancestry_tree/data",
                     "apps/ancestry_tree/models",
                     "apps/media_studio/tools", "apps/media_studio/data",
                     "apps/media_studio/models",
                     "apps/voice_studio/tools", "apps/voice_studio/data",
                     "apps/voice_studio/models"):
            os.makedirs(os.path.join(WORKSPACE_DIR, _sub), exist_ok=True)
        # Probe writability: makedirs(exist_ok) succeeds on a read-only
        # existing tree, which would fail later, less clearly.
        probe = os.path.join(WORKSPACE_DIR, ".logs", ".write-probe")
        with open(probe, "w") as fh:
            fh.write("ok")
        os.unlink(probe)
    except OSError as exc:
        print(
            "\nERROR: Agent Bench cannot read/write its workspace:\n"
            f"  {WORKSPACE_DIR}  ({exc})\n\n"
            "This is usually a stale Docker bind mount or ownership problem,\n"
            "not an app bug. To recover without deleting your files:\n"
            "  1. Make sure the host ./workspace folder exists beside\n"
            "     docker-compose.yml and is readable/writable.\n"
            "  2. Recreate the container (keeps workspace + config volume):\n"
            "       docker compose down\n"
            "       docker compose up --build\n"
            "  3. On Docker Desktop, if it persists, restart Docker Desktop\n"
            "     (stale file-sharing mount), then repeat step 2.\n"
            "  4. Linux ownership: sudo chown -R 10001:10001 ./workspace\n"
            "Do NOT run 'docker compose down -v' unless you intend to delete\n"
            "the Engine config volume (saved API keys).\n",
            file=sys.stderr,
        )
        raise SystemExit(1)
_check_workspace_root()
_ensure_workspace()


def _workspace_file_count(cap=2001):
    """Bounded count: stop past `cap` (returns cap+... as 2001).

    A workspace with app venvs/node_modules holds 30k+ files; walking
    all of it on startup and on every /api/files call over a bind
    mount stalls for minutes. Callers only need empty vs populated
    plus a one-glance size, so prune heavy dirs and cap the walk.
    """
    count = 0
    try:
        for root, dirs, names in os.walk(WORKSPACE_DIR):
            dirs[:] = [d for d in dirs
                       if d not in (".logs", ".twelfth", "__pycache__",
                                    ".venv", "node_modules", ".git")]
            count += len([n for n in names if n != ".gitkeep"])
            if count >= cap:
                return cap
    except OSError:
        pass
    return count


def _log_workspace_startup():
    """Always log workspace path + file count at startup.

    `docker compose up --build --force-recreate` preserves both the
    ./workspace bind mount and the agentbench-config volume, so an
    empty workspace after recreate almost always means compose was
    run from a different directory/project (a different ./workspace
    got mounted), not that recreate deleted files. Naming the exact
    path/count in the log makes that checkable in one glance.
    """
    global _WORKSPACE_SEED_NOTICE
    count = _workspace_file_count()
    capped = "+" if count > 2000 else ""
    line = (f"Workspace: {WORKSPACE_DIR} ({min(count, 2000)}{capped} file(s); "
            "host bind mount ./workspace beside docker-compose.yml)")
    print("[agentbench] " + line, flush=True)
    if count == 0:
        line += (" -- EMPTY. Force-recreate preserves the bind mount "
                 "and config volume, so check for a wrong directory/"
                 "compose project: on the host run `pwd`, "
                 "`ls ./workspace`, and `docker compose config` "
                 "(volumes) from the repo root that holds your files, "
                 "then `docker compose up --build --force-recreate`. "
                 "Never `docker compose down -v`.")
        print("[agentbench] WARNING: " + line, flush=True)
    _WORKSPACE_SEED_NOTICE = (line + (" " + _WORKSPACE_SEED_NOTICE
                                     if _WORKSPACE_SEED_NOTICE else ""))
    return count

_WORKSPACE_FILE_COUNT = _log_workspace_startup()


AGENTS_DIR = os.path.join(WORKSPACE_DIR, "agents")
MODELS_DIR = os.path.join(WORKSPACE_DIR, "models")
TOOLS_DIR = os.path.join(WORKSPACE_DIR, "tools")
APPS_DIR = os.path.join(WORKSPACE_DIR, "apps")
PACKAGES_DIR = os.path.join(WORKSPACE_DIR, "packages")
LOG_DIR = os.path.join(WORKSPACE_DIR, ".logs")

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
# Engine provider slots (5). Hoang 2026-12-30 first removed engines
# with no free tier, then asked to bring Anthropic Claude back as the
# one paid exception. Kept: Google GenAI (free tier selected models),
# Anthropic Claude (paid/prepaid, no free tier -- labelled as such),
# OpenRouter (free models), Ollama (local, free) and Custom (can point
# at a free/local OpenAI-compatible endpoint; pricing endpoint-dependent).
# Still removed: OpenAI, DeepSeek, Mistral AI, Groq, Azure OpenAI,
# Together AI, xAI (Grok) and LM Studio. Saved configs / env / model
# profiles naming a removed provider load safely with a Console note
# and a fallback (see REMOVED_ENGINE_PROVIDERS), saved keys dropped on
# next Engine save. GenAI/Claude use native SDKs; OpenRouter/Custom/
# Ollama route through the OpenAI-compatible client. Azure *Speech*
# country voices are speech-only .env, not an Engine provider.
PROVIDER_SLOTS = {
    "genai":      {"label": "Google GenAI (Gemini)", "kind": "genai",
                   "env_key": "GEMINI_API_KEY", "env_url": "GEMINI_BASE_URL",
                   "default_url": "https://generativelanguage.googleapis.com",
                   "default_model": "gemini-3.5-flash-lite", "key_required": True},
    "claude":     {"label": "Anthropic Claude", "kind": "claude",
                   "env_key": "ANTHROPIC_API_KEY", "env_url": "ANTHROPIC_BASE_URL",
                   "default_url": "https://api.anthropic.com",
                   "default_model": "claude-sonnet-5-6", "key_required": True},
    "openrouter": {"label": "OpenRouter", "kind": "openai_compat",
                   "env_key": "OPENROUTER_API_KEY", "env_url": "OPENROUTER_BASE_URL",
                   "default_url": "https://openrouter.ai/api/v1",
                   "default_model": "openrouter/free", "key_required": True},
    "ollama":     {"label": "Ollama (Local)", "kind": "ollama",
                   "env_key": "", "env_url": "OLLAMA_BASE_URL",
                   "default_url": "http://host.docker.internal:11434",
                   "default_model": "qwen3.5:4b", "key_required": False},
    "custom":     {"label": "Custom (OpenAI-compatible)", "kind": "openai_compat",
                   "env_key": "CUSTOM_AI_API_KEY", "env_url": "CUSTOM_AI_BASE_URL",
                   "default_url": "",
                   "default_model": "", "key_required": False},
}

# Preset model-selection dropdown list per slot, shown immediately in
# Engine (no key / no fetch needed) so the dropdown is never empty;
# the current/saved model is added when it is not a preset, and
# "↻ Models" merges the provider's live list in (live list wins on
# availability -- presets are starting points, and for Ollama the
# model must be pulled first). Custom has no presets: its models are
# whatever the user's endpoint serves.
# Checked against vendor/internet sources 2026-12-30: Gemini 2.5 Flash/Pro
# deprecated 2026-12-01 (routed to 3.5 Flash-Lite / 3.8 Flash), 2.0 family
# gone, Veo preview endpoints shut down 2026-10-22 (replacement Omni 1.2),
# 2.5 TTS preview shut down 2026-12-18, 2.5 Flash Image shuts down
# 2027-03-15. OpenRouter's :free list turns over often -- presets below
# were listed 2026-12-30 and the live fetch is the source of truth.
MODEL_PRESETS = {
    "genai": ["gemini-3.5-flash-lite", "gemini-3.8-flash",
              "gemini-3.6-flash", "gemini-3.1-flash-lite",
              "gemini-4-hydrogen", "gemini-helium"],
    "claude": ["claude-sonnet-5-6", "claude-opus-5-6",
               "claude-haiku-5-5", "claude-fable-5-2",
               "claude-sonnet-5-5", "claude-opus-5-5"],
    "openrouter": ["openrouter/free", "z-ai/glm-5.3:free",
                   "nvidia/nemotron-3.5-super-vl:free",
                   "nvidia/nemotron-3-ultra-550b-a55b:free",
                   "google/gemma-4-31b-it:free",
                   "google/gemma-4-26b-a4b-it:free",
                   "prime-intellect/intellect-4:free"],
    "ollama": ["qwen3.5:4b", "gemma4:e4b", "qwen3.5:9b",
               "gemma4:12b", "gpt-oss:20b"],
    "custom": [],
}

# Removed deprecated model id -> current replacement (vendor-checked
# 2026-12-30). Deprecated ids are never offered in presets, dropdowns
# or live model lists; this map exists only so a saved/env/profile
# selection naming one is migrated with a Console note instead of
# silently calling a routed/shut-down model.
DEPRECATED_MODEL_REPLACEMENTS = {
    "gemini-2.5-flash": "gemini-3.5-flash-lite",
    "gemini-2.5-pro": "gemini-3.8-flash",
    "gemini-2.0-flash": "gemini-3.5-flash-lite",
    "gemini-2.0-flash-lite": "gemini-3.5-flash-lite",
    "gemini-2.5-flash-image": "gemini-3.1-flash-lite-image",
    "gemini-2.5-flash-preview-tts": "gemini-3.8-flash-lite-tts",
    "gemini-2.5-pro-preview-tts": "gemini-3.8-flash-tts",
    "veo-3.1-generate-preview": "gemini-omni-1.2-flash",
    "veo-3.1-lite-generate-preview": "gemini-omni-1.2-flash",
    "veo-3.0-generate-preview": "gemini-omni-1.2-flash",
    "gemini-omni-1.1-flash": "gemini-omni-1.2-flash",
    "gemini-omni-flash-preview": "gemini-omni-1.2-flash",
    "claude-opus-4-5": "claude-opus-5-6",
    "claude-sonnet-4-5": "claude-sonnet-5-6",
    "claude-3-opus": "claude-opus-5-6",
    "claude-3-sonnet": "claude-sonnet-5-6",
    "claude-3-haiku": "claude-haiku-5-5",
}


def deprecated_model_replacement(provider, model):
    """Current replacement for a removed deprecated model, else "".

    Covers the exact vendor-checked ids above plus their shut-down
    families (Gemini 1.x/2.x and Veo preview ids, with or without a
    vendor prefix such as ``google/`` or a ``:free`` suffix), so a
    live provider list cannot reintroduce a deprecated model into
    the dropdown. Ollama is exempt: a locally pulled model is the
    user's own install, not a vendor offering. OpenRouter ids map
    to its free router, since a bare Gemini id is not an OpenRouter
    model id.
    """
    prov = (provider or "").strip().lower()
    raw = (model or "").strip().lower()
    if not raw or prov == "ollama":
        return ""
    base = raw.rsplit("/", 1)[-1]
    if base.endswith(":free"):
        base = base[:-5]
    repl = DEPRECATED_MODEL_REPLACEMENTS.get(base, "")
    if not repl:
        if base.startswith("veo-"):
            repl = "gemini-omni-1.2-flash"
        elif base.startswith(("gemini-1.", "gemini-2.")):
            if "-image" in base:
                repl = "gemini-3.1-flash-lite-image"
            elif "tts" in base:
                repl = ("gemini-3.8-flash-tts" if "-pro" in base
                        else "gemini-3.8-flash-lite-tts")
            elif "-pro" in base:
                repl = "gemini-3.8-flash"
            else:
                repl = "gemini-3.5-flash-lite"
    if repl and prov == "openrouter":
        return "openrouter/free"
    return repl


def current_model(provider, model, fallback=""):
    """The model to actually use: deprecated ids are removed and
    replaced; anything else passes through unchanged."""
    m = (model or "").strip()
    return deprecated_model_replacement(provider, m) or m or fallback


def without_deprecated_models(provider, models):
    """(kept, removed_count) with deprecated ids filtered out."""
    kept, removed = [], 0
    for m in models or []:
        if deprecated_model_replacement(provider, m):
            removed += 1
        elif m and m not in kept:
            kept.append(m)
    return kept, removed


# Published paid prices (USD per 1M tokens in/out unless noted), vendor
# pages checked 2026-12-30; free-tier models cost $0 within quota.
MODEL_PRICE_NOTES = {
    "gemini-3.5-flash-lite": "Free tier; paid $0.30 in / $2.50 out per 1M tokens.",
    "gemini-3.8-flash": "Free tier; paid $0.75/$3.75 per 1M through 2026-12-31, then $1.50/$7.50 from 2027-01-01.",
    "gemini-3.6-flash": "Free tier; paid $0.75/$3.75 per 1M through 2026-12-31, then $1.50/$7.50 from 2027-01-01.",
    "gemini-3.1-flash-lite": "Free tier; paid $0.25/$1.50 per 1M (earliest shutdown 2027-05-07).",
    "gemini-4-hydrogen": "Free tier; paid $1.50/$7.50 per 1M.",
    "gemini-helium": "Free tier; paid $1.50/$7.50 per 1M (released 2026-12-18).",
    "gemini-3.1-flash-lite-image": "Paid only: about $0.0336 per 1K image ($30/1M image output tokens) + $0.25/1M input.",
    "gemini-3.1-flash-image": "Paid only: about $0.067 per 1K image.",
    "gemini-3.8-flash-lite-tts": "Free tier; paid $0.50 text in / $6 audio out per 1M through 2026-12-31, then $1/$12 (about $0.009/min, then $0.018/min).",
    "gemini-3.8-flash-tts": "Free tier; paid $0.50 text in / $9 audio out per 1M through 2026-12-31, then $1/$18 (about $0.0135/min, then $0.027/min).",
    "gemini-omni-1.2-flash": "Paid only, no free tier: about $0.023/s at 360p, $0.07/s at 720p, $0.104/s at 1080p, $0.209/s at 4K + $1.50/1M input tokens.",
    "claude-sonnet-5-6": "Paid only, no free tier: $2 in / $10 out per 1M tokens.",
    "claude-sonnet-5-5": "Paid only, no free tier: $2 in / $10 out per 1M tokens.",
    "claude-opus-5-6": "Paid only, no free tier: $4 in / $20 out per 1M tokens.",
    "claude-opus-5-5": "Paid only, no free tier: $4 in / $20 out per 1M tokens.",
    "claude-haiku-5-5": "Paid only, no free tier: $0.10/$0.50 per 1M for prompts up to 100K tokens, then $0.50/$2.50.",
    "claude-fable-5-2": "Paid only, no free tier: $8 in / $40 out per 1M tokens.",
}

# Detailed per-provider capability info, served to the Engine UI (expandable
# "Capability details" per slot) and mirrored in README's Engine table.
# One structured place so UI/README stay consistent. "used_in_agent_bench"
# is grounded in this codebase; "capabilities" separates what the provider
# generally offers from what is actually wired here. Context is a class,
# not a precise number: it varies by the model chosen in the slot.
# Common to every slot: Chat / Director / Story / prompt-refine text with
# streaming chat replies, image attachments sent as vision input, and
# tool/function calling attempted in the provider's format (native for
# GenAI, OpenAI-format for the rest) -- whether vision/tools work
# depends on the model in the slot. Failover: quota / rate-limit /
# temporarily-unavailable errors switch to the next configured slot
# (Console-only note, answering provider stays active); invalid-request/
# context errors never switch. Local
# slot (Ollama) joins failover only when named in the failover
# order or active, so a dead local server never masks a real quota error.
_CHAT = ("Chat, Director, Story and prompt-refine text (streaming replies; "
         "image attachments as vision input; tool/function calling)")
PROVIDER_CAPABILITIES = {
    "genai": {
        "summary": "Google Gemini via its native SDK. The only slot wired "
                   "for video generation, and the primary image/TTS route.",
        "hosting": "Cloud (Google AI Studio / Gemini API)",
        "api_key": "Required — GEMINI_API_KEY (GOOGLE_API_KEY also read)",
        "base_url": "Pre-filled; GEMINI_BASE_URL override rarely needed",
        "used_in_agent_bench": [
            _CHAT,
            "Image generation and reference-image editing "
            "(IMAGE_MODEL, default gemini-3.1-flash-lite-image, "
            "about $0.0336 per 1K image, paid only)",
            "Video generation — Gemini Omni 1.2 Flash via the "
            "Interactions API, the only video provider (VIDEO_MODEL, "
            "default gemini-omni-1.2-flash; Veo preview endpoints "
            "shut down 2026-10-22; paid only, about $0.07/s at 720p)",
            "Speech fallback tier (SPEECH_MODEL, default "
            "gemini-3.8-flash-lite-tts, labelled simulated accent)",
            "Reference-image detection and character-sheet vision checks",
        ],
        "capabilities": [
            "Chat/text: yes — multimodal models (text, image, audio, "
            "video input on capable models)",
            "Vision/image input: yes",
            "Image generation: yes (wired here)",
            "Video generation: yes, Gemini Omni 1.2 Flash (wired here)",
            "TTS/speech: yes (wired here as a fallback tier)",
            "Embeddings: offered by Google, not used in Agent Bench",
            "Tool/function calling: yes, native format",
            "Streaming: yes",
        ],
        "credit": {
            "free_tier": "Free tier: selected Gemini models free of charge, no credit card; per-project requests/min, tokens/min and requests/day limits (exact numbers per model in Google AI Studio; daily quota resets midnight Pacific). Some models (Pro/image/video tiers) are paid-only.",
            "credit_available": "No dollar credit on the Free tier. Paid use is prepay / pay-as-you-go on a linked Cloud Billing account (Google AI Pro/Ultra subscribers can claim monthly API credits in AI Studio).",
            "usage": "No balance/usage API readable with a Gemini API key — check quota and spend in Google AI Studio (Usage / Rate limits) for the key's project.",
            "live_check": False,
            "checked": "Published terms checked Dec 2026; provider terms can change — the provider console is the source of truth.",
        },
        "context": "Large / very large class, model-dependent",
        "failover": "Eligible (quota/rate-limit/failure/unavailable/blocked switch)",
        "notes": "Chat, image, video and speech use separate models — "
                 "the slot model is the chat model; media models come "
                 "from IMAGE_MODEL / VIDEO_MODEL / SPEECH_MODEL. Media "
                 "generation needs this key "
                 "regardless of which slot is active for chat.",
    },
    "claude": {
        "summary": "Anthropic Claude via its native SDK (brought back "
                   "2026-12-30 as the paid exception). Text + vision + "
                   "native tool use; no image/video/TTS generation.",
        "hosting": "Cloud (Anthropic API)",
        "api_key": "Required — ANTHROPIC_API_KEY",
        "base_url": "Pre-filled; ANTHROPIC_BASE_URL override optional",
        "used_in_agent_bench": [_CHAT],
        "capabilities": [
            "Chat/text: yes — strong coding/long-document models",
            "Vision/image input: yes",
            "Image generation: no (Claude does not generate images)",
            "Video generation: no",
            "TTS/speech: no",
            "Embeddings: not offered by Anthropic; not used here",
            "Tool/function calling: yes, native format",
            "Streaming: yes",
        ],
        "credit": {
            "free_tier": "No free tier, self-serve trial, or signup credit — Claude is the one paid exception in Engine (brought back at Hoang's request).",
            "credit_available": "Prepaid usage credits, minimum $5 purchase in the Claude Console. Latest models (vendor-checked 2026-12-30): Sonnet 5.6 $2/$10, Opus 5.6 $4/$20, Haiku 5.5 $0.10/$0.50 (prompts up to 100K tokens), Fable 5.2 $8/$40 per 1M in/out tokens.",
            "usage": "Balance is not readable with a normal API key — see the Claude Console Billing/Usage pages.",
            "live_check": False,
            "checked": "Published terms checked Dec 2026; provider terms can change — the provider console is the source of truth.",
        },
        "context": "Large / very large class, model-dependent",
        "failover": "Eligible (quota/rate-limit/unavailable/blocked switch)",
        "notes": "Choosing Claude as active does not change image/video/"
                 "speech routes — those still need the GenAI key.",
    },
    "openrouter": {
        "summary": "Aggregator: one key and base URL reach many vendors' "
                   "models, selected by a vendor/model id.",
        "hosting": "Cloud aggregator (routes to third-party providers)",
        "api_key": "Required — OPENROUTER_API_KEY",
        "base_url": "Pre-filled; OPENROUTER_BASE_URL override optional",
        "used_in_agent_bench": [_CHAT],
        "capabilities": [
            "Chat/text: yes, model chosen by vendor/model id "
            "(e.g. openrouter/free for a free model)",
            "Vision/image input: only if the routed model supports it",
            "Image generation: not wired here, even for routed models "
            "that offer it",
            "Video generation: not wired here",
            "TTS/speech: not wired here",
            "Embeddings: not used in Agent Bench",
            "Tool/function calling: if the routed model/provider "
            "supports it",
            "Streaming: yes",
        ],
        "credit": {
            "free_tier": "Free models (ids ending :free, or openrouter/free): 20 requests/min and 50 requests/day; buying 10+ credits lifetime raises the free-model cap to 1,000/day. Paid models draw on prepaid credits (1 credit = $1).",
            "credit_available": "Live check available with your key: key usage (today/week/month), per-key limit and remaining, free-tier flag; account total credits/usage when the key is a management/admin key.",
            "usage": "Use 'Check credit / usage' below, or openrouter.ai Credits/Keys pages.",
            "live_check": True,
            "checked": "Published terms checked Dec 2026; provider terms can change — the provider console is the source of truth.",
        },
        "context": "Entirely model-dependent (set by the routed model)",
        "failover": "Eligible as one slot (quota/rate-limit/failure/unavailable/blocked "
                    "switch); routing inside OpenRouter is separate",
        "notes": "Capabilities, context, price and limits follow the "
                 "routed model, not OpenRouter itself — check the model "
                 "page before relying on vision/tools.",
    },
    "ollama": {
        "summary": "Local models served by Ollama on your own machine. "
                   "No key, no cloud, works offline once models are pulled.",
        "hosting": "Local (your machine / LAN)",
        "api_key": "None — local server",
        "base_url": "OLLAMA_BASE_URL, default "
                    "http://host.docker.internal:11434 (host from Docker)",
        "used_in_agent_bench": [
            _CHAT,
            "Live model list from the local server (pulled models)",
        ],
        "capabilities": [
            "Chat/text: yes, whichever model you pulled",
            "Vision/image input: only vision models (e.g. llava-class)",
            "Image generation: no (not a diffusion server)",
            "Video generation: no",
            "TTS/speech: no",
            "Embeddings: local embedding models exist, not used here",
            "Tool/function calling: model-dependent",
            "Streaming: yes",
        ],
        "credit": {
            "free_tier": "Free and local: no account, no credits, no usage metering. Cost is your own hardware/electricity and disk for pulled models.",
            "credit_available": "No credit balance exists to check.",
            "usage": "No usage billing; watch your own machine's CPU/GPU/RAM while it runs.",
            "live_check": False,
            "checked": "Published terms checked Dec 2026; provider terms can change — the provider console is the source of truth.",
        },
        "context": "Set by the model and Ollama runtime settings; "
                   "often smaller than cloud slots by default",
        "failover": "Opt-in only — joins when named in the failover "
                    "order or active (a stopped local server must not "
                    "mask a real cloud quota error)",
        "notes": "Speed/quality depend on your hardware and model size. "
                 "The model must be pulled first (ollama pull <model>); "
                 "↻ Models lists what is installed.",
    },
    "custom": {
        "summary": "Any OpenAI-compatible endpoint you point it at "
                   "(self-hosted gateway, vLLM, another vendor, …).",
        "hosting": "Wherever your endpoint runs (cloud or local)",
        "api_key": "Optional — CUSTOM_AI_API_KEY if your endpoint needs one",
        "base_url": "Required — CUSTOM_AI_BASE_URL (no default); "
                    "CUSTOM_AI_MODEL sets the model from .env",
        "used_in_agent_bench": [_CHAT],
        "capabilities": [
            "Chat/text: yes if the endpoint speaks OpenAI chat format",
            "Vision/image input: only if endpoint + model support "
            "image_url content",
            "Image generation: not wired here",
            "Video generation: not wired here",
            "TTS/speech: not wired here",
            "Embeddings: not used in Agent Bench",
            "Tool/function calling: only if endpoint + model support it",
            "Streaming: attempted; endpoint must support SSE streaming",
        ],
        "credit": {
            "free_tier": "Depends entirely on the endpoint you point it at — kept in Engine because it can be a free/local endpoint, but Agent Bench cannot verify its pricing. If your endpoint is paid-only it has no free tier; use GenAI, OpenRouter free models, or Ollama for a guaranteed free route.",
            "credit_available": "No standard credit/balance API for OpenAI-compatible endpoints.",
            "usage": "Check the endpoint provider's own dashboard/billing page.",
            "live_check": False,
            "checked": "Published terms checked Dec 2026; provider terms can change — the provider console is the source of truth.",
        },
        "context": "Entirely endpoint/model-dependent",
        "failover": "Eligible once base URL + model are set "
                    "(quota/rate-limit/failure/unavailable/blocked switch)",
        "notes": "Agent Bench cannot verify what a custom endpoint "
                 "supports — unsupported vision/tools/streaming surface "
                 "as plain provider errors in Console.",
    },
}

# Preview-parity Engine card layout metadata: summary chips (kind / cost /
# speed + credit chip), the Capability-details grid (best for / API style /
# context / speed / cost / privacy), Chat/Reasoning/Coding/Vision/Tool-use
# ratings, the per-model cost guide (relative tier + terms + one-tap
# example model id) and the vendor source link -- the same layout/style
# the hosted preview Engine cards show. Ratings are honest classes, not
# benchmarks: aggregator/local/custom providers are model-dependent.
PROVIDER_CAPABILITY_LAYOUT = {
    "genai": {
        "chips": ["☁️ Cloud", "🎁 Free tier", "⚡ Fast"],
        "credit_chip": "🎁 Free tier available",
        "best_for": "All-round chat plus the only wired image, video "
                    "(Omni) and speech-fallback routes",
        "api_style": "Native Google GenAI SDK",
        "speed": "Fast (Flash/Lite models fastest)",
        "cost": "Free tier for selected models; paid per-token beyond it",
        "privacy": "Cloud — prompts leave your machine to Google",
        "ratings": {"Chat": "Strong", "Reasoning": "Strong",
                    "Coding": "Strong", "Vision": "Strong",
                    "Tool use": "Strong"},
        "source_label": "Google AI Studio — pricing & rate limits",
        "source_url": "https://ai.google.dev/gemini-api/docs/pricing",
        "model_guide": [
            {"icon": "🎁", "tier": "Free tier",
             "family": "Flash / Flash-Lite chat models",
             "terms": "Free within per-project quotas; paid $0.25–$1.50 "
                      "in / $1.50–$7.50 out per 1M tokens by model.",
             "example": "gemini-3.5-flash-lite"},
            {"icon": "🎁", "tier": "Free tier",
             "family": "Speech (TTS) models",
             "terms": "Free tier; paid from $0.50/$6 per 1M tokens "
                      "(about $0.009/min).",
             "example": "gemini-3.8-flash-lite-tts"},
            {"icon": "$", "tier": "Paid only",
             "family": "Image generation models",
             "terms": "About $0.0336 per 1K image; no free tier.",
             "example": "gemini-3.1-flash-lite-image"},
            {"icon": "$$$", "tier": "Paid only",
             "family": "Video — Gemini Omni 1.2 Flash",
             "terms": "About $0.023/s 360p, $0.07/s 720p, $0.104/s "
                      "1080p, $0.209/s 4K; no free tier.",
             "example": "gemini-omni-1.2-flash"},
        ],
    },
    "claude": {
        "chips": ["☁️ Cloud", "💲 Paid — no free tier", "⚡ Fast"],
        "credit_chip": "💲 No free API usage",
        "best_for": "Coding, long documents and careful reasoning",
        "api_style": "Native Anthropic SDK",
        "speed": "Fast (Haiku fastest, Fable slowest)",
        "cost": "Paid only — prepaid credits, minimum $5",
        "privacy": "Cloud — prompts leave your machine to Anthropic",
        "ratings": {"Chat": "Strong", "Reasoning": "Strong",
                    "Coding": "Strong", "Vision": "Strong",
                    "Tool use": "Strong"},
        "source_label": "Anthropic — Claude pricing",
        "source_url": "https://docs.anthropic.com/en/docs/about-claude/pricing",
        "model_guide": [
            {"icon": "$", "tier": "Paid",
             "family": "Haiku — fastest/cheapest",
             "terms": "$0.10/$0.50 per 1M tokens up to 100K-token "
                      "prompts, then $0.50/$2.50.",
             "example": "claude-haiku-5-5"},
            {"icon": "$$", "tier": "Paid",
             "family": "Sonnet — balanced default",
             "terms": "$2 in / $10 out per 1M tokens.",
             "example": "claude-sonnet-5-6"},
            {"icon": "$$$", "tier": "Paid",
             "family": "Opus — hardest tasks",
             "terms": "$4 in / $20 out per 1M tokens.",
             "example": "claude-opus-5-6"},
            {"icon": "$$$", "tier": "Paid",
             "family": "Fable — premium",
             "terms": "$8 in / $40 out per 1M tokens.",
             "example": "claude-fable-5-2"},
        ],
    },
    "openrouter": {
        "chips": ["☁️ Cloud aggregator", "🆓 Free models",
                  "⚡ Varies by model"],
        "credit_chip": "🆓 Free models · live balance check",
        "best_for": "One key reaching many vendors' models, incl. free ones",
        "api_style": "OpenAI-compatible (vendor/model ids)",
        "speed": "Varies by routed model/provider",
        "cost": ":free models $0 within caps; paid models draw credits",
        "privacy": "Cloud — routed to the model's third-party provider",
        "ratings": {"Chat": "Model-dependent",
                    "Reasoning": "Model-dependent",
                    "Coding": "Model-dependent",
                    "Vision": "Model-dependent",
                    "Tool use": "Model-dependent"},
        "source_label": "OpenRouter — model catalogue & pricing",
        "source_url": "https://openrouter.ai/models",
        "model_guide": [
            {"icon": "🆓", "tier": "Free",
             "family": ":free models / openrouter/free router",
             "terms": "$0 — 20 requests/min, 50/day (1,000/day after "
                      "buying 10+ credits lifetime).",
             "example": "openrouter/free"},
            {"icon": "💲", "tier": "Varies",
             "family": "Paid routed models",
             "terms": "Prepaid credits (1 credit = $1); price follows "
                      "the routed model — check its model page.",
             "example": ""},
        ],
    },
    "ollama": {
        "chips": ["🏠 Local", "🆓 Free", "🖥️ Hardware-dependent"],
        "credit_chip": "🏠 Free — no credits/metering",
        "best_for": "Private/offline chat on your own machine, no key",
        "api_style": "Ollama local server (OpenAI-compatible chat)",
        "speed": "Hardware-dependent (your CPU/GPU and model size)",
        "cost": "Free — your hardware/electricity only",
        "privacy": "Local — prompts stay on your machine/LAN",
        "ratings": {"Chat": "Good", "Reasoning": "Model-dependent",
                    "Coding": "Model-dependent",
                    "Vision": "Model-dependent",
                    "Tool use": "Model-dependent"},
        "source_label": "Ollama — model library",
        "source_url": "https://ollama.com/library",
        "model_guide": [
            {"icon": "🏠", "tier": "Local — free",
             "family": "Pulled local models (pull first)",
             "terms": "No account, credits or metering; disk/RAM/VRAM "
                      "are yours. ↻ Models lists what is installed.",
             "example": "qwen3.5:4b"},
        ],
    },
    "custom": {
        "chips": ["🔌 Your endpoint", "❓ Cost varies",
                  "⚡ Endpoint-dependent"],
        "credit_chip": "❓ Endpoint-dependent",
        "best_for": "Any OpenAI-compatible endpoint you run or rent",
        "api_style": "OpenAI-compatible (your base URL)",
        "speed": "Endpoint/model-dependent",
        "cost": "Depends entirely on your endpoint",
        "privacy": "Wherever your endpoint runs — check its operator",
        "ratings": {"Chat": "Model-dependent",
                    "Reasoning": "Model-dependent",
                    "Coding": "Model-dependent",
                    "Vision": "Model-dependent",
                    "Tool use": "Model-dependent"},
        "source_label": "",
        "source_url": "",
        "model_guide": [
            {"icon": "💲", "tier": "Varies",
             "family": "Endpoint-defined models",
             "terms": "Agent Bench cannot know this endpoint's pricing "
                      "or free tier — check its provider dashboard.",
             "example": ""},
        ],
    },
}
for _prov, _layout in PROVIDER_CAPABILITY_LAYOUT.items():
    PROVIDER_CAPABILITIES.setdefault(_prov, {}).update(_layout)

def model_cost_info(provider, model):
    """Cost / free-tier badge for one model in one Engine slot.

    Classification only (icon + label + short detail), grounded in the
    per-provider credit terms above -- no invented per-token prices,
    which change and are not readable with a normal API key. The UI
    mirrors these rules so typing/selecting a model updates the badge
    live; fetched model lists carry this server-side copy per model.
    """
    p = (provider or "").strip().lower()
    m = (model or "").strip()
    low = m.lower()
    if not m:
        return {"icon": "❓", "tier": "unknown", "label": "No model selected",
                "detail": "Pick or type a model to see its cost / free-tier info."}
    _repl = deprecated_model_replacement(p, m)
    if _repl:
        return {"icon": "⚠️", "tier": "deprecated",
                "label": "Removed — deprecated model",
                "detail": f"{m} is deprecated/shut down and has been "
                          f"removed; {_repl} is used instead. "
                          + MODEL_PRICE_NOTES.get(_repl, "")}
    if p == "ollama":
        return {"icon": "🏠", "tier": "local_free",
                "label": "Local — free",
                "detail": "Runs on your own machine: no account, credits or "
                          "usage metering (your hardware/electricity only)."}
    if p == "custom":
        return {"icon": "❓", "tier": "endpoint_dependent",
                "label": "Cost depends on your endpoint",
                "detail": "Agent Bench cannot know this endpoint's pricing "
                          "or free tier — check its provider dashboard."}
    if p == "openrouter":
        if low.endswith(":free") or low in ("openrouter/free", "free"):
            return {"icon": "🆓", "tier": "free",
                    "label": "Free model",
                    "detail": "OpenRouter free model: 20 requests/min, "
                              "50/day (1,000/day after buying 10+ credits "
                              "lifetime)."}
        return {"icon": "💲", "tier": "paid",
                "label": "Paid — prepaid credits",
                "detail": "Draws on OpenRouter prepaid credits (1 credit = "
                          "$1); price follows the routed model."}
    if p == "claude":
        return {"icon": "💲", "tier": "paid",
                "label": "Paid — no free tier",
                "detail": MODEL_PRICE_NOTES.get(
                    low, "Anthropic Claude is prepaid/pay-as-you-go "
                         "(minimum $5 credits); price follows the model.")
                + " (vendor-checked 2026-12-30)"}
    if p == "genai":
        if low in MODEL_PRICE_NOTES:
            paid_only = low.startswith("gemini-omni") or "-image" in low
            return {"icon": "💲" if paid_only else "🆓💲",
                    "tier": "paid" if paid_only else "free_tier_or_paid",
                    "label": "Paid only" if paid_only else "Free tier available",
                    "detail": MODEL_PRICE_NOTES[low]
                              + " (vendor-checked 2026-12-30)"}
        if any(x in low for x in ("veo", "imagen", "-image", "tts", "omni",
                                  "audio", "embedding")) or "-pro" in low \
                or low.endswith("pro"):
            return {"icon": "💲", "tier": "paid",
                    "label": "Paid tier",
                    "detail": "Pro / image / video / speech Gemini models "
                              "are paid-only (no free tier); billed to the "
                              "linked Cloud Billing account."}
        if "flash" in low or "gemma" in low:
            return {"icon": "🆓💲", "tier": "free_tier_or_paid",
                    "label": "Free tier available",
                    "detail": "Selected Flash/Gemma models are free of "
                              "charge within per-project rate/day quotas "
                              "(AI Studio); paid use beyond that."}
        return {"icon": "🆓💲", "tier": "free_tier_or_paid",
                "label": "Free tier for selected models",
                "detail": "Some Gemini models have a free tier, others "
                          "are paid-only — check this model in Google AI "
                          "Studio rate limits."}
    return {"icon": "❓", "tier": "unknown",
            "label": "Cost unknown",
            "detail": "Check the provider's pricing page for this model."}


# Providers removed from Engine: named in an old saved config, .env, or
# model profile they are ignored with a Console note, never a crash, and
# their saved keys are dropped on the next Engine save (never echoed).
REMOVED_ENGINE_PROVIDERS = ("groq", "azure", "together", "xai",
                            "lmstudio", "openai", "deepseek", "mistral")
_ENGINE_MIGRATION_NOTES = []

VALID_PROVIDERS = tuple(PROVIDER_SLOTS)
OPENAI_COMPAT_PROVIDERS = tuple(
    k for k, v in PROVIDER_SLOTS.items() if v["kind"] in ("openai_compat", "ollama"))
MAX_TOOL_ROUNDS = 20
try:
    TOOL_TIMEOUT = int(os.environ.get("TOOL_TIMEOUT", "120") or 120)
except ValueError:
    TOOL_TIMEOUT = 120  # seconds for custom tools
MODEL_TIMEOUT = 120  # seconds per LLM API call
# YouTube Shorts draft script turn bounds (Hoang, Dec 31: the status
# hung with no way out). The script is a small JSON reply, so each
# provider gets a short budget and the whole turn -- failover chain
# plus the buffered translation pass -- has an overall deadline.
# Without this, 120s per provider x up to 5 failover slots, then a
# second full chain for translation, could sit on the status bubble
# for many minutes with no error, cancel or retry.
def _env_seconds(name, default, lo, hi):
    try:
        return max(lo, min(hi, float(os.environ.get(name, "") or default)))
    except ValueError:
        return float(default)
YT_SCRIPT_PROVIDER_TIMEOUT = _env_seconds(
    "AGENTBENCH_YT_SCRIPT_PROVIDER_TIMEOUT_SEC", 35, 5, 120)
YT_SCRIPT_OVERALL_TIMEOUT = _env_seconds(
    "AGENTBENCH_YT_SCRIPT_OVERALL_TIMEOUT_SEC", 90, 10, 300)

# ---------------------------------------------------------------------------
# CHAT MEDIA FEATURES (preview features, ported from the hosted preview)
# ---------------------------------------------------------------------------
# Video creation options shown in Chat when Video mode is selected.
# Veo 3.1 alignment (eleventh batch): lengths 4/6/8s, views 16:9 / 9:16 only.
# Dec 31: Hoang asked the YouTube draft to auto-select 10s, so "xlong"
# (10s) is a current length too (Video + Refine selectors, badge,
# refine carry); older clips keep their stored options/badges.
VIDEO_LENGTHS = {"short": 4, "medium": 6, "long": 8, "xlong": 10}  # label -> seconds
LEGACY_VIDEO_LENGTHS = {"short": 5, "medium": 10, "long": 15}  # pre-alignment badges
LEGACY_LENGTH_MAP = {5: "short", 10: "medium", 15: "long", 4: "short", 6: "medium", 8: "long"}
VIDEO_QUALITIES = {
    "low": "360p",
    "standard": "720p",
    "hd": "1080p",
    "ultra": "4K",
}
VIDEO_VIEWS = {
    "landscape": "16:9",
    "portrait": "9:16",
}
LEGACY_VIDEO_VIEWS = {"square": "1:1", "cinematic": "21:9"}  # pre-alignment badges only
# Camera direction (prompt-level; Veo has no camera API parameters, so the
# selected angle/view/range/zoom are written into the preview-frame and
# actual-video prompts and stored on the clip like length/quality/view).
VIDEO_CAMERA_ANGLES = {
    "auto": "auto camera angle, chosen to suit the subject and scene",
    "eye-level": "eye-level camera angle",
    "low-angle": "low camera angle looking up at the subject",
    "high-angle": "high camera angle looking down at the subject",
    "overhead": "overhead top-down camera angle",
    "dutch": "dutch-tilt camera angle",
    "over-shoulder": "over-the-shoulder camera angle",
    "pov": "first-person point-of-view camera",
    "aerial": "aerial drone camera angle",
}
VIDEO_CAMERA_VIEWS = {
    "auto": "auto camera view, framing chosen to suit the subject",
    "wide": "wide establishing shot",
    "full": "full shot showing the whole subject",
    "medium": "medium shot",
    "medium-close-up": "medium close-up shot",
    "close-up": "close-up shot",
    "extreme-close-up": "extreme close-up shot",
}
VIDEO_CAMERA_RANGES = {
    "auto": "auto range from the subject, chosen to suit the scene",
    "close": "close range to the subject",
    "medium": "medium range from the subject",
    "long": "long range from the subject",
    "extreme-long": "extreme long range from the subject",
}
VIDEO_CAMERA_ZOOMS = {
    "auto": "auto zoom, chosen to suit the subject and scene",
    "none": "no zoom, camera distance stays fixed",
    "slow-in": "slow smooth zoom in",
    "slow-out": "slow smooth zoom out",
    "fast-in": "fast zoom in",
    "fast-out": "fast zoom out",
}
DEFAULT_VIDEO_OPTIONS = {"length": "short", "quality": "standard", "view": "landscape",
                         "camera_angle": "auto", "camera_view": "auto",
                         "camera_range": "auto", "camera_zoom": "none",
                         "camera_zoom_framing": 1}
# Image camera direction mirrors Video's angle/view/range; zoom is the
# still-photo focal framing (a still has no slow/fast zoom motion).
IMAGE_CAMERA_ZOOMS = {
    "ultra-wide": "0.5x ultra-wide zoom, very wide field of view",
    "wide": "0.75x wide zoom, wide field of view",
    "standard": "1x standard zoom, natural field of view",
    "telephoto-2x": "2x telephoto zoom, compressed perspective",
    "telephoto-3x": "3x telephoto zoom, strongly compressed perspective",
    "super-telephoto-5x": "5x super-telephoto zoom, very compressed perspective",
}
DEFAULT_IMAGE_OPTIONS = {"camera_angle": "auto", "camera_view": "auto",
                         "camera_range": "auto", "camera_zoom": "1"}

# Chat attachments: at most 5 files, 6 MB each.
MAX_CHAT_ATTACHMENTS = 5
MAX_ATTACHMENT_BYTES = 6 * 1024 * 1024
TEXT_ATTACHMENT_EXTS = (
    ".txt", ".md", ".json", ".csv", ".py", ".js", ".ts", ".html", ".css",
    ".xml", ".yaml", ".yml", ".log", ".rst", ".sh",
)

# Prompt refinement: a SHORT list of key recommendations per category.
# Only the four options associated with the current composer are shown:
# General chat (auto/story), Image, Audio, or Video. Each entry is
# (label, category, mode, hint, template); labels/hints stay short and
# templates add only the key descriptors for that category. The template
# is the deterministic fallback when no LLM key is configured; with an
# LLM the draft is rewritten concisely instead (refine_prompt_with_engine).
REFINE_STYLES = {
    # General chat
    "general-clear": ("Clear & concise", "general", "auto", "goal + output",
        "{draft} Answer clearly, briefly, and directly."),
    "general-steps": ("Step by step", "general", "auto", "short numbered steps",
        "{draft} Give short numbered steps."),
    "general-explain": ("Explain simply", "general", "auto", "plain words + example",
        "{draft} Explain simply, with one example."),
    "general-compare": ("Compare options", "general", "auto", "table + recommendation",
        "{draft} Compare the options in a short table and recommend one."),
    # Image
    "image-photorealistic": ("Photorealistic", "image", "image", "natural light, sharp detail",
        "{draft}, photorealistic, natural light, sharp detail"),
    "image-cinematic": ("Cinematic", "image", "image", "dramatic light, film still",
        "{draft}, cinematic film still, dramatic light, shallow depth of field"),
    "image-product": ("Product shot", "image", "image", "studio light, clean background",
        "{draft}, clean product photo, studio light, neutral background"),
    "image-illustration": ("Illustration", "image", "image", "bold, consistent style",
        "{draft}, polished illustration, bold composition, consistent style"),
    # Audio — the refined text is spoken aloud, so it stays script-only:
    # no delivery labels or directions are added to the words themselves.
    "audio-natural": ("Natural narration", "audio", "audio", "clear, conversational",
        "{draft}"),
    "audio-warm": ("Warm & friendly", "audio", "audio", "friendly, gentle pace",
        "{draft}"),
    "audio-energetic": ("Energetic promo", "audio", "audio", "upbeat, punchy",
        "{draft}"),
    "audio-calm": ("Calm storytelling", "audio", "audio", "soft, unhurried pauses",
        "{draft}"),
    # Video
    "video-cinematic": ("Cinematic", "video", "video", "smooth move, dramatic light",
        "{draft}, cinematic shot, smooth camera move, dramatic light"),
    "video-product": ("Product demo", "video", "video", "clean reveal, bright light",
        "{draft}, product demo, smooth reveal, bright studio light"),
    "video-social": ("Social short", "video", "video", "fast hook, bold text",
        "{draft}, vertical social short, fast hook, bold on-screen text"),
    "video-documentary": ("Documentary", "video", "video", "natural light, steady shot",
        "{draft}, documentary shot, natural light, steady camera"),
}
# Older style ids keep working through the API but are not listed: the
# dropdown only ever shows the current category's four key options.
LEGACY_REFINE_STYLE_ALIASES = {
    "general-professional": "general-clear",
    "image-poster": "image-illustration",
    "audio-clear": "audio-natural",
    "video-animation": "video-cinematic",
    "image-editorial": "image-illustration",
    "image-3d": "image-photorealistic",
    "doc-spec": "general-steps",
    "doc-guide": "general-steps",
    "doc-report": "general-professional",
    "doc-api": "general-clear",
    "doc-meeting": "general-professional",
}
REFINE_CATEGORY_BY_MODE = {
    "auto": "general", "general": "general", "story": "general",
    "image": "image", "audio": "audio", "video": "video",
}


def _refine_fallback(style_id: str, draft: str, template: str) -> str:
    """Short deterministic fallback. Audio stays spoken words only —
    punctuation carries the delivery, never a spoken label."""
    text = " ".join((draft or "").split()).strip()
    if style_id.startswith("audio-"):
        if style_id == "audio-calm":
            text = text.replace(". ", "... ")
        if style_id == "audio-clear":
            text = text.replace(" - ", ", ").replace(" — ", ", ")
        if text and text[-1] not in ".!?…":
            text += "!" if style_id == "audio-energetic" else "."
        elif style_id == "audio-energetic" and text.endswith("."):
            text = text[:-1] + "!"
        return text
    return template.format(draft=text.rstrip(" ,"))


# Actual-video jobs (in-memory; a job is created by POST /api/video/actual
# and polled with GET /api/video/jobs/{job_id}).
VIDEO_JOBS = {}
VIDEO_JOBS_LOCK = threading.Lock()

# Video generation provider. Only "genai" (Gemini Omni image-to-video
# via the Interactions API; Veo preview endpoints shut down 2026-10-22)
# is implemented; it is key-gated on GEMINI_API_KEY and model-gated on
# VIDEO_MODEL (default gemini-omni-1.2-flash). No key is ever hard-coded:
# without a configured provider/key the job fails closed with an
# explanation instead of producing a fake video.
# (Assigned below, after clean_env is defined.)


def clean_env(key: str, default: str = "") -> str:
    value = (os.environ.get(key) or default).strip().strip("\ufeff").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        value = value[1:-1].strip()
    return value


VIDEO_PROVIDER = clean_env("VIDEO_PROVIDER", "genai")
VIDEO_MODEL = current_model(
    "genai", clean_env("VIDEO_MODEL", "gemini-omni-1.2-flash"))


try:
    _lo, _hi = (int(x) for x in clean_env("APP_PORT_RANGE", "8100-8110").split("-"))
except Exception:
    _lo, _hi = 8100, 8110
APP_PORTS = list(range(_lo, _hi + 1))

def _temperature_kwargs(temp) -> dict:
    """{} when temperature is unset (None): the parameter is omitted
    from the provider request entirely, so the provider/model default
    applies. A set value is sent as-is.

    NEVER use this for Claude: anthropic SDK 2.x removed the
    temperature parameter from messages.create()/messages.stream()
    (passing it raises "Messages.stream() got an unexpected keyword
    argument 'temperature'"), so Claude calls send no temperature at
    all and the provider default always applies for that engine."""
    return {} if temp is None else {"temperature": float(temp)}


def _clean_temperature(value):
    """None = unset for that engine; numbers clamp to the Engine range."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.3
    return max(0.0, min(2.0, float(value)))


def _engine_temperature(provider: str):
    """This engine's own temperature (None = unset, not sent)."""
    temps = ENGINE_CONFIG.get("temperatures") or {}
    if provider in temps:
        return _clean_temperature(temps[provider])
    return _clean_temperature(ENGINE_CONFIG.get("temperature", 0.3))


def _sync_active_temperature():
    ENGINE_CONFIG["temperature"] = _engine_temperature(
        ENGINE_CONFIG.get("provider", "genai"))


ENGINE_CONFIG = {
    "provider": clean_env("ENGINE_PROVIDER", "genai").lower(),
    "model": clean_env("MODEL_NAME", "gemini-3.5-flash-lite"),
    # Per-engine temperature: None = unset for that engine only (no
    # temperature sent to it, its provider default applies). Changing
    # one engine never changes another. "temperature" mirrors the
    # active engine for older readers/config files.
    "temperatures": {prov: 0.3 for prov in PROVIDER_SLOTS},
    "temperature": 0.3,
    # Per-slot key / base URL / model. Env vars seed each slot and win
    # over the saved engine_config.json on restart.
    "keys": {prov: (clean_env(slot["env_key"]) if slot["env_key"] else "")
             for prov, slot in PROVIDER_SLOTS.items()},
    "urls": {prov: clean_env(slot["env_url"], slot["default_url"])
             for prov, slot in PROVIDER_SLOTS.items()},
    "models": {prov: slot["default_model"]
               for prov, slot in PROVIDER_SLOTS.items()},
    # Provider auto-failover: on a quota / usage-limit / rate-limit error,
    # retry the same request on the next configured provider slot.
    # ENGINE_FAILOVER=false disables; ENGINE_FAILOVER_ORDER is an optional
    # comma-separated priority list (default: slot order above).
    "failover_enabled": clean_env("ENGINE_FAILOVER", "true").lower()
                        not in ("0", "false", "no", "off"),
    "failover_order": [p.strip().lower() for p in
                       clean_env("ENGINE_FAILOVER_ORDER").split(",")
                       if p.strip().lower() in PROVIDER_SLOTS],
    # Local-app fallback: when every provider hits its usage limit during
    # image/video creation, switch to the local media_studio app; audio
    # switches to voice_studio. LOCAL_MEDIA_FALLBACK=false disables.
    "local_fallback_enabled": clean_env("LOCAL_MEDIA_FALLBACK", "true").lower()
                        not in ("0", "false", "no", "off"),
    "failover_cooldown_seconds": max(0, int(
        clean_env("ENGINE_FAILOVER_COOLDOWN_SECONDS", "300") or 300))
        if clean_env("ENGINE_FAILOVER_COOLDOWN_SECONDS", "300").isdigit()
        else 300,
}
_removed_in_order = [p.strip().lower() for p in
                     clean_env("ENGINE_FAILOVER_ORDER").split(",")
                     if p.strip().lower() in REMOVED_ENGINE_PROVIDERS]
if _removed_in_order:
    _ENGINE_MIGRATION_NOTES.append(
        "ENGINE_FAILOVER_ORDER named removed provider(s) "
        + ", ".join(sorted(set(_removed_in_order)))
        + "; ignored (removed from Engine).")
ENGINE_CONFIG["keys"]["ollama"] = "ollama"  # local, no real key needed
if not ENGINE_CONFIG["keys"].get("genai") and clean_env("GOOGLE_API_KEY"):
    ENGINE_CONFIG["keys"]["genai"] = clean_env("GOOGLE_API_KEY")
if not ENGINE_CONFIG["keys"].get("custom") and clean_env("CUSTOM_API_KEY"):
    ENGINE_CONFIG["keys"]["custom"] = clean_env("CUSTOM_API_KEY")
if clean_env("CUSTOM_AI_MODEL"):
    ENGINE_CONFIG["models"]["custom"] = clean_env("CUSTOM_AI_MODEL")
if ENGINE_CONFIG["provider"] not in VALID_PROVIDERS:
    _ENGINE_MIGRATION_NOTES.append(
        f"ENGINE_PROVIDER={ENGINE_CONFIG['provider']} is not an Engine "
        f"provider any more (it was removed from Engine); "
        f"falling back to genai. Set ENGINE_PROVIDER to one of: "
        + ", ".join(VALID_PROVIDERS) + ".")
    ENGINE_CONFIG["provider"] = "genai"
if clean_env("MODEL_NAME") or ENGINE_CONFIG["provider"] == "genai":
    ENGINE_CONFIG["models"][ENGINE_CONFIG["provider"]] = ENGINE_CONFIG["model"]
else:
    ENGINE_CONFIG["model"] = ENGINE_CONFIG["models"].get(
        ENGINE_CONFIG["provider"], "")


# Engine settings applied in the UI persist outside the workspace (the Files
# API serves workspace files, so a key must never live there), mode 0600.
# Env vars still win over the saved file. Override the location with
# AGENTBENCH_ENGINE_CONFIG (e.g. a mounted volume path in Docker).
ENGINE_CONFIG_PATH = _derive_dir(
    "AGENTBENCH_ENGINE_CONFIG", ".agentbench", "engine_config.json")

def _load_saved_engine_config():
    try:
        with open(ENGINE_CONFIG_PATH, "r", encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return
    if not isinstance(saved, dict):
        return
    # Precedence: environment variables win over this saved file.
    saved_provider = str(saved.get("provider") or "").strip().lower()
    removed_saved_provider = saved_provider in REMOVED_ENGINE_PROVIDERS
    if saved_provider in VALID_PROVIDERS and not clean_env("ENGINE_PROVIDER"):
        ENGINE_CONFIG["provider"] = saved_provider
    if "temperature" in saved:
        # Legacy single temperature: seed every engine with it (the old
        # global behaviour), then per-engine values below override.
        _legacy_temp = _clean_temperature(saved.get("temperature"))
        ENGINE_CONFIG["temperatures"] = {
            prov: _legacy_temp for prov in VALID_PROVIDERS}
        ENGINE_CONFIG["temperature"] = _legacy_temp
    if isinstance(saved.get("temperatures"), dict):
        for prov, value in saved["temperatures"].items():
            prov = str(prov).strip().lower()
            if prov in VALID_PROVIDERS:
                ENGINE_CONFIG["temperatures"][prov] = _clean_temperature(value)
    if isinstance(saved.get("failover_enabled"), bool) \
            and not clean_env("ENGINE_FAILOVER"):
        ENGINE_CONFIG["failover_enabled"] = saved["failover_enabled"]
    if isinstance(saved.get("local_fallback_enabled"), bool) \
            and not clean_env("LOCAL_MEDIA_FALLBACK"):
        ENGINE_CONFIG["local_fallback_enabled"] = saved["local_fallback_enabled"]
    if isinstance(saved.get("failover_order"), list) \
            and not clean_env("ENGINE_FAILOVER_ORDER"):
        ENGINE_CONFIG["failover_order"] = [
            str(p).strip().lower() for p in saved["failover_order"]
            if str(p).strip().lower() in VALID_PROVIDERS]
        _gone = sorted({str(p).strip().lower()
                        for p in saved["failover_order"]
                        if str(p).strip().lower()
                        in REMOVED_ENGINE_PROVIDERS})
        if _gone:
            _ENGINE_MIGRATION_NOTES.append(
                "Saved failover order named removed provider(s) "
                + ", ".join(_gone) + "; ignored.")
    for prov, url in (saved.get("urls") or {}).items():
        slot = PROVIDER_SLOTS.get(prov)
        if slot and url and not clean_env(slot["env_url"]):
            ENGINE_CONFIG["urls"][prov] = str(url)
    for prov, mdl in (saved.get("models") or {}).items():
        if prov in VALID_PROVIDERS and mdl:
            ENGINE_CONFIG["models"][prov] = str(mdl)
    if clean_env("CUSTOM_AI_MODEL"):
        ENGINE_CONFIG["models"]["custom"] = clean_env("CUSTOM_AI_MODEL")
    # Legacy single-model files: "model" was the active provider's model.
    # Never carry a removed provider's model onto the fallback slot.
    if saved.get("model") and not removed_saved_provider:
        ENGINE_CONFIG["models"][ENGINE_CONFIG["provider"]] = str(saved["model"])
    for prov, key in (saved.get("keys") or {}).items():
        slot = PROVIDER_SLOTS.get(prov)
        if slot and slot["env_key"] and key and not clean_env(slot["env_key"]):
            ENGINE_CONFIG["keys"][prov] = str(key)
    _gone_saved = sorted(
        {str(p).strip().lower()
         for section in ("keys", "models", "urls", "temperatures")
         for p in (saved.get(section) or {})
         if str(p).strip().lower() in REMOVED_ENGINE_PROVIDERS}
        | ({saved_provider} if removed_saved_provider else set()))
    if _gone_saved:
        _ENGINE_MIGRATION_NOTES.append(
            "Saved Engine settings named removed provider(s) "
            + ", ".join(_gone_saved)
            + " (removed from Engine); "
              "their saved key/model/URL are ignored and dropped on "
              "the next Engine save. Azure Speech country voices "
              "(AZURE_SPEECH_KEY/REGION) are separate and unaffected.")
    if removed_saved_provider and not clean_env("ENGINE_PROVIDER"):
        # Sensible fallback: first slot (slot order) that can actually
        # be called, else genai (the default) with its preset model.
        # Local slots are excluded: their preset model/URL exist whether
        # or not the local server runs (same opt-in rule as failover).
        for prov in VALID_PROVIDERS:
            if prov == "ollama":
                continue
            if (ENGINE_CONFIG["models"].get(prov) or "").strip() and (
                    ENGINE_CONFIG["keys"].get(prov)
                    or prov == "custom") and (
                    prov != "custom" or ENGINE_CONFIG["urls"].get(prov)):
                ENGINE_CONFIG["provider"] = prov
                break
        else:
            ENGINE_CONFIG["provider"] = "genai"
        _ENGINE_MIGRATION_NOTES.append(
            f"Active provider was {saved_provider} (removed); now "
            f"{ENGINE_CONFIG['provider']}. Pick another slot in Engine "
            "and Apply to change it.")
    ENGINE_CONFIG["model"] = (clean_env("MODEL_NAME")
                              or ENGINE_CONFIG["models"].get(ENGINE_CONFIG["provider"], ""))
    ENGINE_CONFIG["models"][ENGINE_CONFIG["provider"]] = ENGINE_CONFIG["model"]
    _sync_active_temperature()

def _save_engine_config_file() -> bool:
    try:
        os.makedirs(os.path.dirname(ENGINE_CONFIG_PATH) or ".", exist_ok=True)
        tmp = ENGINE_CONFIG_PATH + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"provider": ENGINE_CONFIG["provider"],
                       "model": ENGINE_CONFIG["model"],
                       "models": {k: v for k, v in
                                  ENGINE_CONFIG["models"].items()
                                  if k in VALID_PROVIDERS},
                       "temperatures": {k: _clean_temperature(v) for k, v in
                                        ENGINE_CONFIG["temperatures"].items()
                                        if k in VALID_PROVIDERS},
                       # Legacy mirror of the active engine only.
                       "temperature": _engine_temperature(
                           ENGINE_CONFIG["provider"]),
                       "failover_enabled": ENGINE_CONFIG["failover_enabled"],
                       "local_fallback_enabled": ENGINE_CONFIG.get("local_fallback_enabled", True),
                       "failover_order": ENGINE_CONFIG["failover_order"],
                       "urls": {k: v for k, v in
                                ENGINE_CONFIG["urls"].items()
                                if k in VALID_PROVIDERS},
                       "keys": {k: v for k, v in ENGINE_CONFIG["keys"].items()
                                if k in VALID_PROVIDERS
                                and k != "ollama" and v}}, f)
        os.replace(tmp, ENGINE_CONFIG_PATH)
        try:
            os.chmod(ENGINE_CONFIG_PATH, 0o600)
        except OSError:
            pass
        return True
    except OSError as e:
        log_console("ENGINE", f"Could not persist engine settings: {e}")
        return False

_load_saved_engine_config()
for _prov in list(ENGINE_CONFIG["models"]):
    _mdl = str(ENGINE_CONFIG["models"].get(_prov) or "")
    _repl = deprecated_model_replacement(_prov, _mdl)
    if _repl:
        _ENGINE_MIGRATION_NOTES.append(
            f"Deprecated model {_mdl} in the {_prov} slot was removed "
            f"and replaced with {_repl} "
            f"(vendor deprecation, checked 2026-12-30).")
        ENGINE_CONFIG["models"][_prov] = _repl
ENGINE_CONFIG["model"] = ENGINE_CONFIG["models"].get(
    ENGINE_CONFIG["provider"], ENGINE_CONFIG["model"])
_sync_active_temperature()

CONSOLE_LOGS = []
CHAT_HISTORY = []
PENDING_APPROVALS = {}
RUNNING_APPS = {}
BACKEND_STATES = {}  # app name -> {phase, port, exit_code, ...} per app

# ---------------------------------------------------------------------------
# CHAT SESSIONS (fifth batch, ported from the hosted preview)
# ---------------------------------------------------------------------------
# Sessions are saved separately per mode (general / image / video / audio):
# each session has a mode, the list shows only the current mode's sessions,
# and a send is always resolved server-side to a session of the message's
# own mode -- a session_id from another mode is never written into. Sessions
# persist in data/chat_sessions.json so they survive a server restart.
# "push all update to repo include workspace" -- Hoang, 2026-12-06 22:13 EST.
CHAT_SESSION_MODES = ("general", "image", "video", "audio", "story")  # Director shares "general": one combined chat
CHAT_SESSIONS_FILE = "data/chat_sessions.json"
CHAT_SESSIONS = {}  # id -> session dict
CHAT_SESSIONS_LOCK = threading.Lock()
# Preview-export files wrap sessions as {"sessions": [...],
# "unassigned_messages": [...]}; keep any unassigned messages so a
# save never silently drops them.
CHAT_UNASSIGNED_MESSAGES = []


def _mode_for_media_mode(media_mode: str) -> str:
    m = (media_mode or "auto").lower()
    return {"image": "image", "video": "video", "audio": "audio", "story": "story"}.get(m, "general")  # director -> general (combined)


def _sessions_path() -> str:
    return safe_path(CHAT_SESSIONS_FILE)


def _save_chat_sessions_locked():
    try:
        full = _sessions_path()
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = full + ".tmp"
        payload = list(CHAT_SESSIONS.values())
        if CHAT_UNASSIGNED_MESSAGES:
            payload = {"sessions": payload,
                       "unassigned_messages": CHAT_UNASSIGNED_MESSAGES}
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, full)
    except Exception as e:
        log_console("CHAT", f"Could not save chat sessions: {e}")


def _split_mixed_session(sess: dict) -> list:
    """Split one session whose messages span several modes into pure
    per-mode sessions (by each message's media_mode). Used on load for
    mixed history created before per-mode sessions existed."""
    groups = {}
    order = []
    for m in sess.get("messages", []):
        mode = _mode_for_media_mode(m.get("media_mode") or "auto")
        if mode not in groups:
            groups[mode] = []
            order.append(mode)
        groups[mode].append(m)
    if len(order) <= 1:
        return [sess]
    out = []
    for mode in order:
        msgs = groups[mode]
        first = next((m for m in msgs if m.get("role") == "user"), None)
        out.append({
            "id": f"{sess['id']}-{mode}",
            "title": (first or {}).get("content", sess.get("title", "New chat"))[:120] or sess.get("title", "New chat"),
            "title_locked": bool(sess.get("title_locked")),
            "folder_id": sess.get("folder_id"),
            "mode": mode,
            "created_at": sess.get("created_at", ""),
            "updated_at": sess.get("updated_at", ""),
            "messages": msgs,
        })
    return out


def _load_chat_sessions():
    try:
        full = _sessions_path()
        if not os.path.isfile(full):
            return
        with open(full, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Accept both shapes: the repo's bare list and the preview
        # export's {"sessions": [...], "unassigned_messages": [...]}
        # (the seeded workspace ships the latter). Rejecting the dict
        # shape silently hid every seeded/imported session — Director
        # included — and the first new submit then overwrote the file
        # with only itself, losing the rest.
        if isinstance(data, dict):
            rows = data.get("sessions")
            unassigned = data.get("unassigned_messages")
        else:
            rows, unassigned = data, []
        if not isinstance(rows, list):
            return
        with CHAT_SESSIONS_LOCK:
            CHAT_SESSIONS.clear()
            CHAT_UNASSIGNED_MESSAGES[:] = (
                unassigned if isinstance(unassigned, list) else [])
            for sess in rows:
                if not isinstance(sess, dict) or not sess.get("id"):
                    continue
                if sess.get("mode") not in CHAT_SESSION_MODES:
                    # Legacy Director sessions merge into the one
                    # combined General + Director chat.
                    sess["mode"] = "general"
                sess.setdefault("title_locked", False)
                sess.setdefault("folder_id", None)
                if not isinstance(sess.get("messages"), list):
                    sess["messages"] = []
                for m in sess.get("messages", []):
                    if not isinstance(m, dict):
                        continue
                    if not m.get("id"):
                        m["id"] = f"msg-{uuid.uuid4().hex[:12]}"
                    # Preview exports call the assistant "agent"; the
                    # repo (history, rendering) expects "assistant".
                    if m.get("role") == "agent":
                        m["role"] = "assistant"
                for part in _split_mixed_session(sess):
                    CHAT_SESSIONS[part["id"]] = part
    except Exception as e:
        log_console("CHAT", f"Could not load chat sessions: {e}")


def _new_chat_session(mode: str, folder_id=None) -> dict:
    now = datetime.now().isoformat(timespec="seconds")
    sess = {"id": f"session-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}",
            "title": "New chat", "title_locked": False, "folder_id": folder_id,
            "mode": mode,
            "created_at": now, "updated_at": now, "messages": []}
    return sess


def create_chat_session(mode: str, folder_id=None, force_new: bool = False,
                        first_message: str = "") -> dict:
    """Create (or reuse) a session in one mode, optionally inside a project
    folder of that same mode. If that mode + folder already has an empty
    session (no messages, not renamed), return that one instead of
    duplicating it — there is never more than one empty new session per
    mode per folder. The new session's section (mode) is recorded at
    creation and never changes.

    force_new + first_message creates a brand-new distinct session
    (never an empty-session reuse) with that first message, which
    lists it and auto-titles it from the message."""
    mode = mode if mode in CHAT_SESSION_MODES else "general"  # director -> general
    if folder_id:
        folder = _get_chat_folder(folder_id)
        if not folder:
            raise ValueError("That project folder no longer exists — pick another folder or create the chat without one.")
        if folder.get("mode", "general") != mode:
            raise ValueError(f"That folder belongs to the {folder.get('mode')} category — a {mode} chat can only go in a {mode} folder.")
    with CHAT_SESSIONS_LOCK:
        for sess in ([] if force_new else
                     sorted(CHAT_SESSIONS.values(), key=lambda x: x.get("updated_at", ""), reverse=True)):
            if (sess.get("mode") == mode and (sess.get("folder_id") or None) == (folder_id or None)
                    and not sess.get("messages") and not sess.get("title_locked")):
                # An empty unlocked session is a blank "New chat", whatever
                # stale auto title is still stored from before it was emptied.
                if sess.get("title") != "New chat":
                    sess["title"] = "New chat"
                    _save_chat_sessions_locked()
                return dict(sess)
        sess = _new_chat_session(mode, folder_id)
        CHAT_SESSIONS[sess["id"]] = sess
        _save_chat_sessions_locked()
        created = dict(sess)
    if force_new and (first_message or "").strip():
        append_session_message(created["id"], {
            "role": "user", "content": first_message.strip(),
            "media_mode": mode})
        return get_chat_session(created["id"]) or created
    return created


def get_chat_session(session_id: str):
    with CHAT_SESSIONS_LOCK:
        sess = CHAT_SESSIONS.get(session_id or "")
        return dict(sess) if sess else None


def resolve_chat_session(mode: str, session_id: str = ""):
    """Resolve the session a send belongs to: the given session only if
    it is in this mode; otherwise the mode's most recent session, or a
    fresh one (reusing an empty one). Never writes into another mode."""
    mode = mode if mode in CHAT_SESSION_MODES else "general"  # director -> general
    if session_id:
        sess = get_chat_session(session_id)
        if sess and sess.get("mode") == mode:
            return sess
    with CHAT_SESSIONS_LOCK:
        mine = [x for x in CHAT_SESSIONS.values() if x.get("mode") == mode]
    if mine:
        return max(mine, key=lambda x: x.get("updated_at", ""))
    return create_chat_session(mode)


def append_session_message(session_id: str, msg: dict):
    with CHAT_SESSIONS_LOCK:
        sess = CHAT_SESSIONS.get(session_id)
        if not sess:
            return
        if not msg.get("id"):
            msg["id"] = f"msg-{uuid.uuid4().hex[:12]}"
        # Auto title: an unlocked session is (re)named from its CURRENT
        # first request. This message is the first request when no earlier
        # user message exists — e.g. a session emptied and reused for a
        # new topic takes the NEW request's title, not the old topic's.
        if msg.get("role") == "user" and msg.get("content") and not sess.get("title_locked") \
                and not (sess.get("title_from_clear")
                         and (sess.get("title") or "").strip()
                         and sess.get("title") != "New chat"):
            if sess.get("title_cleared"):
                # Title was cleared back to 'New chat' + unlocked: the
                # next request auto-titles the session again.
                sess["title"] = _session_title_from(msg["content"])
                sess["title_cleared"] = False
                sess["title_from_clear"] = True
            elif not any(m.get("role") == "user" for m in sess.get("messages", [])):
                sess["title"] = _session_title_from(msg["content"])
        sess.setdefault("messages", []).append(msg)
        sess["updated_at"] = datetime.now().isoformat(timespec="seconds")
        _save_chat_sessions_locked()


def _set_internal_session_title(session_id: str, title: str) -> None:
    """Title a just-created session internally (e.g. YouTube draft
    headline) without posting that title in the thread. Display
    uses the stored title; clearing the session still resets it."""
    clean = _session_title_from(title or "")
    if not session_id or clean == "New chat":
        return
    with CHAT_SESSIONS_LOCK:
        sess = CHAT_SESSIONS.get(session_id)
        if not sess or sess.get("title_locked"):
            return
        if any(m.get("role") == "user" for m in sess.get("messages", [])):
            return
        sess["title"] = clean
        sess["title_from_clear"] = True
        sess["title_cleared"] = False
        _save_chat_sessions_locked()


def session_public(sess: dict) -> dict:
    return {"id": sess["id"], "title": _session_display_title(sess),
            "title_locked": bool(sess.get("title_locked")),
            "folder_id": sess.get("folder_id"),
            "mode": sess.get("mode", "general"),
            "message_count": len(sess.get("messages", [])),
            "created_at": sess.get("created_at", ""),
            "updated_at": sess.get("updated_at", "")}


# --- Profile sheets, story inventory, media-session recording -----------
# Locally created profile sheets register in data/character_sheets.json so
# they are pickable in Video/Story immediately; the audio-profile mapping
# (data/profile_sheet_audio.json, default None) merges into every sheet
# list. Story sources are inventoried from the real workspace data.
def _sheet_mappings() -> dict:
    try:
        with open(safe_path("data/profile_sheet_audio.json"), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def merged_character_sheets() -> list:
    from thirteenth_video import load_character_sheets
    sheets = [dict(x) for x in load_character_sheets(WORKSPACE_DIR)]
    seen = {str(x.get("path") or "") for x in sheets}
    # Sheets created locally before registration existed (or by hand):
    # any profile-sheet image on disk is pickable too.
    img_dir = os.path.join(WORKSPACE_DIR, "data", "images")
    try:
        for fn in sorted(os.listdir(img_dir)):
            rel = f"data/images/{fn}"
            if fn.startswith("profile-sheet") and rel not in seen and \
                    fn.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
                sheets.append({"id": "sheet-" + os.path.splitext(fn)[0],
                               "path": rel, "name": os.path.splitext(fn)[0]})
                seen.add(rel)
    except OSError:
        pass
    mappings = _sheet_mappings()
    profiles = {}
    try:
        profiles = {x.get("id"): x.get("name", "") for x in load_voice_profiles()}
    except Exception:
        pass
    for sh in sheets:
        mapped = None
        for key in (sh.get("id"), sh.get("path")):
            if key is not None and str(key) in mappings:
                mapped = mappings[str(key)]
                break
        if mapped is None:
            mapped = sh.get("audio_profile_id") or None
        sh["audio_profile_id"] = mapped
        sh["audio_profile_name"] = profiles.get(mapped) if mapped else None
        sh["voice_name"] = sh["audio_profile_name"] or sh.get("voice_name") or None
        if not sh.get("id"):
            sh["id"] = sh.get("path") or ""
        if not sh.get("name"):
            sh["name"] = os.path.basename(sh.get("path") or str(sh["id"]))
    return sheets


def register_profile_sheet(rel: str, attrs: dict = None,
                           audio_profile_id: str = "") -> dict:
    """Register a just-created profile sheet + its audio mapping (None
    default). Returns the merged sheet record."""
    sheet_id = "sheet-" + os.path.splitext(os.path.basename(rel))[0]
    path = safe_path("data/character_sheets.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        rows = data.get("character_sheets") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            rows = []
    except Exception:
        rows = []
    rows = [r for r in rows if not (isinstance(r, dict)
            and (r.get("path") == rel or str(r.get("id")) == sheet_id))]
    try:
        _fid = ensure_image_profile_folder()
        with MEDIA_FOLDERS_LOCK:
            MEDIA_ASSIGNMENTS[_media_folder_key("image", "workspace", rel)] = _fid
            _save_media_folders_locked()
    except Exception:
        pass
    rows.append({"id": sheet_id, "path": rel,
                 "name": os.path.splitext(os.path.basename(rel))[0],
                 "profile_attrs": attrs or {},
                 "audio_profile_id": audio_profile_id or None})
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"character_sheets": rows}, f, indent=2)
    os.replace(tmp, path)
    # Mapping file is the shared store the mapping select writes.
    mpath = safe_path("data/profile_sheet_audio.json")
    mappings = _sheet_mappings()
    for key in (sheet_id, rel):
        if audio_profile_id:
            mappings[key] = audio_profile_id
        else:
            mappings.pop(key, None)
    os.makedirs(os.path.dirname(mpath), exist_ok=True)
    tmp = mpath + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(mappings, f, indent=2)
    os.replace(tmp, mpath)
    log_console("MEDIA", f"Profile sheet registered: {rel} "
                f"(audio profile: {audio_profile_id or 'None'})")
    return next((x for x in merged_character_sheets()
                 if x.get("path") == rel), {"id": sheet_id, "path": rel})


def _scan_media(rel_dir: str, exts: tuple, recursive=False) -> list:
    out = []
    base = os.path.join(WORKSPACE_DIR, rel_dir)
    if not os.path.isdir(base):
        return out
    if recursive:
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for fn in sorted(files):
                if fn.lower().endswith(exts):
                    full = os.path.join(root, fn)
                    out.append({"id": rel_of(full), "path": rel_of(full),
                                "name": fn})
    else:
        for fn in sorted(os.listdir(base)):
            if fn.lower().endswith(exts) and os.path.isfile(os.path.join(base, fn)):
                rel = f"{rel_dir}/{fn}"
                out.append({"id": rel, "path": rel, "name": fn})
    return out


def story_source_inventory() -> dict:
    """Real Story sources from workspace data: reference images, profile
    sheets (merged mappings), video clips and video projects (movies)."""
    img_exts = (".png", ".jpg", ".jpeg", ".webp", ".gif")
    refs = [r for r in _scan_media("data/images", img_exts)
            if not r["name"].startswith(("profile-sheet", "last-frame"))]
    refs += _scan_media("data/uploads", img_exts)
    clips = _scan_media("data/videos", (".mp4", ".webm", ".mov", ".m4v"),
                        recursive=True)
    clips = [c for c in clips if "/previews/" not in c["path"]]
    projects = []
    try:
        with open(safe_path("data/movies.json"), encoding="utf-8") as f:
            mdata = json.load(f)
        rows = mdata.get("movies") if isinstance(mdata, dict) else mdata
        for mv in rows or []:
            if not isinstance(mv, dict) or not mv.get("id"):
                continue
            mclips = mv.get("clips") or mv.get("movie_clips") or []
            projects.append({
                "id": str(mv["id"]),
                "name": mv.get("title") or mv.get("name") or str(mv["id"]),
                "clip_count": len(mclips),
                "clips": [{"path": c.get("path") if isinstance(c, dict) else c,
                           "name": (c.get("name") if isinstance(c, dict) else None)
                           or os.path.basename(str(c.get("path") if isinstance(c, dict) else c))}
                          for c in mclips if (c.get("path") if isinstance(c, dict) else c)],
                "video_path": mv.get("video_path") or "",
            })
    except Exception:
        pass
    return {"reference_images": refs,
            "profile_sheets": merged_character_sheets(),
            "video_clips": clips, "video_projects": projects}


def resolve_media_session(mode: str, session_id: str = "",
                          folder_id: str = "", fresh: bool = False) -> dict:
    """Session for an Audio/Story creation: the given session when it is
    in this mode; a fresh one on first submit (folder pending applied);
    an unknown/stale id creates a new session instead of 404ing the
    follow-up. Never writes into another mode."""
    mode = mode if mode in CHAT_SESSION_MODES else "general"  # director -> general
    if session_id:
        sess = get_chat_session(session_id)
        if sess and sess.get("mode") == mode:
            return sess
    try:
        return create_chat_session(mode, folder_id or None)
    except ValueError:
        return create_chat_session(mode)


def record_media_session(mode: str, session_id: str = "", folder_id: str = "",
                         fresh: bool = False, user_text: str = "",
                         assistant_text: str = "", media_path: str = "",
                         extra: dict = None) -> str:
    """Persist an Audio/Story creation into its chat session (created on
    first submit) so it appears in that mode's session/folder list."""
    sess = resolve_media_session(mode, session_id, folder_id, fresh)
    sid = sess["id"]
    if user_text:
        append_session_message(sid, {"role": "user", "content": user_text,
                                     "media_mode": mode})
    msg = {"role": "assistant", "content": assistant_text or "",
           "media_mode": mode, "media_path": media_path or ""}
    if extra:
        msg.update(extra)
    append_session_message(sid, msg)
    return sid


def _session_title_from(text: str) -> str:
    """Auto title for a session: the task the user asked for — its first
    user message, whitespace collapsed, at most 60 chars (preview rule)."""
    clean = re.sub(r"\s+", " ", (text or "")).strip()
    if not clean:
        return "New chat"
    return clean if len(clean) <= 60 else clean[:57] + "…"


def _session_display_title(sess: dict) -> str:
    """The name a session shows in the list. A title the user explicitly
    set with rename (title_locked) is kept exactly. Any other title is
    always derived from the session's CURRENT first request, so a session
    emptied and reused for a new topic shows the new topic, never the old
    one; an empty unlocked session shows 'New chat'."""
    if sess.get("title_locked") and (sess.get("title") or "").strip():
        return sess["title"]
    if sess.get("title_cleared"):
        # Clearing the title resets it to 'New chat' (unlocked) until
        # the next request auto-titles it again.
        return "New chat"
    if sess.get("title_from_clear") and (sess.get("title") or "").strip():
        # Auto title taken from the first request after a clear; the
        # older first request must not override it.
        return sess["title"]
    for m in sess.get("messages", []):
        if m.get("role") == "user" and (m.get("content") or "").strip():
            return _session_title_from(m["content"])
    return "New chat"


# ---------------------------------------------------------------------------
# FILE TIMESTAMPS (tenth batch, ported from the hosted preview)
# ---------------------------------------------------------------------------
# Every file carries a timestamp attribute: its real last-modified time
# as ISO, plus a human-readable display of the same instant, plus
# created_at. Backfilled from the stored mtime — never "now" at display
# time. Rename/move keep the exact original timestamp (os.rename keeps
# mtime); new, edited, saved and uploaded files get the current time
# naturally, because writing updates mtime. Files with no timestamp
# show an honest "— unknown".
def fmt_timestamp_display(dt) -> str:
    """Human-readable timestamp, e.g. '12 Dec 2026, 14:32' (preview rule:
    day without a leading zero)."""
    try:
        return f"{dt.day} {dt.strftime('%b %Y, %H:%M')}"
    except Exception:
        return "— unknown"


def file_timestamp_info(full: str) -> dict:
    """Timestamp attribute for one file on disk: ISO timestamp (real
    last-modified time), its display form, and created_at. '— unknown'
    when the file has no stat-able time."""
    try:
        st = os.stat(full)
        mtime = datetime.fromtimestamp(st.st_mtime)
        ctime = datetime.fromtimestamp(st.st_ctime)
        return {"timestamp": mtime.isoformat(timespec="seconds"),
                "timestamp_display": fmt_timestamp_display(mtime),
                "created_at": ctime.isoformat(timespec="seconds"),
                "mtime": int(st.st_mtime)}
    except OSError:
        return {"timestamp": None, "timestamp_display": "— unknown",
                "created_at": None, "mtime": None}


# ---------------------------------------------------------------------------
# CHAT PROJECT FOLDERS (tenth batch, ported from the hosted preview)
# ---------------------------------------------------------------------------
# Each Chat category (general / image / video / audio) has its OWN folders.
# A session optionally belongs to one folder of its own mode (folder_id);
# sessions with no folder are unfiled ("No folder"). Folders persist in
# data/chat_project_folders.json.
CHAT_FOLDERS_FILE = "data/chat_project_folders.json"
CHAT_FOLDERS = []  # [{id, name, mode, created_at, updated_at}]
CHAT_FOLDERS_LOCK = threading.Lock()


def _chat_folders_path() -> str:
    return safe_path(CHAT_FOLDERS_FILE)


def _save_chat_folders_locked():
    try:
        full = _chat_folders_path()
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = full + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(CHAT_FOLDERS, f, indent=2)
        os.replace(tmp, full)
    except Exception as e:
        log_console("CHAT", f"Could not save chat project folders: {e}")


def _load_chat_folders():
    try:
        full = _chat_folders_path()
        if not os.path.isfile(full):
            return
        with open(full, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Bare list (repo) or {"folders": [...]} (preview export/seed).
        rows = data.get("folders") if isinstance(data, dict) else data
        if isinstance(rows, list):
            with CHAT_FOLDERS_LOCK:
                CHAT_FOLDERS.clear()
                for row in rows:
                    if isinstance(row, dict) and row.get("id") and row.get("name"):
                        CHAT_FOLDERS.append(row)
    except Exception as e:
        log_console("CHAT", f"Could not load chat project folders: {e}")


def _get_chat_folder(folder_id: str):
    if not folder_id:
        return None
    with CHAT_FOLDERS_LOCK:
        for f in CHAT_FOLDERS:
            if f.get("id") == folder_id:
                return dict(f)
    return None


def _chat_folder_public(folder: dict, session_count: int = 0) -> dict:
    return {"id": folder["id"], "name": folder.get("name", ""),
            "mode": folder.get("mode", "general"),
            "created_at": folder.get("created_at", ""),
            "updated_at": folder.get("updated_at", ""),
            "session_count": session_count}


# ---------------------------------------------------------------------------
# FILES MEDIA PROJECT FOLDERS (tenth batch, ported from the hosted preview)
# ---------------------------------------------------------------------------
# Each Files media directory (Images / Videos / Audio) has its OWN folders.
# A file (generated media, workspace media, or a voice-profile recording)
# optionally belongs to one folder of its own kind; files with no folder
# are "No folder". Organising a workspace file never moves it on disk —
# only the assignment changes. Persisted in
# data/media_project_folders.json (folders + assignments).
MEDIA_FOLDERS_FILE = "data/media_project_folders.json"
MEDIA_FOLDERS = []       # [{id, name, kind, created_at, updated_at}]
MEDIA_ASSIGNMENTS = {}   # "kind:item_type:item_id" -> folder_id
MEDIA_FOLDERS_LOCK = threading.Lock()
MEDIA_KINDS = ("image", "video", "audio")


def _media_folders_path() -> str:
    return safe_path(MEDIA_FOLDERS_FILE)


def _save_media_folders_locked():
    try:
        full = _media_folders_path()
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = full + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"folders": MEDIA_FOLDERS, "assignments": MEDIA_ASSIGNMENTS}, f, indent=2)
        os.replace(tmp, full)
    except Exception as e:
        log_console("FILES", f"Could not save media project folders: {e}")


def _load_media_folders():
    try:
        full = _media_folders_path()
        if not os.path.isfile(full):
            return
        with open(full, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return
        with MEDIA_FOLDERS_LOCK:
            MEDIA_FOLDERS.clear()
            MEDIA_ASSIGNMENTS.clear()
            for row in data.get("folders", []) or []:
                if isinstance(row, dict) and row.get("id") and row.get("name"):
                    MEDIA_FOLDERS.append(row)
            for k, v in (data.get("assignments", {}) or {}).items():
                if isinstance(k, str) and isinstance(v, str):
                    MEDIA_ASSIGNMENTS[k] = v
    except Exception as e:
        log_console("FILES", f"Could not load media project folders: {e}")


def _get_media_folder(folder_id: str):
    if not folder_id:
        return None
    with MEDIA_FOLDERS_LOCK:
        for f in MEDIA_FOLDERS:
            if f.get("id") == folder_id:
                return dict(f)
    return None


def _media_folder_key(kind: str, item_type: str, item_id: str) -> str:
    return f"{kind}:{item_type}:{item_id}"


def media_kind_for_path(path: str):
    """Which media directory a workspace path belongs to, or None."""
    p = (path or "").lower()
    if p.endswith(IMAGE_EXTS):
        return "image"
    if p.endswith(VIDEO_EXTS):
        return "video"
    if p.endswith(AUDIO_EXTS):
        return "audio"
    return None


def _media_folder_id_for(kind: str, item_type: str, item_id: str):
    with MEDIA_FOLDERS_LOCK:
        return MEDIA_ASSIGNMENTS.get(_media_folder_key(kind, item_type, item_id))


def ensure_image_profile_folder() -> str:
    """The ONE Files -> Images folder whose sheets Video's picker offers.
    Adopts an existing user folder named like a profile/character-sheet
    folder (e.g. "Character Sheets"); otherwise creates it and files
    existing registered sheets into it once, so nothing disappears."""
    with MEDIA_FOLDERS_LOCK:
        for f in MEDIA_FOLDERS:
            if f.get("kind") == "image" and f.get("is_image_profile_folder"):
                return f["id"]
        for f in MEDIA_FOLDERS:
            if f.get("kind") == "image" and re.search(
                    r"profile|character.?sheet", f.get("name", ""), re.I):
                f["is_image_profile_folder"] = 1
                _save_media_folders_locked()
                return f["id"]
        fid = "image-profile-folder"
        MEDIA_FOLDERS.append({"id": fid, "name": "Character Sheets",
                              "kind": "image", "is_image_profile_folder": 1})
        try:
            for sh in merged_character_sheets():
                if sh.get("path"):
                    MEDIA_ASSIGNMENTS[_media_folder_key(
                        "image", "workspace", sh["path"])] = fid
        except Exception:
            pass
        _save_media_folders_locked()
        return fid


VOICE_PROFILE_FOLDER_ID = "voice-profile-folder"
VOICE_PROFILE_FOLDER_NAME = "Voice Profile"  # UI prefixes the folder emoji


def ensure_voice_profile_folder() -> str:
    """The ONE pinned Files -> Audio folder voice profiles/styles live in.
    Adopts an existing audio folder already named Voice Profile;
    otherwise creates the pinned folder (never renames/deletes it)."""
    with MEDIA_FOLDERS_LOCK:
        for f in MEDIA_FOLDERS:
            if f.get("id") == VOICE_PROFILE_FOLDER_ID:
                f["kind"] = "audio"
                f["pinned"] = True
                return f["id"]
        for f in MEDIA_FOLDERS:
            if f.get("kind") == "audio" and re.fullmatch(
                    r"(?:\U0001F4C1\s*)?voice profile",
                    (f.get("name") or "").strip(), re.I):
                f["pinned"] = True
                f["is_voice_profile_folder"] = 1
                _save_media_folders_locked()
                return f["id"]
        MEDIA_FOLDERS.append({"id": VOICE_PROFILE_FOLDER_ID,
                              "name": VOICE_PROFILE_FOLDER_NAME,
                              "kind": "audio", "pinned": True,
                              "is_voice_profile_folder": 1})
        _save_media_folders_locked()
        return VOICE_PROFILE_FOLDER_ID


def assign_voice_profile_folder(profile_id: str,
                                only_if_unfiled: bool = False) -> str:
    """File a voice profile/style in the pinned Voice Profile folder.
    With only_if_unfiled, a profile the user filed in another Audio
    folder stays exactly where they put it."""
    fid = ensure_voice_profile_folder()
    if not profile_id:
        return fid
    with MEDIA_FOLDERS_LOCK:
        key = _media_folder_key("audio", "voice_profile", profile_id)
        if only_if_unfiled and MEDIA_ASSIGNMENTS.get(key):
            return MEDIA_ASSIGNMENTS[key]
        MEDIA_ASSIGNMENTS[key] = fid
        _save_media_folders_locked()
    return fid


def gather_unfiled_voice_profiles(profiles=None) -> str:
    """Gather existing unfiled voice profiles/styles into the pinned
    Voice Profile folder on list load; user-filed items elsewhere are
    never moved."""
    fid = ensure_voice_profile_folder()
    if profiles is None:
        profiles = load_voice_profiles()
    with MEDIA_FOLDERS_LOCK:
        changed = False
        for prof in profiles:
            pid = prof.get("id") if isinstance(prof, dict) else None
            if pid and not MEDIA_ASSIGNMENTS.get(
                    _media_folder_key("audio", "voice_profile", pid)):
                MEDIA_ASSIGNMENTS[_media_folder_key(
                    "audio", "voice_profile", pid)] = fid
                changed = True
        if changed:
            _save_media_folders_locked()
    return fid


def unmap_voice_profile_from_sheets(profile_id: str) -> list:
    """Deleting a voice profile/style unmaps every profile sheet using
    it (back to None). Returns the sheet keys unmapped."""
    mpath = safe_path("data/profile_sheet_audio.json")
    try:
        with open(mpath, encoding="utf-8") as f:
            mappings = json.load(f)
        if not isinstance(mappings, dict):
            mappings = {}
    except Exception:
        return []
    hits = [k for k, v in mappings.items() if v == profile_id]
    if hits:
        for k in hits:
            mappings.pop(k, None)
        os.makedirs(os.path.dirname(mpath), exist_ok=True)
        tmp = mpath + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(mappings, f, indent=2)
        os.replace(tmp, mpath)
        log_console("AUDIO", f"Unmapped {len(hits)} profile sheet(s) from "
                             f"deleted voice profile {profile_id}")
    return hits


def profile_folder_character_sheets() -> list:
    """Sheets Video may offer/use: only those filed in the profile
    folder. Moving a sheet in/out in Files -> Images curates this."""
    fid = ensure_image_profile_folder()
    out = []
    for sh in merged_character_sheets():
        if sh.get("path") and _media_folder_id_for(
                "image", "workspace", sh["path"]) == fid:
            sh = dict(sh); sh["in_profile_folder"] = True
            out.append(sh)
    return out


# ---------------------------------------------------------------------------
# FOLDER MOVIES (tenth batch, ported from the hosted preview)
# ---------------------------------------------------------------------------
# A movie joins the playable videos of ONE Videos project folder, in the
# user's order, each trimmed to the user's chosen play length, into one
# playable movie (ffmpeg, 1280x720 H.264/AAC) that appears in the same
# folder with a MOVIE badge. Persisted in data/movies.json; the movie_spec
# (same selection/order/lengths) is kept so a failed join can be retried.
MOVIES_FILE = "data/movies.json"
MOVIES = []  # [{id, folder_id, folder_name, title, clips, status, video_path, error, total_sec, created_at, updated_at}]
MOVIES_LOCK = threading.Lock()


def _movies_path() -> str:
    return safe_path(MOVIES_FILE)


def _save_movies_locked():
    try:
        full = _movies_path()
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = full + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(MOVIES, f, indent=2)
        os.replace(tmp, full)
    except Exception as e:
        log_console("MEDIA", f"Could not save movies: {e}")


def _load_movies():
    try:
        full = _movies_path()
        if not os.path.isfile(full):
            return
        with open(full, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            with MOVIES_LOCK:
                MOVIES.clear()
                for row in data:
                    if isinstance(row, dict) and row.get("id"):
                        MOVIES.append(row)
    except Exception as e:
        log_console("MEDIA", f"Could not load movies: {e}")


# ---------------------------------------------------------------------------
# SESSION ARTIFACT CLEANUP (tenth batch, ported from the hosted preview)
# ---------------------------------------------------------------------------
# When messages are permanently removed (session delete / chat clear),
# their stored files go with them — preview frames, actual videos, saved
# last frames, clips, uploads and reference images — EXCEPT any file a
# surviving message (or a voice profile) still references.
def _message_file_refs(msg: dict) -> set:
    refs = set()
    for key in ("media_path", "video_path", "last_frame_path",
                "narration_audio_path"):
        p = (msg.get(key) or "").strip()
        if p:
            refs.add(p)
    for r in msg.get("ref_images") or []:
        p = (r.get("path") or "").strip() if isinstance(r, dict) else ""
        if p:
            refs.add(p)
    for seg in msg.get("narration_segments") or []:
        p = (seg.get("path") or "").strip() if isinstance(seg, dict) else ""
        if p:
            refs.add(p)
    for a in msg.get("attachments") or []:
        p = (a.get("path") or "").strip() if isinstance(a, dict) else ""
        if p:
            refs.add(p)
    return refs


def _referenced_file_paths() -> set:
    """Every file path any surviving chat message or voice profile points at."""
    refs = set()
    with CHAT_SESSIONS_LOCK:
        for sess in CHAT_SESSIONS.values():
            for m in sess.get("messages", []):
                refs |= _message_file_refs(m)
    try:
        for p in load_voice_profiles():
            if p.get("recording_path"):
                refs.add(p["recording_path"])
    except Exception:
        pass
    return refs


def _delete_unreferenced_files(candidate_paths) -> int:
    """Delete candidate files that no surviving message/profile references.
    Only files inside the workspace are ever removed. Returns the count
    actually deleted."""
    candidates = {p for p in (candidate_paths or []) if p}
    if not candidates:
        return 0
    still_used = _referenced_file_paths()
    removed = 0
    for rel in sorted(candidates):
        if rel in still_used:
            continue
        try:
            full = safe_path(rel)
        except ValueError:
            continue
        try:
            if os.path.isfile(full):
                os.remove(full)
                removed += 1
                # A video's .meta.json sidecar goes with it.
                try:
                    sidecar = full + ".meta.json"
                    if os.path.isfile(sidecar):
                        os.remove(sidecar)
                except OSError:
                    pass
        except OSError:
            pass
    return removed


# ---------------------------------------------------------------------------
# LIVE NEWS / WEB ACCESS (fifth batch, ported from the hosted preview)
# ---------------------------------------------------------------------------
# Headlines come from live RSS feeds at request time; topic/web searches are
# grounded in live results; a pasted URL is fetched and read. Nothing is
# invented: a failed fetch returns an honest error with no headlines.
NEWS_FEEDS = [
    ("Google News", "https://news.google.com/rss?hl=en-US&gl=US&ceid=US:en"),
    ("BBC News", "https://feeds.bbci.co.uk/news/rss.xml"),
    ("NPR", "https://feeds.npr.org/1001/rss.xml"),
    ("The Guardian", "https://www.theguardian.com/world/rss"),
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
]
# Category feeds: a second, independent publisher for category asks, so
# "tech news" is not hostage to one search endpoint.
_NEWS_CATEGORY_FEEDS = {
    "technology": [("BBC Technology", "https://feeds.bbci.co.uk/news/technology/rss.xml"),
                   ("NPR Technology", "https://feeds.npr.org/1019/rss.xml")],
    "world": [("BBC World", "https://feeds.bbci.co.uk/news/world/rss.xml"),
              ("NPR World", "https://feeds.npr.org/1004/rss.xml")],
    "business": [("BBC Business", "https://feeds.bbci.co.uk/news/business/rss.xml")],
    "finance": [("BBC Business", "https://feeds.bbci.co.uk/news/business/rss.xml")],
    "sports": [("BBC Sport", "https://feeds.bbci.co.uk/sport/rss.xml")],
    "science": [("BBC Science", "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml")],
    "health": [("BBC Health", "https://feeds.bbci.co.uk/news/health/rss.xml")],
    "politics": [("BBC Politics", "https://feeds.bbci.co.uk/news/politics/rss.xml")],
    "entertainment": [("BBC Entertainment", "https://feeds.bbci.co.uk/news/entertainment_and_arts/rss.xml")],
}
_NEWS_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36")
_NEWS_CACHE = {}  # topic-key -> {"at": iso, "items": [...]}


def _live_http_get(url: str, timeout: float = 10.0):
    """GET a public URL for live news / URL fetches.

    Robust to the two environment traps that killed every fetch on
    localhost: a proxy variable copied from the host (e.g. a
    127.0.0.1 proxy that does not exist inside Docker) and an
    SSL_CERT_FILE pointing at a host path that is not in the
    container. A missing CA file is ignored, and if the configured
    proxy fails the request is retried direct once. Browser-like
    headers: several news endpoints 403/empty-answer a bare
    library User-Agent.
    """
    proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or \
        os.environ.get("http_proxy") or os.environ.get("HTTP_PROXY")
    ca = (os.environ.get("SSL_CERT_FILE") or "").strip()
    verify = ca if ca and os.path.isfile(ca) else True
    headers = {"User-Agent": _NEWS_UA,
               "Accept": "application/rss+xml, application/atom+xml, "
                         "application/xml, text/xml, */*;q=0.8",
               "Accept-Language": "en-US,en;q=0.9"}
    try:
        return httpx.get(url, timeout=timeout, headers=headers,
                         follow_redirects=True, trust_env=False,
                         proxy=proxy or None, verify=verify)
    except Exception:
        if not proxy:
            raise
        # Configured proxy unreachable (common: host proxy copied into
        # Docker via .env) -- one direct attempt before giving up.
        return httpx.get(url, timeout=timeout, headers=headers,
                         follow_redirects=True, trust_env=False,
                         proxy=None, verify=verify)


def _rss_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _parse_rss(xml_text: str, source: str, limit: int = 10) -> list:
    """Parse RSS <item> and Atom <entry> feeds, namespaced or not.

    Tolerates a BOM, leading junk before the XML declaration, and
    trailing junk after </rss>/</feed> (Bing sometimes appends an
    HTML page), all of which made ElementTree return zero items.
    """
    items = []
    text = (xml_text or "").lstrip("\ufeff \t\r\n")
    start = text.find("<?xml")
    if start < 0:
        start = min([i for i in (text.find("<rss"), text.find("<feed"))
                     if i >= 0], default=-1)
    if start > 0:
        text = text[start:]
    for closer in ("</rss>", "</feed>"):
        end = text.rfind(closer)
        if end >= 0:
            text = text[:end + len(closer)]
            break
    try:
        root = ET.fromstring(text)
    except Exception:
        return items
    for node in root.iter():
        if _rss_local(node.tag) not in ("item", "entry"):
            continue
        fields = {}
        for child in node:
            name = _rss_local(child.tag)
            if name == "link" and not (child.text or "").strip():
                fields[name] = (child.get("href") or "").strip()
            elif name not in fields:
                fields[name] = (child.text or "").strip()
        title = fields.get("title", "")
        link = fields.get("link", "")
        pub = fields.get("pubdate") or fields.get("published") or \
            fields.get("updated") or fields.get("date") or ""
        desc = fields.get("description") or fields.get("summary") or ""
        if desc:
            desc = html.unescape(re.sub(r"<[^>]+>", " ", desc))
            desc = re.sub(r"\s+", " ", desc).strip()
            if desc.lower() in title.lower() or len(desc) < 25:
                desc = ""
            elif len(desc) > 220:
                desc = desc[:217].rstrip() + "…"
        if title and link:
            items.append({"title": title, "link": link, "source": source,
                          "published": pub, "summary": desc})
        if len(items) >= limit:
            break
    return items


def _news_cache_path():
    return os.path.join(
        _derive_dir("AGENTBENCH_STATE_DIR", ".agentbench"),
        "news_cache.json")


def _news_cache_load():
    if _NEWS_CACHE:
        return _NEWS_CACHE
    try:
        with open(_news_cache_path(), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            _NEWS_CACHE.update(data)
    except Exception:
        pass
    return _NEWS_CACHE


def _news_cache_save(key, items):
    _news_cache_load()[key] = {
        "at": datetime.now().isoformat(timespec="seconds"),
        "items": items}
    try:
        os.makedirs(os.path.dirname(_news_cache_path()), exist_ok=True)
        with open(_news_cache_path(), "w", encoding="utf-8") as f:
            json.dump(_NEWS_CACHE, f)
    except Exception:
        pass  # cache is best-effort; live results already returned


def _fetch_feed(source, url, limit):
    """One feed, retried once on transient failure. Returns
    (items, error-or-None); error names status/size/content-type so
    Console shows WHY a source returned nothing."""
    last = ""
    for attempt in range(2):
        try:
            r = _live_http_get(url, timeout=10.0)
            if r.status_code >= 400:
                last = (f"{source}: HTTP {r.status_code}, "
                        f"{len(r.content)} bytes, "
                        f"{r.headers.get('content-type', '?')}")
                if r.status_code in (429, 500, 502, 503, 504) \
                        and attempt == 0:
                    time.sleep(0.8)
                    continue
                return [], last
            items = _parse_rss(r.text, source, limit=limit)
            if items:
                return items, None
            last = (f"{source}: HTTP {r.status_code}, "
                    f"{len(r.content)} bytes, "
                    f"{r.headers.get('content-type', '?')}, 0 items parsed")
            return [], last
        except Exception as e:
            last = f"{source}: {type(e).__name__}: {e}"
            if attempt == 0:
                time.sleep(0.8)
    return [], last


def _fetch_ddgs_news(query, limit):
    """DuckDuckGo news search as an independent source."""
    try:
        results = DDGS().news(query, max_results=limit) or []
    except Exception as e:
        return [], f"DuckDuckGo News: {type(e).__name__}: {e}"
    items = []
    for r in results:
        title = str(r.get("title") or "").strip()
        link = str(r.get("url") or "").strip()
        if title and link:
            items.append({"title": title, "link": link,
                          "source": str(r.get("source") or "DuckDuckGo News"),
                          "published": str(r.get("date") or ""),
                          "summary": str(r.get("body") or "")[:220]})
    if items:
        return items, None
    return [], "DuckDuckGo News: 0 results"


def fetch_live_news(topic: str = "", limit: int = 10) -> dict:
    """Fetch live headlines from several independent sources.

    Topic asks previously depended on ONE Google News search RSS
    request: if that single fetch was blocked, rate-limited or
    unparsable, the reply was "didn't return results" even though
    other publishers were reachable. Now: Google search, Bing
    search, category publisher feeds, DuckDuckGo news, then (for a
    topic, labelled) top headlines; top-stories asks walk Google,
    BBC, NPR, Guardian, Al Jazeera, DuckDuckGo. Sources are tried
    until enough headlines are collected, deduped by title/link.
    If every live source fails, the last good fetch for that topic
    is returned labelled stale -- never invented headlines.
    """
    topic = (topic or "").strip()
    limit = max(1, int(limit or 10))
    want = min(limit, 5)  # keep trying sources until at least this many
    plan = []  # (kind, source, url-or-query)
    if topic:
        q = httpx.QueryParams({"q": topic, "hl": "en-US", "gl": "US",
                               "ceid": "US:en"})
        plan.append(("rss", "Google News",
                     f"https://news.google.com/rss/search?{q}"))
        bq = httpx.QueryParams({"q": topic, "format": "rss"})
        plan.append(("rss", "Bing News",
                     f"https://www.bing.com/news/search?{bq}"))
        for src, url in _NEWS_CATEGORY_FEEDS.get(topic.lower(), []):
            plan.append(("rss", src, url))
        plan.append(("ddgs", "DuckDuckGo News", f"{topic} news"))
    else:
        for src, url in NEWS_FEEDS:
            plan.append(("rss", src, url))
        plan.append(("ddgs", "DuckDuckGo News", "top headlines today"))
    items, errors, seen = [], [], set()

    def _add(new_items):
        for it in new_items:
            key = re.sub(r"\W+", " ", it["title"].lower()).strip()
            if key and key not in seen:
                seen.add(key)
                items.append(it)

    for kind, source, target in plan:
        if len(items) >= limit or (items and len(items) >= want
                                   and source != plan[0][1]):
            # Enough from earlier sources; still record nothing.
            if len(items) >= want:
                break
        if kind == "ddgs":
            got, err = _fetch_ddgs_news(target, limit)
        else:
            got, err = _fetch_feed(source, target, limit)
        if got:
            _add(got)
        if err:
            errors.append(err)
    fallback = False
    broadened = ""
    if topic and not items:
        # Empty feed retries a broadened topic: drop qualifiers to
        # the first few content words ("Iran oil prices markets
        # reacting" -> "Iran oil prices").
        words = [w for w in re.findall(r"[A-Za-z0-9]+", topic)
                 if w.lower() not in ("the", "and", "about", "regarding",
                                      "situation", "latest", "today")]
        broadened = " ".join(words[:3])
        if broadened and broadened.lower() != topic.lower():
            # Direct source walk for the broadened topic (no recursion
            # into another broaden/fallback round).
            bq = httpx.QueryParams({"q": broadened, "hl": "en-US",
                                    "gl": "US", "ceid": "US:en"})
            for kind, source, target in [
                    ("rss", "Google News",
                     f"https://news.google.com/rss/search?{bq}"),
                    ("ddgs", "DuckDuckGo News", f"{broadened} news")]:
                got, err = (_fetch_ddgs_news(target, limit)
                            if kind == "ddgs"
                            else _fetch_feed(source, target, limit))
                if got:
                    _add(got)
                if err:
                    errors.append(err)
                if len(items) >= want:
                    break
            if items:
                _news_cache_save(topic.lower(), items[:limit])
                return {"items": items[:limit], "errors": errors,
                        "stale": False, "fallback": False,
                        "broadened": broadened, "cached_at": ""}
    if topic and not items:
        # Labelled last resort: general top headlines beat an empty
        # error, but the caller must say they are not topic results.
        top = fetch_live_news(topic="", limit=limit)
        if top["items"]:
            items, fallback = top["items"], True
            errors.extend(top["errors"])
            if top.get("stale"):
                return {"items": items[:limit], "errors": errors,
                        "stale": True, "fallback": True,
                        "cached_at": top.get("cached_at", "")}
    if items and not fallback:
        _news_cache_save(topic.lower() or "__top__", items[:limit])
        return {"items": items[:limit], "errors": errors,
                "stale": False, "fallback": False, "cached_at": ""}
    if fallback:
        return {"items": items[:limit], "errors": errors,
                "stale": False, "fallback": True, "cached_at": ""}
    cached = _news_cache_load().get(topic.lower() or "__top__") or {}
    if cached.get("items"):
        return {"items": cached["items"][:limit], "errors": errors,
                "stale": True, "fallback": False,
                "cached_at": cached.get("at", "")}
    return {"items": [], "errors": errors, "stale": False,
            "fallback": False, "cached_at": ""}

def fetch_url_text(url: str) -> dict:
    """Fetch a pasted public URL and return its title + readable text.
    Private addresses are refused."""
    from urllib.parse import urlparse
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return {"error": f"Could not parse URL: {url}"}
    if host in ("localhost",) or host.startswith(("127.", "10.", "192.168.")) or host.startswith("172."):
        return {"error": "That URL points to a private address and cannot be fetched."}
    try:
        r = _live_http_get(url, timeout=10.0)
        r.raise_for_status()
        html = r.text
        title = ""
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
        if m:
            title = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.I | re.S)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        return {"title": title, "url": url, "text": text[:8000]}
    except Exception as e:
        return {"error": f"Could not fetch that URL: {e}"}


# Broad live-news intent: "breaking news" was the only phrasing that
# rendered results because the old gate matched only breaking/latest
# ... news, headlines, top N and "today's news" -- "world news",
# "tech news", "news about AI" and "what's happening in Vietnam"
# fell through to the model with no live fetch. Any news/headlines/
# top-stories/current-events ask, and "what's happening ..." asks,
# now fetch live RSS. Definitional questions ("what is news?") and
# Director-type requests (checked by the caller first) never fetch.
HEADLINE_RE = re.compile(
    r"\b(news|headlines?|top\s+stories|current\s+events|breaking)\b"
    r"|\bwhat(?:'s|\s+is)\s+(?:happening|new|going\s+on)\b"
    r"|\bwhat\s+happened\s+(today|in|at|around)\b"
    r"|\blatest\s+(updates?|developments?|on)\b"
    r"|\bcurrent\s+(situation|developments?)\b"
    r"|\bany\s+(updates?|news)\s+(on|about|from|in)\b", re.I)
# Story follow-ups grounded on the session's last news ask.
_NEWS_FOLLOWUP_RE = re.compile(
    r"^\s*(tell\s+me\s+more|more\s+(details?|info|about\s+(it|that|this))|"
    r"what\s+about\b.+|and\s+then\b.*|why\b.*|how\s+so\b.*|"
    r"go\s+on\b.*|continue\b.*|expand\s+on\b.+|"
    r"what\s+does\s+(that|this|it)\s+mean\b.*)\??\s*$", re.I)
_NEWS_DEFINITION_RE = re.compile(
    r"^\s*(what\s+(is|does)|define|meaning\s+of|explain)\b[^.]{0,40}"
    r"\b(news|headlines?)\b\s*(mean)?\s*\??\s*$", re.I)
_NEWS_CATEGORY_TERMS = {
    "tech": "technology", "technology": "technology",
    "sports": "sports", "sport": "sports",
    "business": "business", "world": "world",
    "local": "local news", "politics": "politics",
    "science": "science", "health": "health",
    "entertainment": "entertainment", "finance": "finance",
}


def _clean_news_topic(topic: str) -> str:
    topic = re.sub(r"\s+", " ", (topic or "")).strip("?.! ,")
    topic = re.sub(r"^(the|a|an)\s+", "", topic, flags=re.I)
    topic = re.sub(r"\s+(today|now|please|right now)$", "", topic, flags=re.I)
    if topic.lower() in ("today", "now", "top headlines", "headlines",
                         "breaking news", "latest news", "news", "stories"):
        return ""
    return _NEWS_CATEGORY_TERMS.get(topic.lower(), topic)


def _news_topic_from_message(message: str) -> str:
    """Topic/category/place a news request asks about, '' = top stories.

    "breaking news about AI" -> "AI"; "tech news" -> "technology";
    "world news" -> "world"; "what's happening in Vietnam" ->
    "Vietnam"; "top stories" / "today's news" -> "".
    """
    text = re.sub(r"\s+", " ", (message or "").strip()).strip("?.! ")
    # Long current-facts asks: "what is the latest on Iran and oil
    # prices, and how are markets reacting today?" -> "Iran and oil
    # prices"; "current situation in Iran regarding oil" -> "Iran oil".
    m = re.search(r"\blatest\s+(?:updates?\s+|developments?\s+)?"
                  r"(?:on|about|regarding)\s+([^,;]+)", text, re.I) or \
        re.search(r"\bany\s+(?:updates?|news)\s+(?:on|about)\s+([^,;]+)",
                  text, re.I)
    if m:
        return _clean_news_topic(re.sub(
            r"\s+(today|now|please)$", "", m.group(1), flags=re.I))
    m = re.search(r"\bcurrent\s+(?:situation|developments?)\s+in\s+"
                  r"([^,;]+?)(?:\s+(?:regarding|about|on)\s+([^,;]+))?$",
                  text, re.I)
    if m:
        return _clean_news_topic(m.group(1) + (" " + m.group(2)
                                               if m.group(2) else ""))
    m = re.search(r"\bwhat(?:'s|\s+is)\s+new\s+(?:in|with|about|on)\s+"
                  r"([^,;]+)", text, re.I)
    if m:
        return _clean_news_topic(m.group(1))
    # "what's happening in/at/around <place>" / "what happened in <place>"
    m = re.search(r"\bwhat(?:'s|\s+is)\s+happening\s+(?:in|at|around)\s+(.+)$",
                  text, re.I) or re.search(
        r"\bwhat\s+happened\s+(?:in|at|around)\s+(.+)$", text, re.I)
    if m:
        return _clean_news_topic(m.group(1))
    if re.search(r"\bwhat(?:'s|\s+is)\s+happening\b", text, re.I):
        return ""
    # "<news/headlines/stories/updates> about|on|for|in <topic>"
    m = re.search(
        r"\b(?:headlines?|breaking news|latest news|today'?s news|news|"
        r"top stories|stories|updates?|developments?)"
        r"\s+(?:about|on|for|regarding|concerning|in|from)\s+(.+)$",
        text, re.I)
    if m:
        return _clean_news_topic(m.group(1))
    # Leading topic/category: "latest AI news", "tech news",
    # "Ukraine headlines", "show me sports news".
    m = re.match(
        r"^(?:show|give|tell|list|get|fetch|find|bring)\s+(?:me\s+)?"
        r"(?:the\s+)?(?:latest\s+|breaking\s+|top\s+\d+\s+)?"
        r"(.+?)\s+(?:headlines?|news|top stories)$", text, re.I) or re.match(
        r"^(?:what(?:'s| is) the\s+)?(?:latest|breaking|top\s+\d+)?\s*"
        r"(.+?)\s+(?:breaking news|latest news|headlines?|news|top stories)$",
        text, re.I)
    if m and not re.search(r"\b(news|headlines?)\b", m.group(1), re.I) \
            and not re.match(r"(show|give|tell|list|get|fetch|what|please|"
                             r"the|today'?s|top|latest|breaking)\b",
                             m.group(1), re.I):
        return _clean_news_topic(m.group(1))
    return ""


def _last_news_topic(session_messages):
    """Topic of the session's last news ask, or None.

    Grounded on the stored news_topic metadata, a 📰 headline
    reply, or a previous user news ask -- so "tell me more" after
    a story fetches more on that story instead of falling through
    to the model with no live results."""
    for m in reversed(session_messages or []):
        if m.get("role") == "assistant" and (
                m.get("news_topic") is not None
                or m.get("route_reason") == "Live headlines from RSS feeds."
                or str(m.get("content") or "").startswith("**📰")):
            return m.get("news_topic") or ""
        if m.get("role") == "user":
            topic = live_news_request("auto", m.get("content") or "")
            if topic is not None:
                return topic
            return None
    return None


def live_news_request(media_mode: str, message: str,
                      session_messages=None):
    """RSS live-news gate for Chat.

    Returns None when the turn must not fetch RSS, else the topic to
    pass to fetch_live_news ('' = top stories). Only the Chat
    Auto-detect / General pills qualify; image/video/audio/story and
    director turns (caller-checked) never trigger a headline fetch.
    Longer current-facts questions and story follow-ups grounded on
    the session's last news ask fetch first too -- previously they
    fell through to the model, which answered with a canned
    "live web fetch didn't return results" sentence despite no
    fetch having run."""
    if (media_mode or "auto").strip().lower() not in ("auto", "general", ""):
        return None
    if _NEWS_DEFINITION_RE.match(message or ""):
        return None
    if HEADLINE_RE.search(message or ""):
        return _news_topic_from_message(message)
    if session_messages and _NEWS_FOLLOWUP_RE.match(message or ""):
        return _last_news_topic(session_messages)
    return None

URL_RE = re.compile(r"https?://\S+")


def translation_target(req):
    """Selected translation target, or None when translation is off.

    Only Auto-detect/General turns translate; media modes never do.
    The locale is derived server-side from the country region
    (COUNTRY_PRIMARY_LOCALE) so a client cannot inject an arbitrary
    instruction through the locale; display names are length-capped
    plain text.
    """
    if not getattr(req, "translate_enabled", False):
        return None
    if (getattr(req, "media_mode", "auto") or "auto").strip().lower() \
            not in ("auto", "general", ""):
        return None
    region = (getattr(req, "translate_country", "") or "").strip().upper()
    locale = COUNTRY_PRIMARY_LOCALE.get(region)
    if not locale:
        return None
    country = re.sub(r"[^\w \-']", "",
                     getattr(req, "translate_country_name", "") or "")[:60].strip()
    language = re.sub(r"[^\w \-']", "",
                      getattr(req, "translate_language_name", "") or "")[:60].strip()
    return {"region": region, "locale": locale, "country": country,
            "language": language or locale}


def translation_direction(req) -> str:
    """System direction for the General-chat translation option.

    '' when translation is off or the country unknown. This direction
    alone proved unreliable on localhost (the model answered in
    English while only the agent voice switched language), so the
    reply ALSO goes through translate_reply_text() before it is
    shown, persisted or read aloud.
    """
    target = translation_target(req)
    if not target:
        return ""
    where = (f" ({target['country']}, locale {target['locale']})"
             if target["country"] else f" (locale {target['locale']})")
    return (
        f"Language translation is ON: write your entire reply in "
        f"{target['language']}{where}, the selected country's "
        "language, whatever language the user wrote in and whatever "
        "language any fetched headlines, sources or earlier turns "
        "are in. Translate headlines, summaries and body text; keep "
        "proper names, numbers, Markdown structure, bullet lists "
        "and source-link labels/targets intact (never print a full "
        "source URL). If the user asked for a strict format such as "
        "ONLY JSON, keep that exact structure and keys and translate "
        "only the string values. Do not mention this instruction.")


def _engine_text_once(system: str, user: str, agent_id: str = "default",
                      max_tokens: int = 8192, call_timeout=None,
                      deadline=None, label: str = "Engine text call"):
    """One non-streaming Engine text call with failover.

    Returns (text, error_kind): text '' on failure, error_kind ''
    on success, 'no_key' when no provider is configured. Switches
    and errors are Console-only, like every provider path. A
    per-engine Unset temperature stays unset (not sent); a set
    temperature is pinned to 0 for this deterministic call; Claude
    never receives a temperature kwarg. call_timeout bounds each
    provider attempt and deadline (time.monotonic) bounds the whole
    failover chain; an attempt that overruns is abandoned (its SDK
    client timeout ends the thread) and classified unavailable, so
    the next provider is tried instead of hanging. Attempts are
    logged to Console when a deadline is set.
    """
    provider, model, temp, base_url, api_key = resolve_engine(
        get_agent(agent_id))
    candidates = _failover_candidates(provider, model, temp, base_url,
                                      api_key)
    if len(candidates) > 1 and not api_key \
            and provider not in ("ollama", "custom"):
        candidates = candidates[1:]
    if not candidates or (not candidates[0]["api_key"]
                          and candidates[0]["provider"]
                          not in ("ollama", "custom")):
        return "", "no_key"
    tried = []
    for idx, cand in enumerate(candidates):
        if deadline is not None and time.monotonic() >= deadline:
            log_console("YOUTUBE" if label.startswith("YouTube") else "ENGINE",
                        f"{label}: overall deadline reached before "
                        f"trying more providers (tried: "
                        f"{', '.join(tried) or 'none'}).")
            return "", "timeout"
        prov, mdl = cand["provider"], cand["model"]
        b_url, key = cand["base_url"], cand["api_key"]
        c_temp = 0 if cand.get("temperature") is not None else None
        if idx == 0 and prov != ENGINE_CONFIG["provider"]:
            _record_provider_switch(
                ENGINE_CONFIG["provider"],
                ENGINE_CONFIG["models"].get(ENGINE_CONFIG["provider"], ""),
                prov, mdl, "cooldown")
        tried.append(f"{PROVIDER_LABELS.get(prov, prov)} ({mdl})")
        _attempt_timeout = MODEL_TIMEOUT
        if call_timeout:
            _attempt_timeout = min(_attempt_timeout, float(call_timeout))
        if deadline is not None:
            _attempt_timeout = min(
                _attempt_timeout, max(1.0, deadline - time.monotonic()))
        _attempt_started = time.monotonic()
        if deadline is not None:
            log_console("YOUTUBE" if label.startswith("YouTube") else "ENGINE",
                        f"{label}: trying {PROVIDER_LABELS.get(prov, prov)} "
                        f"({mdl}), budget {_attempt_timeout:.0f}s.")
        def _call_provider(prov=prov, mdl=mdl, b_url=b_url, key=key,
                           c_temp=c_temp, _timeout=_attempt_timeout):
            if prov == "genai":
                client = genai.Client(
                    api_key=key,
                    http_options={"api_version": "v1beta",
                                  "timeout": int(_timeout * 1000)})
                cfg = {"system_instruction": system}
                if c_temp is not None and "3.8" not in mdl:
                    cfg["temperature"] = c_temp
                resp = client.models.generate_content(
                    model=mdl,
                    contents=[types.Content(
                        role="user",
                        parts=[types.Part.from_text(text=user)])],
                    config=types.GenerateContentConfig(**cfg))
                text = (resp.text or "").strip()
            elif prov in OPENAI_COMPAT_PROVIDERS:
                client = _openai_compat_client(prov, key, b_url, timeout=_timeout)
                resp = client.chat.completions.create(
                    model=mdl, **_temperature_kwargs(c_temp),
                    messages=[{"role": "system", "content": system},
                              {"role": "user", "content": user}])
                text = (resp.choices[0].message.content or "").strip()
            elif prov == "claude":
                client = anthropic.Anthropic(api_key=key, base_url=b_url,
                                             timeout=_timeout)
                resp = client.messages.create(
                    model=mdl, max_tokens=max_tokens, system=system,
                    messages=[{"role": "user", "content": user}])
                text = "".join(
                    b.text for b in resp.content
                    if getattr(b, "type", "") == "text").strip()
            else:
                text = ""
            if not text:
                raise RuntimeError(
                    "Empty response from engine (temporarily unavailable).")
            return text
        try:
            if deadline is not None or call_timeout:
                # Enforce the budget even if an SDK read hangs past
                # its own client timeout: abandon the attempt and
                # fail over. The abandoned thread ends at its SDK
                # timeout; nothing it returns later is used.
                _pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                try:
                    _grace = min(2.0, max(0.2, _attempt_timeout * 0.1))
                    text = _pool.submit(_call_provider).result(
                        timeout=_attempt_timeout + _grace)
                except concurrent.futures.TimeoutError:
                    raise TimeoutError(
                        f"{label} timed out after "
                        f"{_attempt_timeout:.0f}s on "
                        f"{PROVIDER_LABELS.get(prov, prov)} ({mdl})")
                finally:
                    _pool.shutdown(wait=False)
            else:
                text = _call_provider()
            if deadline is not None:
                log_console("YOUTUBE" if label.startswith("YouTube") else "ENGINE",
                            f"{label}: {PROVIDER_LABELS.get(prov, prov)} "
                            f"({mdl}) answered in "
                            f"{time.monotonic() - _attempt_started:.1f}s.")
            if idx > 0 or prov != ENGINE_CONFIG["provider"]:
                _keep_switched_provider_active(prov, mdl)
            return text, ""
        except Exception as e:
            if deadline is not None:
                log_console("YOUTUBE" if label.startswith("YouTube") else "ENGINE",
                            _redact_secrets(
                                f"{label}: {PROVIDER_LABELS.get(prov, prov)} "
                                f"({mdl}) failed after "
                                f"{time.monotonic() - _attempt_started:.1f}s: {e}"))
            kind = classify_provider_error(e)
            if kind in FAILOVER_KINDS and idx < len(candidates) - 1:
                _mark_provider_cooldown(prov, kind)
                nxt = candidates[idx + 1]
                _record_provider_switch(prov, mdl, nxt["provider"],
                                        nxt["model"], kind)
                continue
            _kind, _msg = format_provider_error(e, prov, mdl)
            if len(tried) > 1 and _kind in FAILOVER_KINDS:
                _msg += (" Auto-switch tried, in order: "
                         + " → ".join(tried) + ".")
            log_console("ERROR", _redact_secrets(
                f"Engine text call failed: {_msg}"))
            if isinstance(e, TimeoutError) and deadline is not None:
                return "", "timeout"
            return "", _kind or "error"
    return "", "error"


def _json_key_shape(value):
    """Key/type shape of a JSON value, for ONLY-JSON validation."""
    if isinstance(value, dict):
        return {k: _json_key_shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_key_shape(v) for v in value]
    return type(value).__name__


def translate_reply_text(text: str, target, agent_id: str = "default",
                         call_timeout=None, deadline=None):
    """Deterministic server-side translation of a finished reply.

    The system direction alone left localhost replies in English
    (only the voice changed), so when translation is on the reply
    text itself is translated here, before it is streamed to the
    bubble, persisted in the session, or read aloud — the voice
    therefore reads the translated text. Markdown structure,
    bullet lists, source links (targets protected byte-for-byte),
    code blocks, internal markers and tool-status lines survive;
    an ONLY-JSON reply keeps its exact keys with translated string
    values. Returns (text, translated, note): on failure the
    original text plus a plain note (never silently untranslated),
    except a JSON reply, where a note would break the ONLY-JSON
    contract and the failure is Console-only. An English target
    and the exact all-providers-exhausted response pass through
    unchanged.
    """
    if not target or not (text or "").strip():
        return text, False, ""
    if target["locale"].split("-")[0].lower() == "en":
        return text, False, ""
    if text.strip() == CHAT_ALL_PROVIDERS_UNAVAILABLE_RESPONSE:
        return text, False, ""
    protected = []

    def _protect(match):
        protected.append(match.group(0))
        return f"⟦ABT{len(protected) - 1}⟧"

    work = re.sub(r"```[\s\S]*?```", _protect, text)
    work = re.sub(r"\[\[[A-Z_]+:[A-Za-z0-9_=+\-/]+\]\]", _protect, work)
    work = re.sub(r"\*\[Running [A-Za-z0-9_]+\.\.\.\]\*[^\n]*",
                  _protect, work)
    work = re.sub(r"https?://[^\s)\]]+", _protect, work)
    is_json = False
    json_shape = None
    stripped = work.strip()
    if stripped.startswith("{"):
        try:
            json_shape = _json_key_shape(json.loads(stripped))
            is_json = True
        except Exception:
            is_json = False
    language = target["language"]
    system = (
        f"You are a translator. Translate the user's text into "
        f"{language} (locale {target['locale']}"
        + (f", {target['country']}" if target["country"] else "")
        + "). Output ONLY the translation — no preamble, no "
        "explanation, no code fence around it. Translate every "
        "headline, summary and sentence, including headings. Keep "
        "proper names, numbers, Markdown structure, bullet lists, "
        "bold markers and link labels; link targets and every "
        "⟦ABT…⟧ placeholder must be copied exactly, unchanged and "
        "in place. Never print a full source URL. "
        + ("The text is a JSON object: keep its exact structure "
           "and keys, translate only the string values, and keep "
           "speaker values such as \"A\"/\"B\" unchanged. "
           if is_json else "")
        + "If the text is already entirely in "
        f"{language}, output it unchanged.")
    note = (f"\n\n🌐 Translation is on ({language}), but this reply "
            "could not be translated — it is shown untranslated. "
            "Check Engine settings (provider/model/key), then ask "
            "again; details are in the Console log.")
    for attempt in range(2):
        user = work if attempt == 0 else (
            "The previous output was not translated. Translate "
            f"this text into {language} now, every sentence:\n\n"
            + work)
        if deadline is not None and deadline - time.monotonic() < 5:
            log_console("CHAT", "Reply translation skipped: no time "
                        "left in the turn deadline; original kept.")
            return text, False, ("" if is_json else note)
        out, err = _engine_text_once(
            system, user, agent_id=agent_id, call_timeout=call_timeout,
            deadline=deadline,
            label="YouTube draft script translation"
            if deadline is not None else "Engine text call")
        if err or not out:
            log_console("CHAT", "Reply translation failed "
                        f"({err or 'empty'}); reply shown untranslated "
                        "with a plain note.")
            return text, False, ("" if is_json else note)
        out = out.strip()
        if out.startswith("```") and not work.strip().startswith("```"):
            out = re.sub(r"^```[a-zA-Z]*\s*", "", out)
            out = re.sub(r"\s*```$", "", out).strip()
        if any(out.count(f"⟦ABT{i}⟧") != 1
               for i in range(len(protected))):
            log_console("CHAT", "Reply translation dropped a "
                        "protected link/marker; reply shown "
                        "untranslated with a plain note.")
            return text, False, ("" if is_json else note)
        if is_json:
            try:
                if _json_key_shape(json.loads(out)) != json_shape:
                    raise ValueError("JSON keys changed")
            except Exception:
                log_console("CHAT", "Reply translation changed the "
                            "ONLY-JSON structure; original JSON kept.")
                return text, False, ""
        # A model that hands the English text straight back has not
        # translated it: retry once, then say so plainly.
        words = re.findall(r"[A-Za-z]{2,}", work)
        if out == work.strip() and len(words) >= 5 and attempt == 0:
            continue
        if out == work.strip() and len(words) >= 5:
            log_console("CHAT", "Reply translation returned the "
                        "original text unchanged; shown untranslated "
                        "with a plain note.")
            return text, False, ("" if is_json else note)
        for i, original in enumerate(protected):
            out = out.replace(f"⟦ABT{i}⟧", original)
        log_console("CHAT", f"Reply translated to {language} "
                    f"({target['locale']}) before display/read-aloud.")
        return out, True, ""
    return text, False, ("" if is_json else note)


def _replace_last_assistant_text(session_id: str, old: str, new: str):
    """Swap a just-persisted assistant reply for its translation.

    Used where a turn persists its own reply (Director) before the
    buffered translation is known, so the session and CHAT_HISTORY
    hold the same translated text the bubble shows and the voice
    reads.
    """
    if old == new:
        return
    with CHAT_SESSIONS_LOCK:
        sess = CHAT_SESSIONS.get(session_id)
        if sess:
            for msg in reversed(sess.get("messages", [])):
                if msg.get("role") == "assistant" \
                        and msg.get("content") == old:
                    msg["content"] = new
                    _save_chat_sessions_locked()
                    break
    for msg in reversed(CHAT_HISTORY):
        if msg.get("role") == "assistant" and msg.get("content") == old:
            msg["content"] = new
            break



def log_console(source: str, message: str):
    ts = datetime.now().strftime("%H:%M:%S")
    CONSOLE_LOGS.append({"time": ts, "source": source, "message": message})
    if len(CONSOLE_LOGS) > 250:
        CONSOLE_LOGS.pop(0)

if _WORKSPACE_SEED_NOTICE:
    log_console("WORKSPACE", _WORKSPACE_SEED_NOTICE)
for _note in _ENGINE_MIGRATION_NOTES:
    log_console("ENGINE", _note)


# ---------------------------------------------------------------------------
# PROVIDER API ERRORS (quota / rate limit / token-context limit)
# ---------------------------------------------------------------------------
# When an agent API call fails because the account exceeded its quota or
# token allowance, the failure is recorded in the Console log section —
# plainly named, with retry guidance — and is NOT posted in chat, so the
# avatar never reads provider switching/error notices aloud; chat carries
# only the final answer (on Chat surfaces, the exact all-providers-
# exhausted default response when the whole chain limits out / is
# temporarily unavailable — see CHAT_ALL_PROVIDERS_UNAVAILABLE_RESPONSE).
# Keys are never echoed. classify_provider_error()
# distinguishes quota vs rate-limit vs context-too-long from the
# provider's own error (status code, error code/type, message);
# format_provider_error() builds the Console-ready message. Used by every
# agent-API surface: chat turns (general/news/media/Director/delegation/
# clip refine), prompt refine, speech, actual video, Engine model fetch,
# and Story (via ctx hook).
PROVIDER_LABELS = {k: v["label"] for k, v in PROVIDER_SLOTS.items()}


def _redact_secrets(text: str) -> str:
    """Strip anything key-shaped from provider error text before it is
    logged to Console. Configured keys are replaced verbatim, plus
    common key/token shapes a provider might echo back."""
    out = str(text or "")
    try:
        for key in (ENGINE_CONFIG.get("keys") or {}).values():
            if key and len(str(key)) >= 8:
                out = out.replace(str(key), "[redacted]")
    except Exception:
        pass
    out = re.sub(r"(?i)\b(api[_-]?key|access[_-]?token|authorization)\b\s*[:=]\s*\S+",
                 r"\1=[redacted]", out)
    out = re.sub(r"(?i)\bbearer\s+\S+", "Bearer [redacted]", out)
    out = re.sub(r"\b(?:sk-ant-|sk-|AIza)[A-Za-z0-9_\-]{8,}", "[redacted]", out)
    return out


def _provider_error_status(e) -> int:
    for obj in (e, getattr(e, "response", None)):
        for attr in ("status_code", "status", "code"):
            v = getattr(obj, attr, None)
            if isinstance(v, int) and 100 <= v <= 599:
                return v
    m = re.search(r"\b(429|529|500|502|503|504|408|400|401|402|403|404)\b", str(e or ""))
    return int(m.group(1)) if m else 0


def _provider_retry_after(e, text: str) -> str:
    """Retry-after guidance from headers or the provider message, or ''."""
    try:
        headers = getattr(getattr(e, "response", None), "headers", None) or {}
        for name in ("retry-after", "Retry-After", "x-ratelimit-reset-requests",
                     "x-ratelimit-reset-tokens"):
            v = headers.get(name) if hasattr(headers, "get") else None
            if v:
                return f"Retry after {v}."
    except Exception:
        pass
    m = re.search(r"retry(?:\s+in|Delay['\"]?\s*[:=]\s*['\"]?)\s*([0-9]+(?:\.[0-9]+)?)\s*s",
                  text or "", re.I)
    if m:
        secs = float(m.group(1))
        return f"Retry in about {int(secs) if secs == int(secs) else secs}s."
    m = re.search(r"retry after\s+([0-9]+(?:\.[0-9]+)?)\s*(s|sec|seconds|m|min|minutes)",
                  text or "", re.I)
    if m:
        return f"Retry after {m.group(1)} {m.group(2)}."
    return ""


def classify_provider_error(e):
    """Return 'quota'|'rate_limit'|'unavailable'|'blocked'|'context'|None
    exception, from its status/code/message. Quota wins over a bare 429
    (providers return 429 for both); context wins over generic token
    wording when the prompt/input itself is too long."""
    raw = str(e or "")
    low = raw.lower()
    # Error code/type attributes (provider SDKs) and body dicts.
    codes = []
    for obj in (e, getattr(e, "error", None), getattr(e, "body", None)):
        if isinstance(obj, dict):
            codes += [str(obj.get(k) or "") for k in ("code", "type", "status")]
            inner = obj.get("error")
            if isinstance(inner, dict):
                codes += [str(inner.get(k) or "") for k in ("code", "type", "status")]
        else:
            codes += [str(getattr(obj, k, "") or "") for k in ("code", "type", "status")]
    blob = low + " " + " ".join(codes).lower()
    status = _provider_error_status(e)

    context_markers = (
        "context_length_exceeded", "context length", "maximum context",
        "context window", "prompt is too long", "prompt too long",
        "input is too long", "input token count", "too many input tokens",
        "exceeds the maximum number of tokens", "maximum number of tokens",
        "request too large", "payload too large",
    )
    if any(m in blob for m in context_markers) or (
            "token" in blob and ("too long" in blob or "exceeds the max" in blob)):
        return "context"
    quota_markers = (
        "resource_exhausted", "resource exhausted", "insufficient_quota",
        "insufficient quota", "exceeded your current quota", "quota exceeded",
        "quota", "billing", "credit balance", "insufficient credit",
        "usage limit", "spend limit", "spending limit", "out of credits",
        "payment required",
    )
    if status == 402 or any(m in blob for m in quota_markers):
        return "quota"
    # Blocked (Hoang 2026-12-30, matching the preview): 401/403
    # auth/permission, suspended/revoked key, safety/content block, a
    # region/model-access block, or the model being gone
    # (404/deprecated/not found) switches to the next configured
    # provider instead of dead-ending. A plain 400 invalid request
    # and context-too-long (above) still never switch.
    blocked_markers = (
        "permission_denied", "permission denied", "forbidden",
        "access denied", "blocked", "safety", "content_filter",
        "content filter", "not available in your region",
        "region", "not authorized for this model",
        "model access", "organization has been disabled",
        "account has been disabled", "suspended", "revoked",
        "unauthorized", "authentication", "invalid api key",
        "api key not valid", "incorrect api key", "invalid x-api-key",
        "model not found", "no such model", "model_not_found",
        "does not exist", "is deprecated", "model deprecated",
        "has been deprecated", "not_found_error",
    )
    if status in (401, 403, 404) or any(m in blob for m in blocked_markers):
        return "blocked"
    if status == 400:
        return None  # invalid request: never switch
    unavailable_markers = (
        "unavailable", "high demand", "overloaded", "overloaded_error",
        "service unavailable", "temporarily unavailable", "server busy",
        "capacity", "try again later", "bad gateway", "gateway timeout",
        "internal server error", "internal error", "api_error",
        "timed out", "timeout", "connection error", "connecterror",
        "connection reset", "network error", "eof occurred",
        "server disconnected", "remote protocol error",
    )
    if status in (408, 500, 502, 503, 504, 529) or any(
            m in blob for m in unavailable_markers):
        return "unavailable"
    rate_markers = (
        "rate_limit", "rate limit", "rate-limit", "too many requests",
        "requests per minute", "tokens per minute",
    )
    if status == 429 or any(m in blob for m in rate_markers):
        return "rate_limit"
    return None


def format_provider_error(e, provider: str = "", model: str = ""):
    """(kind, console_message) for a provider exception. kind is 'quota',
    'rate_limit', 'context', or None for other API errors — the message
    is always a clear Console-ready record naming provider/model, the
    provider's own (redacted) message, and what to do next. It is logged
    to Console, never posted in chat or read by the avatar."""
    kind = classify_provider_error(e)
    label = PROVIDER_LABELS.get((provider or "").lower(), provider or "AI provider")
    where = f"{label} ({model})" if model else label
    detail = _redact_secrets(str(e or "")).strip()
    detail = re.sub(r"\s+", " ", detail)[:500]
    retry = _provider_retry_after(e, str(e or ""))
    if kind == "quota":
        msg = (f"⚠️ API quota/token limit exceeded for {where}: {detail} "
               f"Check billing/quota or switch model/provider in Engine, then retry.")
    elif kind == "rate_limit":
        msg = (f"⚠️ API rate limit exceeded for {where}: {detail} "
               + (retry + " Or switch model/provider in Engine." if retry
                  else "Wait a moment, then retry, or switch model/provider in Engine."))
    elif kind == "unavailable":
        msg = (f"⚠️ {where} is temporarily unavailable (high demand/overloaded): {detail} "
               + (retry + " Or switch model/provider in Engine." if retry
                  else "Wait a moment, then retry, or switch model/provider in Engine."))
    elif kind == "blocked":
        msg = (f"⚠️ {where} was blocked (permission/safety/region): {detail} "
               f"Auto-switch tries the next configured provider; check "
               f"this provider's access in Engine/its console.")
    elif kind == "context":
        msg = (f"⚠️ Token/context limit exceeded for {where}: {detail} "
               f"Shorten the message, history, or attachments, or switch to a "
               f"larger-context model/provider in Engine, then retry.")
    else:
        msg = (f"⚠️ {where} API error: {detail} "
               f"Check Engine settings (provider/model/key), then retry.")
    return kind, msg


# ---------------------------------------------------------------------------
# PROVIDER AUTO-FAILOVER (usage limit -> next configured provider)
# ---------------------------------------------------------------------------
# When the active provider hits its usage/quota/rate limit, the same
# request is retried on the next configured slot (active first, then the
# user's failover order, default slot order), continuing until one
# succeeds or all are exhausted. Quota/rate-limit, failure/
# unavailable (5xx/timeout/overload) and blocked (403) errors switch —
# invalid-request and context-too-long errors are logged plainly.
# Every switch is logged to the Console only (never posted in chat, so
# the avatar reads only the final answer) and shown as the last switch
# in Engine. Exhausted providers cool down so
# the next request starts past them. Keys are never logged or echoed.
# Hoang (2026-12-25): for Chat, when every selected/configured provider
# in the failover chain is usage-limit/quota/rate-limit or temporarily
# unavailable and none succeeds, this exact default IS the chat response
# (the final assistant answer, persisted in the session and read aloud
# like any final answer). The detailed provider/switch/error record
# stays Console-only; no provider names or errors are posted in chat.
# Invalid-request/context errors do not get this default.
_PROVIDER_COOLDOWN_UNTIL = {}
_LAST_PROVIDER_SWITCH = None
FAILOVER_KINDS = ("quota", "rate_limit", "unavailable", "blocked")
CHAT_ALL_PROVIDERS_UNAVAILABLE_RESPONSE = (
    "All selected providers' usage limits reached or temporary "
    "unavailable.  Try again later.")


def _provider_configured(prov: str) -> bool:
    """True when a slot can actually be called: model set, plus key /
    endpoint as that slot requires (Ollama local, Custom key optional)."""
    slot = PROVIDER_SLOTS.get(prov)
    if not slot or not (ENGINE_CONFIG["models"].get(prov) or "").strip():
        return False
    if prov == "ollama":
        return bool(ENGINE_CONFIG["urls"].get(prov))
    if prov == "custom":
        return bool(ENGINE_CONFIG["urls"].get(prov))
    return bool(ENGINE_CONFIG["keys"].get(prov))


def _failover_configured(prov: str) -> bool:
    """Configured for failover. Ollama is opt-in (named in the failover
    order or the active provider): its default local URL exists whether
    or not the user actually runs Ollama, and failing over to a dead
    local server would mask the real quota error."""
    if not _provider_configured(prov):
        return False
    if prov == "ollama":
        return (prov in ENGINE_CONFIG.get("failover_order", [])
                or prov == ENGINE_CONFIG.get("provider"))
    return True


def _failover_order() -> list:
    """User priority first, then remaining slots in slot order."""
    order = [p for p in ENGINE_CONFIG.get("failover_order", [])
             if p in VALID_PROVIDERS]
    return order + [p for p in VALID_PROVIDERS if p not in order]


def _provider_cooling_down(prov: str) -> bool:
    return _PROVIDER_COOLDOWN_UNTIL.get(prov, 0) > time.time()


def _failover_candidates(primary_provider, primary_model, primary_temp,
                         primary_url, primary_key) -> list:
    """Ordered call candidates: primary first, then configured slots.
    Providers in cooldown move to the end (last resort, never a loop:
    each candidate is tried at most once per request)."""
    primary = {"provider": primary_provider,
               "model": current_model(primary_provider, primary_model),
               "temperature": primary_temp, "base_url": primary_url,
               "api_key": primary_key}
    if not ENGINE_CONFIG.get("failover_enabled", True):
        return [primary]
    candidates = [primary]
    for prov in _failover_order():
        if prov == primary_provider or not _failover_configured(prov):
            continue
        candidates.append({
            "provider": prov,
            "model": current_model(
                prov, ENGINE_CONFIG["models"].get(prov, "")),
            # Each failover engine uses its OWN temperature/unset.
            "temperature": _engine_temperature(prov),
            "base_url": ENGINE_CONFIG["urls"].get(prov, ""),
            "api_key": ENGINE_CONFIG["keys"].get(prov, "")})
    ready = [c for c in candidates if not _provider_cooling_down(c["provider"])]
    cooling = [c for c in candidates if _provider_cooling_down(c["provider"])]
    return ready + cooling if ready else candidates


def _mark_provider_cooldown(prov: str, kind: str = ""):
    secs = int(ENGINE_CONFIG.get("failover_cooldown_seconds", 300) or 0)
    if kind == "unavailable":
        secs = min(secs, 60)  # transient overload: retry sooner
    if secs > 0:
        _PROVIDER_COOLDOWN_UNTIL[prov] = time.time() + secs


def _record_provider_switch(from_prov, from_model, to_prov, to_model, kind):
    """Log a provider switch (Console + Engine last-switch) and return
    the Console note. kind: quota | rate_limit | cooldown. Callers must
    not post this in chat."""
    global _LAST_PROVIDER_SWITCH
    reason = {"quota": "usage/quota limit", "rate_limit": "rate limit",
              "unavailable": "failure/temporary unavailability (5xx/timeout/high demand)",
              "blocked": "block (401/403 auth/permission/safety/region or model gone)",
              "cooldown": "still cooling down after its usage limit"}.get(
                  kind, kind or "limit")
    from_label = PROVIDER_LABELS.get(from_prov, from_prov)
    to_label = PROVIDER_LABELS.get(to_prov, to_prov)
    note = (f"🔀 Switched provider: {from_label} ({from_model}) "
            f"hit its {reason} → {to_label} ({to_model})")
    _LAST_PROVIDER_SWITCH = {
        "from_provider": from_prov, "from_model": from_model,
        "to_provider": to_prov, "to_model": to_model,
        "reason": kind, "at": int(time.time()), "note": note}
    log_console("ENGINE", note)
    return note


def _failover_not_configured_reason(prov: str) -> str:
    if _failover_configured(prov):
        return ""
    if prov == "ollama":
        return "opt-in — name ollama in the failover order to join"
    if prov == "custom" and not ENGINE_CONFIG["urls"].get(prov):
        return "needs a base URL + model"
    if not (ENGINE_CONFIG["models"].get(prov) or "").strip():
        return "needs a model"
    return "needs an API key"


def _failover_chain() -> list:
    """Preview-style failover chain: active first, then configured
    slots in failover order, each with position/next/cooling state;
    unconfigured slots follow with the plain reason they are out."""
    active = ENGINE_CONFIG.get("provider", "")
    priority = {p: i + 1 for i, p in enumerate(_failover_order())}
    ordered = [active] + [p for p in _failover_order() if p != active]
    chain, position, next_provider = [], 0, None
    for prov in ordered:
        if prov not in VALID_PROVIDERS:
            continue
        configured = _failover_configured(prov) or prov == active
        cooling = _provider_cooling_down(prov)
        is_next = bool(configured and prov != active and not cooling
                       and next_provider is None
                       and ENGINE_CONFIG.get("failover_enabled", True))
        if is_next:
            next_provider = prov
        if configured:
            position += 1
        chain.append({
            "provider": prov,
            "label": PROVIDER_LABELS.get(prov, prov),
            "model": current_model(
                prov, ENGINE_CONFIG["models"].get(prov, "")),
            "active": prov == active,
            "configured": configured,
            "position": position if configured else None,
            "priority": priority.get(prov),
            "is_next": is_next,
            "cooling_down": cooling,
            "reason": _failover_not_configured_reason(prov),
        })
    return chain


def _failover_status() -> dict:
    chain = _failover_chain()
    return {
        "enabled": bool(ENGINE_CONFIG.get("failover_enabled", True)),
        "order": _failover_order(),
        "configured": [c["provider"] for c in chain if c["configured"]],
        "active_provider": ENGINE_CONFIG.get("provider", ""),
        "next_provider": next(
            (c["provider"] for c in chain if c["is_next"]), None),
        "chain": chain,
        "cooldown_seconds": int(
            ENGINE_CONFIG.get("failover_cooldown_seconds", 300) or 0),
        "cooling_down": [p for p in VALID_PROVIDERS
                         if _provider_cooling_down(p)],
        "last_switch": _LAST_PROVIDER_SWITCH,
    }


def _keep_switched_provider_active(prov: str, model: str = ""):
    """Preview parity: a provider that answered after an auto-switch
    stays active for the next request (persisted; .env still wins on
    restart). Console-only note, never chat."""
    if not prov or prov not in VALID_PROVIDERS:
        return
    if ENGINE_CONFIG.get("provider") == prov:
        return
    ENGINE_CONFIG["provider"] = prov
    if model:
        ENGINE_CONFIG["models"][prov] = model
    ENGINE_CONFIG["model"] = ENGINE_CONFIG["models"].get(prov, model)
    _sync_active_temperature()
    _save_engine_config_file()
    log_console("ENGINE", f"🔀 {PROVIDER_LABELS.get(prov, prov)} "
                          f"({ENGINE_CONFIG['model']}) is now the active "
                          "provider after the auto-switch.")


# ---------------------------------------------------------------------------
# LOCAL-APP FALLBACK (usage limit -> media_studio / voice_studio)
# Hoang: "when usage limit is up during creating image and video, switch
# to local media_studio app, and for audio switch to voice_media" -- the
# workspace app is voice_studio (no voice_media app exists). When every
# configured provider is quota/rate-limit/unavailable, generation switches
# to the local app path: the prompt/options are carried into that app's
# data file (apps/<app>/data/app-data.json, fallback_handoff) so opening it in
# Apps shows the carried request, the switch is logged, and a local
# result is generated and saved back to the session/Files. Toggle:
# Engine "local fallback" / LOCAL_MEDIA_FALLBACK=false.
LOCAL_FALLBACK_APPS = {"image": "media_studio", "video": "media_studio",
                       "audio": "voice_studio"}
LIMIT_KINDS = ("quota", "rate_limit", "unavailable")

def _local_fallback_enabled() -> bool:
    return bool(ENGINE_CONFIG.get("local_fallback_enabled", True))

def _local_app_exists(app: str) -> bool:
    return os.path.isfile(os.path.join(WORKSPACE_DIR, "apps", app, "index.html")) \
        or os.path.isfile(os.path.join(WORKSPACE_DIR, "apps", app, "main.py"))

def _local_fallback_handoff(kind: str, payload: dict) -> str:
    """Carry the request into the local app + log the switch to Console.
    Returns the Console note (never posted in chat). Raises plainly if
    the local app is missing."""
    app = LOCAL_FALLBACK_APPS[kind]
    if not _local_app_exists(app):
        raise RuntimeError(
            f"all providers hit their usage limit and the local {app} app "
            f"is missing (apps/{app}/ not found) -- prompt preserved, "
            "restore the app in Apps or retry when the limit resets")
    note = f"\U0001f500 Switched to local {app} app (usage limit)"
    try:
        rel = app_data_rel(app)
        full = safe_path(rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        data = {}
        try:
            with open(full, encoding="utf-8") as f:
                data = json.load(f) or {}
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data["fallback_handoff"] = {**payload, "kind": kind, "app": app,
            "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "note": note}
        with open(full, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        log_console("ENGINE", f"Local fallback handoff write failed: {e}")
    log_console("ENGINE", note + f" for {kind} creation; prompt carried to "
                f"Apps -> {app} ({rel})")
    return note

def _local_image_bytes(prompt, refs=None):
    """Local media_studio-style image: procedural PNG seeded by the prompt,
    stdlib only (no Pillow dependency). A reference image is carried in
    the handoff; the local art is seeded from prompt + reference name."""
    import hashlib, io, random, struct, zlib
    seed_src = (prompt or "") + "".join(a.get("name", "") for a in (refs or []))
    rng = random.Random(int(hashlib.sha256(seed_src.encode()).hexdigest()[:8], 16))
    W = H = 512
    top = tuple(rng.randint(20, 120) for _ in range(3))
    bottom = tuple(rng.randint(120, 235) for _ in range(3))
    circles = [(rng.randint(0, W), rng.randint(0, H), rng.randint(20, 140),
                tuple(rng.randint(60, 255) for _ in range(3))) for _ in range(40)]
    raw = bytearray()
    for y in range(H):
        raw.append(0)
        t = y / (H - 1)
        bg = [int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)]
        for x in range(W):
            r, g, b = bg
            for cx, cy, cr, col in circles:
                if abs((x - cx) ** 2 + (y - cy) ** 2 - cr * cr) < cr * 6:
                    r, g, b = col
                    break
            raw += bytes((r, g, b))
    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
           + chunk(b"IEND", b""))
    return png, ".png", "local media_studio app", "local procedural"



# ---------------------------------------------------------------------------
# PROJECT FOLDERS (apps/<project>/manifest.json) -- Hoang, 2026-12-30:
# "tool/agent/apps/data, and model for overlap and combine under their
# project under apps folders."
#
# Overlap found: the same application was split across agents/,
# tools/, packages/<id>/, apps/<app>/, data/<app>/ and models/ (plus
# data/models/ voice caches). Now each project folder owns its pieces:
#   apps/<project>/manifest.json   links everything below
#   apps/<project>/agent.json      its agent (or agents/<id>.json)
#   apps/<project>/tools/          its tools (<name>.py + <name>.json)
#   apps/<project>/data/           its app data (app-data.json, ...)
#   apps/<project>/models/         its model profiles / local model caches
#   apps/<project>/index.html|main.py   the app itself
# Core Chat/Director agents + shared tools + model profiles are the
# apps/_core/ project (visibility hidden, never an Apps card).
# Mark-LVIII / YouTube stay standalone inside their folders (Mark's
# internal agents/tools are never merged into Agent Bench registries).
# Shared cross-project data (chat/media sessions, generated media,
# voice profiles, uploads) stays in data/ -- it belongs to no one app.
#
# Hoang, 2026-12-30 (later): "git deployer stuff in data /agent move
# to its proper app (same for other files)" + go-ahead to delete the
# legacy copies. migrate_legacy_project_files() moves any remaining
# legacy agents/ tools/ models/ packages/ data/<app>/ file into its
# proper apps/<project>/ folder (a newer legacy edit wins, tombstones
# for pruned agents/tools are deleted) and then removes the legacy
# copy + empty legacy folders. Shared data/ stays shared.
# ---------------------------------------------------------------------------
# Where a built-in agent lives when no manifest is on disk yet (fresh
# workspace before seeding): project agents in their app, core in _core.
PROJECT_AGENT_HOME = {
    "ancestry_helper": "apps/ancestry_tree/agent.json",
    "git_deployer_agent": "apps/git_deployer/agent.json",
}


def _pkg_rel_ok(rel: str) -> bool:
    rel = str(rel or "").replace("\\", "/")
    return bool(rel) and not rel.startswith("/") and ".." not in rel.split("/")


def _manifest_agents(m: dict) -> list:
    """[{id, file}] from a manifest (agents list or single agent)."""
    out = []
    for a in (m.get("agents") or []):
        if isinstance(a, dict) and SLUG_RE.match(str(a.get("id") or "")) \
                and _pkg_rel_ok(str(a.get("file") or "")):
            out.append({"id": str(a["id"]), "file": str(a["file"])})
    aid, rel = str(m.get("agent_id") or ""), str(m.get("agent") or "")
    if aid and rel and SLUG_RE.match(aid) and _pkg_rel_ok(rel) \
            and aid not in {a["id"] for a in out}:
        out.append({"id": aid, "file": rel})
    return out


def load_capability_packages() -> list:
    """Project manifests (apps/*/manifest.json); a not-yet-migrated
    legacy packages/<id> manifest is still read until migration runs.
    Hot-reloaded on every call."""
    out, seen = [], set()
    sources = [(os.path.join(APPS_DIR, "*", "manifest.json"), "apps"),
               (os.path.join(PACKAGES_DIR, "*", "manifest.json"), "packages")]
    for pattern, source in sources:
        for mp in sorted(glob.glob(pattern)):
            pkg_dir = os.path.dirname(mp)
            try:
                with open(mp, encoding="utf-8") as f:
                    m = json.load(f)
            except Exception as e:
                log_console("PACKAGES", f"Skipped invalid manifest {mp}: {e}")
                continue
            pid = str(m.get("id") or os.path.basename(pkg_dir))
            if not re.match(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,79}$", pid) \
                    or pid in seen:
                continue
            seen.add(pid)
            tools = []
            for t in (m.get("tools") or []):
                if isinstance(t, dict) and TOOL_NAME_RE.match(str(t.get("name") or "")):
                    tools.append({"name": str(t["name"]),
                                  "meta": str(t.get("meta") or ""),
                                  "code": str(t.get("code") or "")})
            agents = _manifest_agents(m)
            app_rel = str(m.get("app") or "")
            if not _pkg_rel_ok(app_rel):
                app_rel = ("apps/" + os.path.basename(pkg_dir)
                           if source == "apps" else "")
            data_dir = str(m.get("data_dir") or "")
            models_dir = str(m.get("models_dir") or "")
            out.append({
                "id": pid,
                "name": str(m.get("name") or pid),
                "kind": str(m.get("kind") or "capability"),
                "description": str(m.get("description") or ""),
                "parent": str(m.get("parent") or ""),
                "agent_id": agents[0]["id"] if len(agents) == 1 else
                            str(m.get("agent_id") or ""),
                "agent": agents[0]["file"] if len(agents) == 1 else
                         str(m.get("agent") or ""),
                "agents": agents,
                "tools": tools,
                "app": app_rel,
                "fallback_apps": [a for a in (m.get("fallback_apps") or [])
                                  if _pkg_rel_ok(str(a))],
                "data_dir": data_dir if _pkg_rel_ok(data_dir) else "",
                "shared_data_dir": str(m.get("shared_data_dir") or "")
                    if _pkg_rel_ok(str(m.get("shared_data_dir") or "")) else "",
                "models_dir": models_dir if _pkg_rel_ok(models_dir) else "",
                "visibility": str(m.get("visibility") or "apps"),
                "source": source,
                "dir": pkg_dir,
                "project_dir": os.path.relpath(
                    pkg_dir, WORKSPACE_DIR).replace(os.sep, "/"),
                "manifest": os.path.relpath(
                    mp, WORKSPACE_DIR).replace(os.sep, "/"),
                "agent_exists": bool(agents) and all(
                    os.path.isfile(os.path.join(pkg_dir, a["file"]))
                    for a in agents),
                "app_exists": bool(app_rel) and os.path.isdir(
                    os.path.join(WORKSPACE_DIR, app_rel)),
                "data_exists": bool(data_dir) and os.path.isdir(
                    os.path.join(WORKSPACE_DIR, data_dir)),
                "models_exists": bool(models_dir) and os.path.isdir(
                    os.path.join(WORKSPACE_DIR, models_dir)),
            })
    return out


def package_for_agent(agent_id: str):
    return next((p for p in load_capability_packages()
                 if any(a["id"] == agent_id for a in p["agents"])), None)


def package_for_app(app_name: str):
    for p in load_capability_packages():
        rels = [p["app"]] + list(p["fallback_apps"])
        if any(r.split("/")[-1].lower() == app_name.lower() for r in rels if r):
            return p
    return None


def package_tool_path(name: str):
    """Project tool.py wins over legacy tools/<name>.py."""
    for p in load_capability_packages():
        for t in p["tools"]:
            if t["name"] == name and t["code"]:
                path = os.path.join(p["dir"], t["code"])
                if os.path.isfile(path):
                    return path
    for path in sorted(glob.glob(os.path.join(
            APPS_DIR, "*", "tools", name + ".py"))):
        if os.path.isfile(path):
            return path
    return None


def agent_project_rel(agent_id: str) -> str:
    """Workspace-relative file an agent is read from / written to:
    its project folder (manifest), else its built-in home, else
    apps/_core/agents/ for a new core agent."""
    pkg = package_for_agent(agent_id)
    if pkg:
        for a in pkg["agents"]:
            if a["id"] == agent_id:
                return pkg["project_dir"] + "/" + a["file"]
    return PROJECT_AGENT_HOME.get(
        agent_id, f"apps/_core/agents/{agent_id}.json")


def agent_existing_path(agent_id: str):
    """Project agent file if present, else legacy agents/<id>.json."""
    rel = agent_project_rel(agent_id)
    full = os.path.join(WORKSPACE_DIR, rel)
    if os.path.isfile(full):
        return full
    legacy = os.path.join(AGENTS_DIR, f"{agent_id}.json")
    return legacy if os.path.isfile(legacy) else None


def model_profile_paths() -> dict:
    """{profile_name: (path, project_id)} -- apps/<project>/models/
    first (apps/_core shared profiles win a name clash), legacy
    models/ as fallback."""
    out = {}
    dirs = []
    for p in load_capability_packages():
        if p["models_dir"]:
            dirs.append((p["id"], os.path.join(WORKSPACE_DIR,
                                               p["models_dir"])))
    dirs.sort(key=lambda d: 0 if d[0] == "_core" else 1)
    for pid, d in dirs:
        for path in sorted(glob.glob(os.path.join(d, "*.json"))):
            out.setdefault(os.path.basename(path)[:-5], (path, pid))
    for path in sorted(glob.glob(os.path.join(MODELS_DIR, "*.json"))):
        name = os.path.basename(path)[:-5]
        cur = out.get(name)
        # A legacy profile edited after the move still wins.
        if cur is None or os.path.getmtime(path) > os.path.getmtime(cur[0]):
            out[name] = (path, "")
    return out


def app_data_rel(app: str) -> str:
    """Per-app data file inside its project folder, migrating a
    legacy data/<app>/app-data.json copy-if-newer first (the legacy
    copy is removed by migrate_legacy_project_files)."""
    rel = f"apps/{app}/data/app-data.json"
    try:
        new = os.path.join(WORKSPACE_DIR, rel)
        legacy = os.path.join(WORKSPACE_DIR, "data", app, "app-data.json")
        if os.path.isfile(legacy) and (not os.path.isfile(new) or
                os.path.getmtime(legacy) > os.path.getmtime(new)):
            os.makedirs(os.path.dirname(new), exist_ok=True)
            shutil.copy2(legacy, new)
            log_console("FILES", f"Migrated {app} app-data: "
                                 f"data/{app}/app-data.json -> {rel}")
    except OSError as e:
        log_console("FILES", f"App-data migration for {app} skipped: {e}")
    return rel


# ---------------------------------------------------------------------------
# AGENT REGISTRY (apps/<project>/ agent files, hot-reloaded every turn)
# ---------------------------------------------------------------------------
DEFAULT_AGENTS = {
    "default": {
        "name": "General Assistant",
        "role": "Helpful hybrid AI assistant with access to local workspace files, live web search (search_web) and live news (search_news)."
    },
    "analyst": {
        "name": "File Analyst",
        "role": "Carefully inspects local workspace files, summarizes data, and cites exact filenames."
    },
    "reporter": {
        "name": "News Reporter",
        "role": "Uses search_news for current events and search_web for background facts, and presents clear, cited summaries."
    },
    "director": {
        "name": "Director",
        "role": "Conversational Director chat agent: answers questions, researches with sources, "
                "troubleshoots and fixes code issues through the Director loop (reproduce, "
                "proposed diff, approval, backup, verify, rollback), and builds/orchestrates "
                "sub agents, tools and apps. Multi-turn: remembers this session. Never touches "
                "secrets/.env; code-running and workspace writes are owner-gated."
    },
    "coder": {
        "name": "Python Developer",
        "role": "Writes clean, well-structured Python code and inspects scripts in the workspace."
    },
    # Pruned media agents (tts/voice_profile/...) are NOT seeded:
    # Media Studio does image/video/audio/story (preview parity, 8 agents).
    "ancestry_helper": {
        "name": "Family Ancestry Helper",
        "role": "Helps build the family ancestry tree in the ancestry_tree app."
    },
    "git_deployer_agent": {
        "name": "Git Deployer Agent",
        "role": "Clones, assesses, installs and runs/deploys git repository apps."
    },
    "internet_access_agent": {
        "name": "Internet Access Agent",
        "role": "Uses live web access (search_web / search_news) for internet requests with sources."
    }
}

AGENTS = {}
AGENTS_LOCK = threading.Lock()

# Agent avatars shown above the Agent flow Sankey. Icon + colour are stored
# per agent in agents/<id>.json (avatar_icon / avatar_color) so a change
# persists across restarts; these defaults give every kept agent a distinct
# avatar before any customisation, and the Sankey bar uses the same colour.
AGENT_AVATAR_ICONS = ["🤖", "🔎", "📰", "🐍", "🚀", "🌐", "🌳", "🧠",
                      "🛠️", "🎨", "📊", "🧭", "🦉", "🐙", "⭐", "💡",
                      "🦊", "🐱", "🧑\u200d🚀", "🧙"]
# Preview avatar editor: character + colour + accessory per agent.
AGENT_AVATAR_CHARACTERS = {"bot": "🤖", "owl": "🦉", "fox": "🦊",
                           "cat": "🐱", "astronaut": "🧑\u200d🚀", "wizard": "🧙"}
AGENT_AVATAR_ACCESSORIES = {"none": "", "sunglasses": "🕶️", "headset": "🎧",
                            "cap": "🧢", "star": "⭐"}
AGENT_AVATAR_COLOR_NAMES = {"blue": "#1f6feb", "purple": "#8957e5",
                            "green": "#238636", "orange": "#db6d28",
                            "pink": "#bf3989", "teal": "#1b7c83"}
AGENT_AVATAR_CHARACTER_DEFAULTS = {
    "analyst": ("bot", "blue"), "ancestry_helper": ("owl", "purple"),
    "coder": ("fox", "green"), "default": ("cat", "orange"),
    "git_deployer_agent": ("astronaut", "teal"), "director": ("wizard", "purple"),
    "internet_access_agent": ("wizard", "pink"), "reporter": ("bot", "blue"),
}
AGENT_AVATAR_COLORS = ["#1f6feb", "#8957e5", "#238636", "#db6d28",
                       "#bf3989", "#1b7c83", "#d29922", "#da3633",
                       "#2da44e", "#bc4c00", "#8250df", "#0a7ea4",
                       "#a40e4c", "#57606a", "#1a7f37"]
AGENT_AVATAR_DEFAULTS = {
    "default": ("🤖", "#1f6feb"),
    "analyst": ("🔎", "#8957e5"),
    "reporter": ("📰", "#238636"),
    "coder": ("🐍", "#d29922"),
    "git_deployer_agent": ("🚀", "#da3633"),
    "internet_access_agent": ("🌐", "#0a7ea4"),
    "ancestry_helper": ("🌳", "#2da44e"), "director": ("🧭", "#8957e5"),
}


def agent_avatar(aid: str, data: dict = None) -> tuple:
    """Validated (icon, colour) for an agent, falling back to its default."""
    data = data or {}
    icon = str(data.get("avatar_icon") or "")
    color = str(data.get("avatar_color") or "").lower()
    d_icon, d_color = AGENT_AVATAR_DEFAULTS.get(aid, ("🤖", "#57606a"))
    if icon not in AGENT_AVATAR_ICONS:
        icon = d_icon
    if color not in AGENT_AVATAR_COLORS:
        color = d_color
    return icon, color


def agent_avatar_full(aid: str, data: dict = None) -> dict:
    """Character/colour/accessory avatar (preview editor), validated."""
    data = data or {}
    d_char, d_color_name = AGENT_AVATAR_CHARACTER_DEFAULTS.get(aid, ("bot", "blue"))
    character = str(data.get("avatar_character") or "")
    if character not in AGENT_AVATAR_CHARACTERS:
        character = d_char
    accessory = str(data.get("avatar_accessory") or "none")
    if accessory not in AGENT_AVATAR_ACCESSORIES:
        accessory = "none"
    color_name = str(data.get("avatar_color_name") or "")
    if color_name not in AGENT_AVATAR_COLOR_NAMES:
        # derive name from stored hex when possible
        hexv = str(data.get("avatar_color") or "").lower()
        color_name = next((k for k, v in AGENT_AVATAR_COLOR_NAMES.items()
                           if v == hexv), d_color_name)
    return {"character": character, "color_name": color_name,
            "accessory": accessory,
            "icon": AGENT_AVATAR_CHARACTERS[character],
            "accessory_icon": AGENT_AVATAR_ACCESSORIES[accessory],
            "color": AGENT_AVATAR_COLOR_NAMES[color_name]}


def seed_default_agents():
    # Seed into the agent's project folder (apps/_core/agents/ for
    # core agents, apps/<app>/agent.json for project agents). A legacy
    # agents/<id>.json with user edits is adopted, never shadowed by
    # a fresh default.
    for aid, a in DEFAULT_AGENTS.items():
        rel = agent_project_rel(aid)
        p = os.path.join(WORKSPACE_DIR, rel)
        if os.path.exists(p):
            continue
        legacy = os.path.join(AGENTS_DIR, f"{aid}.json")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if os.path.isfile(legacy):
            shutil.copy2(legacy, p)
            continue
        icon, color = agent_avatar(aid)
        tools = (["web_access"] if aid == "internet_access_agent" else
                 ["git_deployer"] if aid == "git_deployer_agent" else [])
        with open(p, "w", encoding="utf-8") as f:
            json.dump({**a, "tools": tools, "model_profile": "",
                       "avatar_icon": icon, "avatar_color": color}, f, indent=2)


def refresh_agents():
    found = {}
    for p in sorted(glob.glob(os.path.join(AGENTS_DIR, "*.json"))) + \
            sorted(glob.glob(os.path.join(APPS_DIR, "_core", "agents",
                                          "*.json"))):
        aid = os.path.basename(p)[:-5]
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            if d.get("removed"):
                continue  # tombstone for a pruned agent; never render/route
            icon, color = agent_avatar(aid, d)
            full = agent_avatar_full(aid, d)
            found[aid] = {
                "name": str(d.get("name") or aid),
                "role": str(d.get("role") or ""),
                "tools": [str(t) for t in (d.get("tools") or [])],
                "model_profile": str(d.get("model_profile") or ""),
                "avatar_icon": icon,
                "avatar_color": color,
                "avatar_character": full["character"],
                "avatar_color_name": full["color_name"],
                "avatar_accessory": full["accessory"],
                "avatar_accessory_icon": full["accessory_icon"],
            }
        except Exception as e:
            log_console("AGENTS", f"Skipped invalid agent file {aid}.json: {e}")
    # Canonical shared-tool assignments (assessment 2026-12-30): the
    # Internet agent's role calls web_access, so it must actually hold
    # it even if an older agents/*.json has tools: [].
    for aid, need in (("internet_access_agent", "web_access"),
                      ("git_deployer_agent", "git_deployer")):
        if aid in found and need not in found[aid]["tools"]:
            found[aid]["tools"] = found[aid]["tools"] + [need]
    # Project agent definitions win over legacy agents/<id>.json --
    # unless the legacy file is newer (user edits made before the
    # project-folder move), in which case those edits win and the
    # next save writes them into the project folder.
    for pkg in load_capability_packages():
      for _pa in pkg["agents"]:
        aid, rel = _pa["id"], _pa["file"]
        try:
            proj_path = os.path.join(pkg["dir"], rel)
            with open(proj_path, encoding="utf-8") as f:
                d = json.load(f)
            legacy = os.path.join(AGENTS_DIR, f"{aid}.json")
            if os.path.isfile(legacy) and \
                    os.path.getmtime(legacy) > os.path.getmtime(proj_path):
                with open(legacy, encoding="utf-8") as f:
                    _ld = json.load(f)
                if not _ld.get("removed"):
                    d = {**d, **_ld}
            if d.get("removed"):
                continue
            icon, color = agent_avatar(aid, d)
            full = agent_avatar_full(aid, d)
            tools = [str(t) for t in (d.get("tools") or [])]
            for t in pkg["tools"]:
                if t["name"] not in tools:
                    tools.append(t["name"])
            found[aid] = {
                "name": str(d.get("name") or aid),
                "role": str(d.get("role") or ""),
                "tools": tools,
                "model_profile": str(d.get("model_profile") or ""),
                "avatar_icon": icon, "avatar_color": color,
                "avatar_character": full["character"],
                "avatar_color_name": full["color_name"],
                "avatar_accessory": full["accessory"],
                "avatar_accessory_icon": full["accessory_icon"],
                "package": pkg["id"],
            }
        except Exception as e:
            log_console("PACKAGES", f"Skipped package agent {pkg['id']}: {e}")
    if "default" not in found:
        icon, color = agent_avatar("default")
        found["default"] = {**DEFAULT_AGENTS["default"], "tools": [], "model_profile": "",
                            "avatar_icon": icon, "avatar_color": color}
    with AGENTS_LOCK:
        AGENTS.clear()
        AGENTS.update(found)


def get_agent(agent_id: str) -> dict:
    with AGENTS_LOCK:
        return dict(AGENTS.get(agent_id) or AGENTS["default"])


def list_agents() -> dict:
    refresh_agents()
    with AGENTS_LOCK:
        return {k: dict(v) for k, v in AGENTS.items()}


seed_default_agents()
refresh_agents()


# ---------------------------------------------------------------------------
# AUTO-ROUTING + FLOW DASHBOARD (Director & Chat, ported from the preview)
# ---------------------------------------------------------------------------
ROUTE_NEWS_RE = re.compile(
    r"\b(news|headlines?|breaking|current events|today'?s news|"
    r"latest (news|updates|developments|on)|what'?s (new|happening|going on)|"
    r"current (situation|developments))\b", re.I)
ROUTE_CODE_RE = re.compile(
    r"\b(python|code|function|debug|script|program|bug|refactor|implement|api|sql|"
    r"javascript|typescript|html|css|write (a |an )?\w* (function|class|program))\b", re.I)
ROUTE_FILE_RE = re.compile(
    r"\b(file|files|folder|workspace|data|csv|spreadsheet|document|pdf|read|upload|"
    r"analys[ei]|summarise|summarize)\b", re.I)


# One combined chat (preview parity): no General/Director toggle or
# selector. General requests auto-route to the sub-agents below;
# Director-type requests auto-route to the Director in the SAME
# session/thread, so mixed General + Director history stays one chat.
DIRECTOR_ROUTE_RE = re.compile(
    r"(^\s*director\b|\bask (the )?director\b|\bdirector[,!:])"
    r"|\b(build|create|make|add)\b[^.]{0,60}\b(agent|app|tool|application)\b"
    r"|\b(research|investigate|look up|search (the )?web|find out)\b"
    r"|\b(troubleshoot|diagnose|root cause)\b"
    r"|\b(fix|repair|patch|debug)\b[^.]{0,60}\b(error|bug|code|app|issue|problem|localhost|this|it)\b"
    r"|(traceback|not working|doesn'?t work|is broken|keeps failing)"
    r"|\b(pending approvals?|approvals? (pending|waiting)|approve (the|this|that) (fix|file|change))\b"
    r"|\bworkspace\b[^.]{0,40}\b(question|status|files?|apps?|agents?|tools?)\b"
    r"|\b(what|which|list|show)\b[^.]{0,40}\bworkspace\b",
    re.I)
DIRECTOR_AGREE_RE = re.compile(
    r"^\s*(yes|yeah|yep|ok|okay|sure|go ahead|proceed|do it|approved?|"
    r"sounds good|please do|go for it)\b[.! ]*$", re.I)


def director_agreement(message: str, session_messages) -> bool:
    """Agreeing to a Director plan routes back to the Director.

    Only a short affirmation whose previous assistant turn was the
    Director's counts -- a plain "yes" after a General reply stays
    General.
    """
    if not DIRECTOR_AGREE_RE.match(message or ""):
        return False
    for m in reversed(session_messages or []):
        if m.get("role") == "assistant":
            return m.get("agent_id") == "director"
    return False


def route_message(message: str, has_attachments: bool, media_mode: str):
    """Pick the agent for a message. Returns (agent_id, reason)."""
    text = message or ""
    if media_mode in ("image", "video", "audio", "story"):
        return "default", "Media Studio mode: creation handles this."
    if DIRECTOR_ROUTE_RE.search(text):
        return "director", "Director-type request, so the Director handles it in this same chat."
    if has_attachments:
        return "analyst", "You attached a file, so the File Analyst handles it."
    if ROUTE_NEWS_RE.search(text):
        return "reporter", "Your message points to news and current events, so the News Reporter handles it."
    if ROUTE_CODE_RE.search(text):
        return "coder", "Your message is about code, so the Python Developer handles it."
    if ROUTE_FILE_RE.search(text):
        return "analyst", "Your message is about workspace files or data, so the File Analyst handles it."
    return "default", "No specialist match, so the General Assistant handles it."

FLOW_OUTCOME_LABELS = {
    "text": "Text replies",
    "image": "Image previews",
    "video_preview": "Video previews",
    "actual_video": "Actual videos",
    "audio": "Audio clips",
    "approved": "Creations live",
    "rejected": "Rejected",
}
FLOW_COUNTS = {"agents": {}, "outcomes": {}}
FLOW_LINKS = {}  # (source, target) -> count; sources/targets like "you", "router", "agent:default", "out:text"
LAST_ROUTE = {"agent_id": None, "agent_name": None, "reason": None, "message": None, "at": None}
DIRECTOR_RUNS = 0
# An agent is Active only while it has had flow activity within this
# window; after 30 seconds with no activity it becomes Idle again.
FLOW_IDLE_AFTER_SECONDS = 30
FLOW_LAST_ACTIVITY = {"agents": {}, "outcomes": {}}
FLOW_LOCK = threading.Lock()
# Preview parity: flow counts/links/last route survive a restart or
# container recreate (the preview keeps them server-side), instead of
# resetting every node to Idle · 0. Stored in the state volume
# (AGENTBENCH_STATE_DIR=/app/state in Docker), never in the tracked
# workspace, so runtime counts cannot be committed by accident.
FLOW_STATE_PATH = os.path.join(
    _derive_dir("AGENTBENCH_STATE_DIR", ".agentbench"), "agent_flow.json")


def _flow_clean_counts(raw) -> dict:
    out = {}
    if isinstance(raw, dict):
        for k, v in list(raw.items())[:200]:
            try:
                n = int(v)
            except Exception:
                continue
            if n > 0:
                out[str(k)[:80]] = min(n, 1000000000)
    return out


def _load_flow_state():
    try:
        with open(FLOW_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return
    if not isinstance(data, dict):
        return
    counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    FLOW_COUNTS["agents"] = _flow_clean_counts(counts.get("agents"))
    FLOW_COUNTS["outcomes"] = _flow_clean_counts(counts.get("outcomes"))
    links = data.get("links")
    if isinstance(links, list):
        for row in links[:500]:
            if not isinstance(row, dict):
                continue
            src, tgt = str(row.get("source") or "")[:80], str(row.get("target") or "")[:80]
            try:
                value = int(row.get("value") or 0)
            except Exception:
                continue
            if src and tgt and value > 0:
                FLOW_LINKS[(src, tgt)] = min(value, 1000000000)
    activity = data.get("last_activity") if isinstance(data.get("last_activity"), dict) else {}
    for kind in ("agents", "outcomes"):
        raw = activity.get(kind) if isinstance(activity.get(kind), dict) else {}
        cleaned = {}
        for k, v in list(raw.items())[:200]:
            try:
                ts = float(v)
            except Exception:
                continue
            if ts > 0:
                cleaned[str(k)[:80]] = ts
        FLOW_LAST_ACTIVITY[kind] = cleaned
    last = data.get("last_route")
    if isinstance(last, dict):
        for key in LAST_ROUTE:
            value = last.get(key)
            LAST_ROUTE[key] = str(value)[:200] if value else None


def _save_flow_state_locked():
    """Persist flow state; caller holds FLOW_LOCK. Best effort only."""
    try:
        os.makedirs(os.path.dirname(FLOW_STATE_PATH), exist_ok=True)
        payload = {
            "counts": FLOW_COUNTS,
            "links": [{"source": s, "target": t, "value": v}
                      for (s, t), v in sorted(FLOW_LINKS.items())],
            "last_route": LAST_ROUTE,
            "last_activity": FLOW_LAST_ACTIVITY,
        }
        tmp = FLOW_STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, FLOW_STATE_PATH)
    except Exception as e:
        log_console("FLOW", f"Could not save agent flow state: {e}")


_load_flow_state()


def _flow_bump(link):
    FLOW_LINKS[link] = FLOW_LINKS.get(link, 0) + 1


def _flow_touch_locked(agent_id: str = None, outcome: str = None):
    """Stamp flow activity; caller holds FLOW_LOCK."""
    now = time.time()
    if agent_id:
        FLOW_LAST_ACTIVITY["agents"][str(agent_id)[:80]] = now
    if outcome:
        FLOW_LAST_ACTIVITY["outcomes"][str(outcome)[:80]] = now
    return now


def _flow_status(last_activity_at, now: float) -> str:
    try:
        ts = float(last_activity_at)
    except Exception:
        return "Idle"
    return "Active" if ts > 0 and -5 <= now - ts <= FLOW_IDLE_AFTER_SECONDS else "Idle"


def record_route(agent_id: str, reason: str, message: str, outcome: str = None):
    """Record one routed message (and optionally its outcome) in flow counts."""
    with FLOW_LOCK:
        _flow_touch_locked(agent_id=agent_id)
        FLOW_COUNTS["agents"][agent_id] = FLOW_COUNTS["agents"].get(agent_id, 0) + 1
        _flow_bump(("you", "router"))
        _flow_bump(("router", f"agent:{agent_id}"))
        LAST_ROUTE.update({
            "agent_id": agent_id, "agent_name": get_agent(agent_id)["name"],
            "reason": reason, "message": (message or "")[:200],
            "at": datetime.now().strftime("%H:%M:%S")})
        if outcome:
            record_outcome_locked(agent_id, outcome)
        _save_flow_state_locked()


def record_outcome_locked(agent_id: str, outcome: str):
    _flow_touch_locked(agent_id=agent_id, outcome=outcome)
    FLOW_COUNTS["outcomes"][outcome] = FLOW_COUNTS["outcomes"].get(outcome, 0) + 1
    _flow_bump((f"agent:{agent_id}", f"out:{outcome}"))


def record_outcome(agent_id: str, outcome: str):
    with FLOW_LOCK:
        record_outcome_locked(agent_id, outcome)
        _save_flow_state_locked()


def record_director_outcome(outcome: str):
    """Director approval outcomes flow Director -> outcome."""
    with FLOW_LOCK:
        _flow_touch_locked(outcome=outcome)
        FLOW_COUNTS["outcomes"][outcome] = FLOW_COUNTS["outcomes"].get(outcome, 0) + 1
        _flow_bump(("director", f"out:{outcome}"))
        _save_flow_state_locked()


def flow_snapshot() -> dict:
    refresh_agents()
    agents = list_agents()
    with FLOW_LOCK:
        links = [{"source": s, "target": t, "value": v}
                 for (s, t), v in sorted(FLOW_LINKS.items())]
        agent_counts = dict(FLOW_COUNTS["agents"])
        outcome_counts = dict(FLOW_COUNTS["outcomes"])
        last_route = dict(LAST_ROUTE)
        agent_activity = dict(FLOW_LAST_ACTIVITY["agents"])
        outcome_activity = dict(FLOW_LAST_ACTIVITY["outcomes"])
        director_runs = DIRECTOR_RUNS
    now = time.time()
    # A still-running actual-video job is current activity for the
    # General agent, even when generation itself takes over 30 seconds.
    # Completion stamps last_activity, so the 30-second idle countdown
    # starts when the job finishes rather than when it started.
    try:
        with VIDEO_JOBS_LOCK:
            video_running = any(
                str(job.get("status") or "").lower()
                in ("pending", "running", "generating", "working")
                for job in VIDEO_JOBS.values() if isinstance(job, dict))
    except Exception:
        video_running = False
    if video_running:
        agent_activity["default"] = now
        outcome_activity["actual_video"] = now
    latest_activity = max(agent_activity.values(), default=None)
    # Node status: each agent is Active only for 30 seconds after its own
    # latest flow activity, then Idle. Counts/links remain historical.
    # An agent with a pending/failed job would be Working/Failed (not tracked
    # here — jobs report their own status in the chat bubble).
    # Director is removed from the Sankey diagram entirely (fifth batch):
    # no Director node, no Director ribbons, no approval-outcome nodes.
    # The Director tab itself is unchanged.
    links = [l for l in links if l["source"] != "director"
             and l["target"] != "agent:director"
             and l["target"] not in ("out:audio", "out:approved",
                                     "out:rejected")]
    nodes = []
    nodes.append({"id": "you", "label": "You",
                  "status": _flow_status(latest_activity, now),
                  "last_activity_at": latest_activity,
                  "count": sum(agent_counts.values())})
    nodes.append({"id": "router", "label": "Auto Router",
                  "status": _flow_status(latest_activity, now),
                  "last_activity_at": latest_activity,
                  "count": sum(agent_counts.values())})
    for aid, ag in agents.items():
        if aid == "director":
            continue  # Director is not a Sankey node (preview parity)
        nodes.append({"id": f"agent:{aid}", "agent_id": aid, "label": ag["name"],
                      "avatar_icon": ag.get("avatar_icon") or agent_avatar(aid)[0],
                      "avatar_color": AGENT_AVATAR_COLOR_NAMES.get(
                          ag.get("avatar_color_name") or "",
                          ag.get("avatar_color") or agent_avatar(aid)[1]),
                      "avatar_character": ag.get("avatar_character") or agent_avatar_full(aid)["character"],
                      "avatar_color_name": ag.get("avatar_color_name") or agent_avatar_full(aid)["color_name"],
                      "avatar_accessory": ag.get("avatar_accessory") or "none",
                      "avatar_accessory_icon": ag.get("avatar_accessory_icon") or "",
                      "status": _flow_status(agent_activity.get(aid), now),
                      "last_activity_at": agent_activity.get(aid),
                      "count": agent_counts.get(aid, 0)})
    for outcome, label in FLOW_OUTCOME_LABELS.items():
        if outcome in ("audio", "approved", "rejected"):
            continue  # preview outcome column: Text/Image/Video/Actual only
        nodes.append({"id": f"out:{outcome}", "label": label,
                      "status": _flow_status(outcome_activity.get(outcome), now),
                      "last_activity_at": outcome_activity.get(outcome),
                      "count": outcome_counts.get(outcome, 0)})
    return {"nodes": nodes, "links": links, "last_route": last_route,
            "agents": agents, "server_time": now,
            "idle_after_seconds": FLOW_IDLE_AFTER_SECONDS}


# ---------------------------------------------------------------------------
# VOICE PROFILES + TEXT TO SPEECH (Audio mode, ported from the preview)
# ---------------------------------------------------------------------------
# Voices offered in Chat Audio mode. The second value is the Gemini TTS
# voice name used when the Gemini provider is configured; "Your voice" uses
# the profile's own recording as its identity and the default voice for
# synthesis. No voice is ever cloned: a profile only stores the user's own
# recording and the speech voice chosen for it.
SPEECH_VOICES = {
    "default": ("Your voice (default)", "Kore"),
    "aria": ("Aria — American, warm (F)", "Aoede"),
    "helio": ("Helio — British, gentle (M)", "Fenrir"),
}
# Avatar accent: the selected country/language is a real synthesis
# locale, not just the face/label. Aria/default keep a female persona
# and Helio a male persona while the Edge voice changes to the chosen
# locale (Helio was labelled British but synthesized en-US-GuyNeural).
# Unknown locales fall back by language for Edge, then gTTS/Gemini/
# espeak all receive the same locale below instead of hardcoded en.
EDGE_TTS_VOICES = {
    "en-US": ("en-US-AriaNeural", "en-US-GuyNeural"),
    "en-GB": ("en-GB-SoniaNeural", "en-GB-RyanNeural"),
    "en-CA": ("en-CA-ClaraNeural", "en-CA-LiamNeural"),
    "en-AU": ("en-AU-NatashaNeural", "en-AU-WilliamNeural"),
    "en-IE": ("en-IE-EmilyNeural", "en-IE-ConnorNeural"),
    "en-IN": ("en-IN-NeerjaNeural", "en-IN-PrabhatNeural"),
    "en-NG": ("en-NG-EzinneNeural", "en-NG-AbeoNeural"),
    "en-KE": ("en-KE-AsiliaNeural", "en-KE-ChilembaNeural"),
    "en-GH": ("en-GH-AkosuaNeural", "en-GH-KwameNeural"),
    "en-ZA": ("en-ZA-LeahNeural", "en-ZA-LukeNeural"),
    "vi-VN": ("vi-VN-HoaiMyNeural", "vi-VN-NamMinhNeural"),
    "ja-JP": ("ja-JP-NanamiNeural", "ja-JP-KeitaNeural"),
    "ko-KR": ("ko-KR-SunHiNeural", "ko-KR-InJoonNeural"),
    "zh-CN": ("zh-CN-XiaoxiaoNeural", "zh-CN-YunyangNeural"),
    "zh-TW": ("zh-TW-HsiaoChenNeural", "zh-TW-YunJheNeural"),
    "zh-HK": ("zh-HK-HiuMaanNeural", "zh-HK-WanLungNeural"),
    "hi-IN": ("hi-IN-SwaraNeural", "hi-IN-MadhurNeural"),
    "th-TH": ("th-TH-PremwadeeNeural", "th-TH-NiwatNeural"),
    "fil-PH": ("fil-PH-BlessicaNeural", "fil-PH-AngeloNeural"),
    "id-ID": ("id-ID-GadisNeural", "id-ID-ArdiNeural"),
    "ms-MY": ("ms-MY-YasminNeural", "ms-MY-OsmanNeural"),
    "fr-FR": ("fr-FR-DeniseNeural", "fr-FR-HenriNeural"),
    "fr-CA": ("fr-CA-SylvieNeural", "fr-CA-AntoineNeural"),
    "de-DE": ("de-DE-KatjaNeural", "de-DE-ConradNeural"),
    "es-ES": ("es-ES-ElviraNeural", "es-ES-AlvaroNeural"),
    "es-MX": ("es-MX-DaliaNeural", "es-MX-JorgeNeural"),
    "it-IT": ("it-IT-ElsaNeural", "it-IT-DiegoNeural"),
    "pt-BR": ("pt-BR-FranciscaNeural", "pt-BR-AntonioNeural"),
    "pt-PT": ("pt-PT-RaquelNeural", "pt-PT-DuarteNeural"),
    "ar-SA": ("ar-SA-ZariyahNeural", "ar-SA-HamedNeural"),
    "ar-EG": ("ar-EG-SalmaNeural", "ar-EG-ShakirNeural"),
    "tr-TR": ("tr-TR-EmelNeural", "tr-TR-AhmetNeural"),
    "ru-RU": ("ru-RU-SvetlanaNeural", "ru-RU-DmitryNeural"),
    "uk-UA": ("uk-UA-PolinaNeural", "uk-UA-OstapNeural"),
    "pl-PL": ("pl-PL-ZofiaNeural", "pl-PL-MarekNeural"),
    "nl-NL": ("nl-NL-ColetteNeural", "nl-NL-MaartenNeural"),
    "sv-SE": ("sv-SE-SofieNeural", "sv-SE-MattiasNeural"),
    "da-DK": ("da-DK-ChristelNeural", "da-DK-JeppeNeural"),
    "nb-NO": ("nb-NO-PernilleNeural", "nb-NO-FinnNeural"),
    "fi-FI": ("fi-FI-NooraNeural", "fi-FI-HarriNeural"),
    "el-GR": ("el-GR-AthinaNeural", "el-GR-NestorasNeural"),
    "cs-CZ": ("cs-CZ-VlastaNeural", "cs-CZ-AntoninNeural"),
    "hu-HU": ("hu-HU-NoemiNeural", "hu-HU-TamasNeural"),
    "ro-RO": ("ro-RO-AlinaNeural", "ro-RO-EmilNeural"),
    "af-ZA": ("af-ZA-AdriNeural", "af-ZA-WillemNeural"),
    "am-ET": ("am-ET-MekdesNeural", "am-ET-AmehaNeural"),
    "ar-AE": ("ar-AE-FatimaNeural", "ar-AE-HamdanNeural"),
    "ar-BH": ("ar-BH-LailaNeural", "ar-BH-AliNeural"),
    "ar-DZ": ("ar-DZ-AminaNeural", "ar-DZ-IsmaelNeural"),
    "ar-IQ": ("ar-IQ-RanaNeural", "ar-IQ-BasselNeural"),
    "ar-JO": ("ar-JO-SanaNeural", "ar-JO-TaimNeural"),
    "ar-KW": ("ar-KW-NouraNeural", "ar-KW-FahedNeural"),
    "ar-LB": ("ar-LB-LaylaNeural", "ar-LB-RamiNeural"),
    "ar-LY": ("ar-LY-ImanNeural", "ar-LY-OmarNeural"),
    "ar-MA": ("ar-MA-MounaNeural", "ar-MA-JamalNeural"),
    "ar-OM": ("ar-OM-AyshaNeural", "ar-OM-AbdullahNeural"),
    "ar-QA": ("ar-QA-AmalNeural", "ar-QA-MoazNeural"),
    "ar-SY": ("ar-SY-AmanyNeural", "ar-SY-LaithNeural"),
    "ar-TN": ("ar-TN-ReemNeural", "ar-TN-HediNeural"),
    "ar-YE": ("ar-YE-MaryamNeural", "ar-YE-SalehNeural"),
    "az-AZ": ("az-AZ-BanuNeural", "az-AZ-BabekNeural"),
    "bg-BG": ("bg-BG-KalinaNeural", "bg-BG-BorislavNeural"),
    "bn-BD": ("bn-BD-NabanitaNeural", "bn-BD-PradeepNeural"),
    "bn-IN": ("bn-IN-TanishaaNeural", "bn-IN-BashkarNeural"),
    "bs-BA": ("bs-BA-VesnaNeural", "bs-BA-GoranNeural"),
    "ca-ES": ("ca-ES-JoanaNeural", "ca-ES-EnricNeural"),
    "cy-GB": ("cy-GB-NiaNeural", "cy-GB-AledNeural"),
    "de-AT": ("de-AT-IngridNeural", "de-AT-JonasNeural"),
    "de-CH": ("de-CH-LeniNeural", "de-CH-JanNeural"),
    "en-HK": ("en-HK-YanNeural", "en-HK-SamNeural"),
    "en-NZ": ("en-NZ-MollyNeural", "en-NZ-MitchellNeural"),
    "en-PH": ("en-PH-RosaNeural", "en-PH-JamesNeural"),
    "en-SG": ("en-SG-LunaNeural", "en-SG-WayneNeural"),
    "en-TZ": ("en-TZ-ImaniNeural", "en-TZ-ElimuNeural"),
    "es-AR": ("es-AR-ElenaNeural", "es-AR-TomasNeural"),
    "es-BO": ("es-BO-SofiaNeural", "es-BO-MarceloNeural"),
    "es-CL": ("es-CL-CatalinaNeural", "es-CL-LorenzoNeural"),
    "es-CO": ("es-CO-SalomeNeural", "es-CO-GonzaloNeural"),
    "es-CR": ("es-CR-MariaNeural", "es-CR-JuanNeural"),
    "es-CU": ("es-CU-BelkysNeural", "es-CU-ManuelNeural"),
    "es-DO": ("es-DO-RamonaNeural", "es-DO-EmilioNeural"),
    "es-EC": ("es-EC-AndreaNeural", "es-EC-LuisNeural"),
    "es-GQ": ("es-GQ-TeresaNeural", "es-GQ-JavierNeural"),
    "es-GT": ("es-GT-MartaNeural", "es-GT-AndresNeural"),
    "es-HN": ("es-HN-KarlaNeural", "es-HN-CarlosNeural"),
    "es-NI": ("es-NI-YolandaNeural", "es-NI-FedericoNeural"),
    "es-PA": ("es-PA-MargaritaNeural", "es-PA-RobertoNeural"),
    "es-PE": ("es-PE-CamilaNeural", "es-PE-AlexNeural"),
    "es-PR": ("es-PR-KarinaNeural", "es-PR-VictorNeural"),
    "es-PY": ("es-PY-TaniaNeural", "es-PY-MarioNeural"),
    "es-SV": ("es-SV-LorenaNeural", "es-SV-RodrigoNeural"),
    "es-US": ("es-US-PalomaNeural", "es-US-AlonsoNeural"),
    "es-UY": ("es-UY-ValentinaNeural", "es-UY-MateoNeural"),
    "es-VE": ("es-VE-PaolaNeural", "es-VE-SebastianNeural"),
    "et-EE": ("et-EE-AnuNeural", "et-EE-KertNeural"),
    "fa-IR": ("fa-IR-DilaraNeural", "fa-IR-FaridNeural"),
    "fr-BE": ("fr-BE-CharlineNeural", "fr-BE-GerardNeural"),
    "fr-CH": ("fr-CH-ArianeNeural", "fr-CH-FabriceNeural"),
    "ga-IE": ("ga-IE-OrlaNeural", "ga-IE-ColmNeural"),
    "gl-ES": ("gl-ES-SabelaNeural", "gl-ES-RoiNeural"),
    "gu-IN": ("gu-IN-DhwaniNeural", "gu-IN-NiranjanNeural"),
    "he-IL": ("he-IL-HilaNeural", "he-IL-AvriNeural"),
    "hr-HR": ("hr-HR-GabrijelaNeural", "hr-HR-SreckoNeural"),
    "is-IS": ("is-IS-GudrunNeural", "is-IS-GunnarNeural"),
    "jv-ID": ("jv-ID-SitiNeural", "jv-ID-DimasNeural"),
    "ka-GE": ("ka-GE-EkaNeural", "ka-GE-GiorgiNeural"),
    "kk-KZ": ("kk-KZ-AigulNeural", "kk-KZ-DauletNeural"),
    "km-KH": ("km-KH-SreymomNeural", "km-KH-PisethNeural"),
    "kn-IN": ("kn-IN-SapnaNeural", "kn-IN-GaganNeural"),
    "lo-LA": ("lo-LA-KeomanyNeural", "lo-LA-ChanthavongNeural"),
    "lt-LT": ("lt-LT-OnaNeural", "lt-LT-LeonasNeural"),
    "lv-LV": ("lv-LV-EveritaNeural", "lv-LV-NilsNeural"),
    "mk-MK": ("mk-MK-MarijaNeural", "mk-MK-AleksandarNeural"),
    "ml-IN": ("ml-IN-SobhanaNeural", "ml-IN-MidhunNeural"),
    "mn-MN": ("mn-MN-YesuiNeural", "mn-MN-BataaNeural"),
    "mr-IN": ("mr-IN-AarohiNeural", "mr-IN-ManoharNeural"),
    "mt-MT": ("mt-MT-GraceNeural", "mt-MT-JosephNeural"),
    "my-MM": ("my-MM-NilarNeural", "my-MM-ThihaNeural"),
    "ne-NP": ("ne-NP-HemkalaNeural", "ne-NP-SagarNeural"),
    "nl-BE": ("nl-BE-DenaNeural", "nl-BE-ArnaudNeural"),
    "ps-AF": ("ps-AF-LatifaNeural", "ps-AF-GulNawazNeural"),
    "si-LK": ("si-LK-ThiliniNeural", "si-LK-SameeraNeural"),
    "sk-SK": ("sk-SK-ViktoriaNeural", "sk-SK-LukasNeural"),
    "sl-SI": ("sl-SI-PetraNeural", "sl-SI-RokNeural"),
    "so-SO": ("so-SO-UbaxNeural", "so-SO-MuuseNeural"),
    "sq-AL": ("sq-AL-AnilaNeural", "sq-AL-IlirNeural"),
    "sr-RS": ("sr-RS-SophieNeural", "sr-RS-NicholasNeural"),
    "su-ID": ("su-ID-TutiNeural", "su-ID-JajangNeural"),
    "sw-KE": ("sw-KE-ZuriNeural", "sw-KE-RafikiNeural"),
    "sw-TZ": ("sw-TZ-RehemaNeural", "sw-TZ-DaudiNeural"),
    "ta-IN": ("ta-IN-PallaviNeural", "ta-IN-ValluvarNeural"),
    "ta-LK": ("ta-LK-SaranyaNeural", "ta-LK-KumarNeural"),
    "ta-MY": ("ta-MY-KaniNeural", "ta-MY-SuryaNeural"),
    "ta-SG": ("ta-SG-VenbaNeural", "ta-SG-AnbuNeural"),
    "te-IN": ("te-IN-ShrutiNeural", "te-IN-MohanNeural"),
    "ur-IN": ("ur-IN-GulNeural", "ur-IN-AamirNeural"),
    "ur-PK": ("ur-PK-UzmaNeural", "ur-PK-AsadNeural"),
    "uz-UZ": ("uz-UZ-MadinaNeural", "uz-UZ-SardorNeural"),
    "zu-ZA": ("zu-ZA-ThandoNeural", "zu-ZA-ThembaNeural"),
}
EDGE_TTS_LANGUAGE_LOCALE = {
    "en": "en-US", "vi": "vi-VN", "ja": "ja-JP", "ko": "ko-KR",
    "zh": "zh-CN", "hi": "hi-IN", "th": "th-TH", "fil": "fil-PH",
    "tl": "fil-PH", "id": "id-ID", "ms": "ms-MY", "fr": "fr-FR",
    "de": "de-DE", "es": "es-ES", "it": "it-IT", "pt": "pt-PT",
    "ar": "ar-SA", "tr": "tr-TR", "ru": "ru-RU", "uk": "uk-UA",
    "pl": "pl-PL", "nl": "nl-NL", "sv": "sv-SE", "da": "da-DK",
    "nb": "nb-NO", "no": "nb-NO", "fi": "fi-FI", "el": "el-GR",
    "cs": "cs-CZ", "hu": "hu-HU", "ro": "ro-RO", "af": "af-ZA",
    "am": "am-ET", "az": "az-AZ", "bg": "bg-BG", "bn": "bn-BD",
    "bs": "bs-BA", "ca": "ca-ES", "cy": "cy-GB", "et": "et-EE",
    "fa": "fa-IR", "ga": "ga-IE", "gl": "gl-ES", "gu": "gu-IN",
    "he": "he-IL", "hr": "hr-HR", "is": "is-IS", "jv": "jv-ID",
    "ka": "ka-GE", "kk": "kk-KZ", "km": "km-KH", "kn": "kn-IN",
    "lo": "lo-LA", "lt": "lt-LT", "lv": "lv-LV", "mk": "mk-MK",
    "ml": "ml-IN", "mn": "mn-MN", "mr": "mr-IN", "mt": "mt-MT",
    "my": "my-MM", "ne": "ne-NP", "ps": "ps-AF", "si": "si-LK",
    "sk": "sk-SK", "sl": "sl-SI", "so": "so-SO", "sq": "sq-AL",
    "sr": "sr-RS", "su": "su-ID", "sw": "sw-KE", "ta": "ta-IN",
    "te": "te-IN", "ur": "ur-PK", "uz": "uz-UZ", "zu": "zu-ZA",
    "nn": "nb-NO", "iw": "he-IL", "in": "id-ID", "jw": "jv-ID",
    "sh": "sr-RS", "mo": "ro-RO", "sm": "sm-WS",
}
SPEECH_LOCALE_RE = re.compile(
    r"^[A-Za-z]{2,3}(?:-[A-Za-z]{4})?(?:-(?:[A-Za-z]{2}|\d{3}))?"
    r"(?:-[A-Za-z0-9]{5,8}|-\d[A-Za-z0-9]{3})*$")


def normalize_speech_locale(value, fallback="en-US"):
    """Canonical BCP-47-ish locale, or '' for an invalid supplied value."""
    loc = str(value or "").replace("_", "-").strip()
    if not loc:
        return fallback
    if not SPEECH_LOCALE_RE.match(loc):
        return ""
    parts = loc.split("-")
    out = [parts[0].lower()]
    for part in parts[1:]:
        if len(part) == 4 and part.isalpha():
            out.append(part.title())       # script, e.g. Hans
        elif len(part) == 2 and part.isalpha():
            out.append(part.upper())       # region, e.g. VN/GB
        else:
            out.append(part)
    return "-".join(out)


# Nearest-accent overrides: where the language-default locale would be
# geographically wrong for a country (Angola/Mozambique Portuguese is
# European, not Brazilian; francophone Africa -> fr-FR; anglophone
# Caribbean -> en-US; non-exact Arabic -> nearest Arabic locale).
# Mirrored in index.html (VA_NEAREST_OVERRIDES); parity is test-checked.
NEAREST_LOCALE_OVERRIDES = {
    "pt-AO": "pt-PT", "pt-MZ": "pt-PT", "pt-CV": "pt-PT",
    "pt-GW": "pt-PT", "pt-ST": "pt-PT", "pt-TL": "pt-PT",
    "es-BZ": "es-MX", "es-PH": "es-ES", "es-AD": "es-ES",
    "fr-SN": "fr-FR", "fr-CI": "fr-FR", "fr-ML": "fr-FR",
    "fr-BF": "fr-FR", "fr-NE": "fr-FR", "fr-TD": "fr-FR",
    "fr-CM": "fr-FR", "fr-GA": "fr-FR", "fr-CG": "fr-FR",
    "fr-CD": "fr-FR", "fr-MG": "fr-FR", "fr-DJ": "fr-FR",
    "fr-KM": "fr-FR", "fr-MR": "fr-FR", "fr-TG": "fr-FR",
    "fr-BJ": "fr-FR", "fr-GN": "fr-FR", "fr-CF": "fr-FR",
    "fr-MC": "fr-FR", "fr-LU": "fr-FR", "fr-AD": "fr-FR",
    "fr-MU": "fr-FR", "fr-SC": "fr-FR", "fr-VU": "fr-FR",
    "fr-HT": "fr-FR", "fr-GP": "fr-FR", "fr-MQ": "fr-FR",
    "fr-GF": "fr-FR", "fr-RE": "fr-FR", "fr-YT": "fr-FR",
    "fr-BL": "fr-FR", "fr-MF": "fr-FR", "fr-PF": "fr-FR",
    "fr-NC": "fr-FR", "fr-WF": "fr-FR", "fr-PM": "fr-FR",
    "en-JM": "en-US", "en-TT": "en-US", "en-BB": "en-US",
    "en-BS": "en-US", "en-BZ": "en-US", "en-GY": "en-US",
    "en-AG": "en-US", "en-DM": "en-US", "en-GD": "en-US",
    "en-KN": "en-US", "en-LC": "en-US", "en-VC": "en-US",
    "en-AI": "en-US", "en-AW": "en-US", "en-BM": "en-US",
    "en-KY": "en-US", "en-MS": "en-US", "en-TC": "en-US",
    "en-VG": "en-US", "en-VI": "en-US", "en-PR": "en-US",
    "en-GU": "en-US", "en-AS": "en-US", "en-MP": "en-US",
    "en-UM": "en-US", "en-FJ": "en-AU", "en-PG": "en-AU",
    "en-SB": "en-AU", "en-VU": "en-AU", "en-WS": "en-NZ",
    "en-TO": "en-NZ", "en-KI": "en-AU", "en-FM": "en-US",
    "en-MH": "en-US", "en-PW": "en-US", "en-NR": "en-AU",
    "en-TV": "en-AU", "en-CK": "en-NZ", "en-NU": "en-NZ",
    "en-TK": "en-NZ", "en-MU": "en-GB", "en-SC": "en-GB",
    "en-MT": "en-GB", "en-CY": "en-GB", "en-GI": "en-GB",
    "en-IM": "en-GB", "en-JE": "en-GB", "en-GG": "en-GB",
    "en-FK": "en-GB", "en-SH": "en-GB", "en-BW": "en-ZA",
    "en-NA": "en-ZA", "en-ZM": "en-ZA", "en-ZW": "en-ZA",
    "en-MW": "en-ZA", "en-LS": "en-ZA", "en-SZ": "en-ZA",
    "en-UG": "en-KE", "en-RW": "en-KE", "en-SS": "en-KE",
    "en-LR": "en-NG", "en-SL": "en-NG", "en-GM": "en-NG",
    "en-CM": "en-NG", "en-PK": "en-IN", "en-BD": "en-IN",
    "en-LK": "en-IN", "en-NP": "en-IN", "en-BT": "en-IN",
    "en-MV": "en-IN", "en-MY": "en-SG", "en-BN": "en-SG",
    "ar-PS": "ar-JO", "ar-SD": "ar-EG", "ar-MR": "ar-MA",
    "ar-KM": "ar-SA", "ar-DJ": "ar-SA", "ar-ER": "ar-SA",
    "ar-EH": "ar-MA", "ar-SO": "ar-SA", "ar-TD": "ar-LY",
    "zh-MO": "zh-HK", "zh-SG": "zh-CN", "zh-MY": "zh-CN",
    "ko-KP": "ko-KR", "sq-XK": "sq-AL", "ro-MD": "ro-RO",
    "sr-ME": "sr-RS", "hr-BA": "hr-HR", "de-LI": "de-CH",
    "de-LU": "de-DE", "nl-AW": "nl-NL", "nl-CW": "nl-NL",
    "nl-SX": "nl-NL", "nl-BQ": "nl-NL", "sv-AX": "sv-SE",
    "sv-FI": "sv-SE", "ms-BN": "ms-MY", "ms-SG": "ms-MY",
    "ta-LK": "ta-LK", "ur-AF": "ur-PK", "fa-AF": "fa-IR",
    "ps-PK": "ps-AF", "bn-BD": "bn-BD", "ca-AD": "ca-ES",
    "el-CY": "el-GR", "it-SM": "it-IT", "it-VA": "it-IT",
    "it-CH": "it-IT", "da-GL": "da-DK", "da-FO": "da-DK",
    "no-BV": "nb-NO", "nn-NO": "nb-NO", "sm-AS": "sm-WS",
    "sm-WS": "sm-WS",
}
# Primary locale per country/territory (250 ISO regions + Kosovo),
# generated with the same ICU likely-subtags logic index.html uses
# (vaPrimaryLocaleForRegion + VA_PRIMARY_LOCALE overrides), so backend
# coverage counts and the frontend selector agree.
COUNTRY_PRIMARY_LOCALE = {
    "AD": "ca-AD", "AE": "ar-AE", "AF": "ps-AF", "AG": "en-AG", "AI": "en-AI", "AL": "sq-AL",
    "AM": "hy-AM", "AO": "pt-AO", "AQ": "en-AQ", "AR": "es-AR", "AS": "sm-AS", "AT": "de-AT",
    "AU": "en-AU", "AW": "nl-AW", "AX": "sv-AX", "AZ": "az-AZ", "BA": "bs-BA", "BB": "en-BB",
    "BD": "bn-BD", "BE": "nl-BE", "BF": "fr-BF", "BG": "bg-BG", "BH": "ar-BH", "BI": "rn-BI",
    "BJ": "fr-BJ", "BL": "fr-BL", "BM": "en-BM", "BN": "ms-BN", "BO": "es-BO", "BQ": "pap-BQ",
    "BR": "pt-BR", "BS": "en-BS", "BT": "dz-BT", "BV": "no-BV", "BW": "en-BW", "BY": "be-BY",
    "BZ": "en-BZ", "CA": "en-CA", "CC": "ms-CC", "CD": "fr-CD", "CF": "sg-CF", "CG": "fr-CG",
    "CH": "de-CH", "CI": "fr-CI", "CK": "en-CK", "CL": "es-CL", "CM": "fr-CM", "CN": "zh-CN",
    "CO": "es-CO", "CR": "es-CR", "CU": "es-CU", "CV": "pt-CV", "CW": "pap-CW", "CX": "en-CX",
    "CY": "el-CY", "CZ": "cs-CZ", "DE": "de-DE", "DJ": "fr-DJ", "DK": "da-DK", "DM": "en-DM",
    "DO": "es-DO", "DZ": "ar-DZ", "EC": "es-EC", "EE": "et-EE", "EG": "ar-EG", "EH": "ar-EH",
    "ER": "ti-ER", "ES": "es-ES", "ET": "am-ET", "FI": "fi-FI", "FJ": "en-FJ", "FK": "en-FK",
    "FM": "en-FM", "FO": "fo-FO", "FR": "fr-FR", "GA": "fr-GA", "GB": "en-GB", "GD": "en-GD",
    "GE": "ka-GE", "GF": "fr-GF", "GG": "en-GG", "GH": "en-GH", "GI": "en-GI", "GL": "kl-GL",
    "GM": "en-GM", "GN": "fr-GN", "GP": "fr-GP", "GQ": "es-GQ", "GR": "el-GR", "GS": "en-GS",
    "GT": "es-GT", "GU": "en-GU", "GW": "pt-GW", "GY": "en-GY", "HK": "zh-HK", "HM": "en-HM",
    "HN": "es-HN", "HR": "hr-HR", "HT": "ht-HT", "HU": "hu-HU", "ID": "id-ID", "IE": "en-IE",
    "IL": "he-IL", "IM": "en-IM", "IN": "hi-IN", "IO": "en-IO", "IQ": "ar-IQ", "IR": "fa-IR",
    "IS": "is-IS", "IT": "it-IT", "JE": "en-JE", "JM": "en-JM", "JO": "ar-JO", "JP": "ja-JP",
    "KE": "en-KE", "KG": "ky-KG", "KH": "km-KH", "KI": "en-KI", "KM": "ar-KM", "KN": "en-KN",
    "KP": "ko-KP", "KR": "ko-KR", "KW": "ar-KW", "KY": "en-KY", "KZ": "kk-KZ", "LA": "lo-LA",
    "LB": "ar-LB", "LC": "en-LC", "LI": "de-LI", "LK": "si-LK", "LR": "en-LR", "LS": "st-LS",
    "LT": "lt-LT", "LU": "lb-LU", "LV": "lv-LV", "LY": "ar-LY", "MA": "ar-MA", "MC": "fr-MC",
    "MD": "ro-MD", "ME": "sr-ME", "MF": "fr-MF", "MG": "mg-MG", "MH": "en-MH", "MK": "mk-MK",
    "ML": "bm-ML", "MM": "my-MM", "MN": "mn-MN", "MO": "zh-MO", "MP": "en-MP", "MQ": "fr-MQ",
    "MR": "ar-MR", "MS": "en-MS", "MT": "mt-MT", "MU": "fr-MU", "MV": "dv-MV", "MW": "en-MW",
    "MX": "es-MX", "MY": "ms-MY", "MZ": "pt-MZ", "NA": "af-NA", "NC": "fr-NC", "NE": "ha-NE",
    "NF": "en-NF", "NG": "en-NG", "NI": "es-NI", "NL": "nl-NL", "NO": "nb-NO", "NP": "ne-NP",
    "NR": "en-NR", "NU": "en-NU", "NZ": "en-NZ", "OM": "ar-OM", "PA": "es-PA", "PE": "es-PE",
    "PF": "fr-PF", "PG": "tpi-PG", "PH": "fil-PH", "PK": "ur-PK", "PL": "pl-PL", "PM": "fr-PM",
    "PN": "en-PN", "PR": "es-PR", "PS": "ar-PS", "PT": "pt-PT", "PW": "pau-PW", "PY": "gn-PY",
    "QA": "ar-QA", "RE": "fr-RE", "RO": "ro-RO", "RS": "sr-RS", "RU": "ru-RU", "RW": "rw-RW",
    "SA": "ar-SA", "SB": "en-SB", "SC": "fr-SC", "SD": "ar-SD", "SE": "sv-SE", "SG": "en-SG",
    "SH": "en-SH", "SI": "sl-SI", "SJ": "nb-SJ", "SK": "sk-SK", "SL": "en-SL", "SM": "it-SM",
    "SN": "wo-SN", "SO": "so-SO", "SR": "nl-SR", "SS": "ar-SS", "ST": "pt-ST", "SV": "es-SV",
    "SX": "en-SX", "SY": "ar-SY", "SZ": "en-SZ", "TC": "en-TC", "TD": "ar-TD", "TF": "fr-TF",
    "TG": "fr-TG", "TH": "th-TH", "TJ": "tg-TJ", "TK": "tkl-TK", "TL": "pt-TL", "TM": "tk-TM",
    "TN": "ar-TN", "TO": "to-TO", "TR": "tr-TR", "TT": "en-TT", "TV": "tvl-TV", "TW": "zh-TW",
    "TZ": "sw-TZ", "UA": "uk-UA", "UG": "sw-UG", "UM": "en-UM", "US": "en-US", "UY": "es-UY",
    "UZ": "uz-UZ", "VA": "it-VA", "VC": "en-VC", "VE": "es-VE", "VG": "en-VG", "VI": "en-VI",
    "VN": "vi-VN", "VU": "bi-VU", "WF": "fr-WF", "WS": "sm-WS", "XK": "sq-XK", "YE": "ar-YE",
    "YT": "fr-YT", "ZA": "en-ZA", "ZM": "en-ZM", "ZW": "sn-ZW",
}

VOICE_NAME_RE = re.compile(
    r"^[A-Za-z]{2,3}(?:-[A-Za-z]{4})?-[A-Za-z]{2}-"
    r"[A-Za-z0-9][A-Za-z0-9:._-]*$")
_VOICE_CATALOG_CACHE = {"voices": None, "fetched_epoch": 0.0,
                        "fetched_at": "", "source": "bundled",
                        "error": "", "ok": False,
                        "azure_configured": False}
_VOICE_CATALOG_LOCK = threading.Lock()
VOICE_CATALOG_TTL_SECONDS = 24 * 3600
VOICE_CATALOG_RETRY_SECONDS = 300


def _locale_region(locale):
    parts = str(locale or "").split("-")
    region = ""
    for part in parts[1:]:
        if len(part) == 2 and part.isalpha():
            region = part.upper()
    return region


def _voice_record(provider, voice_id, locale, gender,
                  display_name="", source="bundled"):
    locale = normalize_speech_locale(locale) or str(locale or "")
    short = voice_id[len(locale) + 1:] if voice_id.startswith(locale + "-") \
        else voice_id
    multilingual = "multilingual" in voice_id.lower()
    return {"provider": provider, "voice_id": voice_id,
            "name": short, "display_name": display_name or short,
            "locale": locale, "region": _locale_region(locale),
            "gender": "Male" if str(gender).lower().startswith("m")
            else "Female",
            "multilingual": multilingual,
            # The record's own locale is this voice's home locale;
            # multilingual voices are labelled as such in the UI and
            # are never presented as native for other locales.
            "exact_native": True,
            "catalog_source": source}


def bundled_voice_records():
    records = []
    for locale, (female, male) in EDGE_TTS_VOICES.items():
        records.append(_voice_record("edge", female, locale, "Female"))
        records.append(_voice_record("edge", male, locale, "Male"))
    return records


def azure_speech_config():
    """(key, region) for optional Azure Speech; ('', '') when unset.
    Speech-only .env integration, not an Engine provider (the Azure
    OpenAI Engine slot was removed). Key is never logged."""
    key = clean_env("AZURE_SPEECH_KEY")
    region = clean_env("AZURE_SPEECH_REGION").lower()
    if not key or not re.fullmatch(r"[a-z0-9-]{2,40}", region or ""):
        return "", ""
    return key, region


def _fetch_edge_voice_records():
    import asyncio
    import edge_tts  # type: ignore
    voices = asyncio.run(asyncio.wait_for(edge_tts.list_voices(),
                                          timeout=10))
    records = []
    for v in voices or []:
        voice_id = str(v.get("ShortName") or "").strip()
        locale = str(v.get("Locale") or "").strip()
        if not voice_id or not locale or not VOICE_NAME_RE.match(voice_id):
            continue
        records.append(_voice_record(
            "edge", voice_id, locale, v.get("Gender") or "",
            str(v.get("FriendlyName") or v.get("DisplayName") or ""),
            source="live"))
    if not records:
        raise RuntimeError("edge-tts returned an empty voice catalog")
    return records


def _fetch_azure_voice_records(key, region):
    resp = httpx.get(
        f"https://{region}.tts.speech.microsoft.com"
        "/cognitiveservices/voices/list",
        headers={"Ocp-Apim-Subscription-Key": key}, timeout=10)
    if resp.status_code != 200:
        raise RuntimeError(
            f"Azure Speech voices list failed: HTTP {resp.status_code}")
    records = []
    for v in resp.json() or []:
        voice_id = str(v.get("ShortName") or "").strip()
        locale = str(v.get("Locale") or "").strip()
        if not voice_id or not locale or not VOICE_NAME_RE.match(voice_id):
            continue
        records.append(_voice_record(
            "azure", voice_id, locale, v.get("Gender") or "",
            str(v.get("DisplayName") or v.get("LocalName") or ""),
            source="live"))
    if not records:
        raise RuntimeError("Azure Speech returned an empty voice catalog")
    return records


_VOICE_CATALOG_REFRESHING = {"on": False}


def _refresh_voice_catalog_bg():
    with _VOICE_CATALOG_LOCK:
        if _VOICE_CATALOG_REFRESHING["on"]:
            return
        _VOICE_CATALOG_REFRESHING["on"] = True

    def _run():
        try:
            get_voice_catalog(force=True)
        except Exception:
            pass
        finally:
            with _VOICE_CATALOG_LOCK:
                _VOICE_CATALOG_REFRESHING["on"] = False
    threading.Thread(target=_run, daemon=True).start()


def get_voice_catalog(force=False):
    """Merged server voice catalog: live Edge (+ optional Azure) over
    the bundled catalog, cached 24h; bundled alone when offline. The
    returned dict names its source plainly (live|bundled).

    Latency (Hoang, Dec 26: voice delay 3s): never block speech on
    the live catalog fetch (up to 10s). Empty/stale cache returns
    the bundled (or stale) catalog immediately and refreshes live
    in the background; only force=True fetches synchronously."""
    now = time.time()
    with _VOICE_CATALOG_LOCK:
        cache = _VOICE_CATALOG_CACHE
        ttl = VOICE_CATALOG_TTL_SECONDS if cache["ok"] \
            else VOICE_CATALOG_RETRY_SECONDS
        fresh = cache["voices"] is not None \
            and now - cache["fetched_epoch"] < ttl
        snapshot = dict(cache)
    if not force:
        if fresh:
            return snapshot
        _refresh_voice_catalog_bg()
        if snapshot["voices"] is not None:
            return snapshot
        voices = sorted(bundled_voice_records(),
                        key=lambda r: (r["locale"], r["provider"],
                                       r["gender"], r["voice_id"]))
        return {"voices": voices, "fetched_epoch": 0.0,
                "fetched_at": "", "source": "bundled",
                "error": "", "ok": False,
                "azure_configured": bool(azure_speech_config()[0])}
    merged = {(r["provider"], r["voice_id"]): r
              for r in bundled_voice_records()}
    errors = []
    live_ok = False
    try:
        for rec in _fetch_edge_voice_records():
            merged[(rec["provider"], rec["voice_id"])] = rec
        live_ok = True
    except Exception as e:
        errors.append(f"live Edge catalog unavailable ({e}); "
                      "using the bundled catalog")
    key, region = azure_speech_config()
    if key:
        try:
            for rec in _fetch_azure_voice_records(key, region):
                merged[(rec["provider"], rec["voice_id"])] = rec
            live_ok = True
        except Exception as e:
            errors.append(_redact_secrets(
                f"Azure Speech catalog unavailable ({e})"))
    voices = sorted(merged.values(),
                    key=lambda r: (r["locale"], r["provider"],
                                   r["gender"], r["voice_id"]))
    result = {"voices": voices, "fetched_epoch": now,
              "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
              "source": "live" if live_ok else "bundled",
              "error": "; ".join(errors), "ok": live_ok,
              "azure_configured": bool(key)}
    with _VOICE_CATALOG_LOCK:
        _VOICE_CATALOG_CACHE.update(result)
    if errors:
        log_console("AUDIO", "Voice catalog: " + result["error"])
    return dict(result)


def _reset_voice_catalog_cache():
    with _VOICE_CATALOG_LOCK:
        _VOICE_CATALOG_CACHE.update(
            {"voices": None, "fetched_epoch": 0.0, "fetched_at": "",
             "source": "bundled", "error": "", "ok": False,
             "azure_configured": False})


def nearest_locale_for(locale, catalog_locales):
    """Nearest same-language catalog locale for a requested locale,
    or '' when the language has no neural voice at all (never a
    silent en-US substitute for an unmapped language)."""
    loc = normalize_speech_locale(locale) or ""
    if not loc:
        return ""
    if loc in catalog_locales:
        return loc
    override = NEAREST_LOCALE_OVERRIDES.get(loc)
    if override and override in catalog_locales:
        return override
    lang = loc.split("-")[0].lower()
    lang = {"tl": "fil", "iw": "he", "in": "id", "jw": "jv",
            "nn": "nb", "no": "nb"}.get(lang, lang)
    default = EDGE_TTS_LANGUAGE_LOCALE.get(lang) or \
        EDGE_TTS_LANGUAGE_LOCALE.get(loc.split("-")[0].lower())
    if default and default in catalog_locales:
        return default
    same = sorted(l for l in catalog_locales
                  if l.split("-")[0].lower() == lang)
    return same[0] if same else ""


def _pick_catalog_record(records, locale, gender, strict_gender=False):
    """Best record for a locale+gender: bundled persona voice first
    (Aria/Sonia/HoaiMy...), then Edge before Azure, non-multilingual
    before multilingual, then name. strict_gender=True returns None
    when the locale has no voice of the requested gender (a female
    voice is never silently presented as the male option, or the
    reverse) -- that is what guarantees a real male AND female
    option for every country."""
    bundled = EDGE_TTS_VOICES.get(locale, ())
    want_male = str(gender).lower().startswith("m")
    bundled_name = bundled[1] if want_male and len(bundled) > 1 else \
        (bundled[0] if bundled else "")

    def sort_key(r):
        return (0 if r["voice_id"] == bundled_name else 1,
                0 if (r["gender"] == "Male") == want_male else 1,
                0 if r["provider"] == "edge" else 1,
                1 if r["multilingual"] else 0,
                r["voice_id"])
    pool = [r for r in records if r["locale"] == locale]
    if strict_gender:
        pool = [r for r in pool if (r["gender"] == "Male") == want_male]
    return sorted(pool, key=sort_key)[0] if pool else None


def _nearest_locale_for_gender(locale, gender, voices):
    """Nearest same-language catalog locale that actually has a
    voice of the requested gender, or '' (curated override and
    language default first, then sorted locales)."""
    loc = normalize_speech_locale(locale) or ""
    lang = loc.split("-")[0].lower()
    lang = {"tl": "fil", "iw": "he", "in": "id", "jw": "jv",
            "nn": "nb", "no": "nb"}.get(lang, lang)
    locales = {r["locale"] for r in voices}
    candidates = []
    for cand in (NEAREST_LOCALE_OVERRIDES.get(loc),
                 EDGE_TTS_LANGUAGE_LOCALE.get(lang)):
        if cand and cand not in candidates:
            candidates.append(cand)
    candidates += sorted(l for l in locales
                         if l.split("-")[0].lower() == lang
                         and l not in candidates)
    for cand in candidates:
        if cand == loc:
            continue
        if _pick_catalog_record(voices, cand, gender,
                                strict_gender=True):
            return cand
    return ""


def resolve_server_voice(locale, gender="female", voices=None,
                         strict_gender=False):
    """Resolve a requested locale to a real server voice.
    Tier: exact (native locale voice) | nearest (same language,
    another country, labelled) | none (no neural voice for the
    language; language-only/simulated fallbacks decide in the job).
    With strict_gender, an exact locale that only has the other
    gender resolves to the nearest same-language locale with the
    requested gender (labelled nearest), never to the wrong gender
    presented as this country's male/female option."""
    loc = normalize_speech_locale(locale) or "en-US"
    if voices is None:
        voices = get_voice_catalog()["voices"]
    catalog_locales = {r["locale"] for r in voices}
    if loc in catalog_locales:
        rec = _pick_catalog_record(voices, loc, gender,
                                   strict_gender=strict_gender)
        if rec:
            return {"tier": "exact", "requested_locale": loc,
                    "voice_locale": loc, "record": rec}
        near = _nearest_locale_for_gender(loc, gender, voices)
        if near:
            return {"tier": "nearest", "requested_locale": loc,
                    "voice_locale": near,
                    "record": _pick_catalog_record(
                        voices, near, gender, strict_gender=True)}
        return {"tier": "none", "requested_locale": loc,
                "voice_locale": "", "record": None}
    near = nearest_locale_for(loc, catalog_locales)
    if near:
        rec = _pick_catalog_record(voices, near, gender,
                                   strict_gender=strict_gender)
        if rec:
            return {"tier": "nearest", "requested_locale": loc,
                    "voice_locale": near, "record": rec}
        near = _nearest_locale_for_gender(loc, gender, voices)
        if near:
            return {"tier": "nearest", "requested_locale": loc,
                    "voice_locale": near,
                    "record": _pick_catalog_record(
                        voices, near, gender, strict_gender=True)}
    return {"tier": "none", "requested_locale": loc,
            "voice_locale": "", "record": None}


def speech_coverage(voices):
    """Honest country coverage from catalog + country registry."""
    catalog_locales = {r["locale"] for r in voices}
    catalog_regions = {_locale_region(l) for l in catalog_locales}
    exact = nearest = other = 0
    exact_genders = {}
    for r in voices:
        exact_genders.setdefault(r["region"], set()).add(r["gender"])
    exact_female = exact_male = exact_pair = 0
    for region, primary in COUNTRY_PRIMARY_LOCALE.items():
        if region in catalog_regions:
            exact += 1
        elif nearest_locale_for(primary, catalog_locales):
            nearest += 1
        else:
            other += 1
        genders = exact_genders.get(region, set())
        if "Female" in genders:
            exact_female += 1
        if "Male" in genders:
            exact_male += 1
        if {"Female", "Male"} <= genders:
            exact_pair += 1
    total = len(COUNTRY_PRIMARY_LOCALE)
    return {"countries_total": total,
            "exact_countries": exact, "nearest_countries": nearest,
            "language_only_or_none_countries": other,
            # Every country offers BOTH a female and a male option:
            # exact where the catalog has that gender, otherwise a
            # labelled nearest-accent or language-only/simulated
            # option of that gender (selector completion).
            "exact_female_countries": exact_female,
            "exact_male_countries": exact_male,
            "exact_pair_countries": exact_pair,
            "male_female_option_countries": total,
            "pair_completed_countries": total - exact_pair,
            "catalog_locales": len(catalog_locales),
            "catalog_voices": len(voices)}


def find_catalog_voice(provider, voice_id, voices=None):
    if voices is None:
        voices = get_voice_catalog()["voices"]
    if provider:
        return next((r for r in voices if r["provider"] == provider
                     and r["voice_id"] == voice_id), None)
    matches = [r for r in voices if r["voice_id"] == voice_id]
    matches.sort(key=lambda r: 0 if r["provider"] == "edge" else 1)
    return matches[0] if matches else None

def resolve_media_voice(value):
    """Resolve a Video/Audio country-language voice pick.

    Accepts '' (sheet voice / none), a saved voice-profile/style id,
    default/aria/helio/maya1, or a real server country voice
    (server:voice:<provider>:<name>, server:nearest:<locale>:<spec>,
    server:locale:<locale>[:female|male]). Returns (info, error);
    info names label/locale/gender/tier so dialogue direction and
    stored messages carry the associated country language, never a
    silent browser/default substitute. A clone profile keeps its
    exact sample; a style keeps its Maya1 design."""
    raw = (value or "").strip()
    if not raw:
        return None, None
    prof = next((p for p in load_voice_profiles()
                 if str(p.get("id")) == raw), None)
    if prof:
        style = prof.get("kind") == "style"
        return {"voice_id": raw, "profile_id": raw,
                "label": prof.get("name", raw),
                "locale": normalize_speech_locale(
                    prof.get("language") or prof.get("locale") or "",
                    fallback="") or "",
                "gender": "", "tier": "style" if style else "profile",
                "kind": "style" if style else "clone"}, None
    low = raw.lower()
    if low in ("default", "aria", "helio", "server:default",
               "server:aria", "server:helio"):
        persona = low.split(":")[-1]
        locale = "en-GB" if persona == "helio" else "en-US"
        return {"voice_id": raw, "profile_id": "",
                "label": SPEECH_VOICES[persona][0], "locale": locale,
                "gender": "male" if persona == "helio" else "female",
                "tier": "exact", "kind": "persona"}, None
    if low == "maya1":
        return {"voice_id": raw, "profile_id": "",
                "label": "Maya1 expressive (voice design)",
                "locale": "", "gender": "", "tier": "style",
                "kind": "style"}, None
    if raw.startswith("server:locale:"):
        rest = raw[len("server:locale:"):]
        loc_raw, _, gender = rest.partition(":")
        gender = gender.strip().lower() or "female"
        if gender not in ("female", "male"):
            return None, f"Invalid voice gender '{gender}' — use female or male."
        locale = normalize_speech_locale(loc_raw, fallback="")
        if not locale:
            return None, f"Invalid country language locale '{loc_raw}'."
        resolved = resolve_server_voice(locale, gender, strict_gender=True)
        rec = resolved["record"]
        label = (f"{rec['voice_id']} · {rec['locale']}" if rec else
                 f"{locale} {gender} · language-only/simulated")
        return {"voice_id": raw, "profile_id": "", "label": label,
                "locale": locale, "gender": gender,
                "tier": resolved["tier"], "kind": "server"}, None
    spec = ""
    requested_locale = ""
    if raw.startswith("server:voice:"):
        spec = raw[len("server:voice:"):]
    elif raw.startswith("server:nearest:"):
        requested_locale, _, spec = raw[len("server:nearest:"):].partition(":")
    if spec:
        provider, sep, name = spec.partition(":")
        if not sep or provider not in ("edge", "azure"):
            provider, name = "", spec
        if not VOICE_NAME_RE.match(name or ""):
            return None, f"Invalid server voice '{spec}' — pick a named voice from the country voice list."
        if provider == "azure" and not azure_speech_config()[0]:
            return None, ("Azure Speech is not configured on this server "
                          "(set AZURE_SPEECH_KEY and AZURE_SPEECH_REGION "
                          "in .env); pick an Edge server voice instead.")
        rec = find_catalog_voice(provider, name)
        if not rec:
            return None, f"Unknown server voice '{name}' — it is not in the current server voice catalog."
        locale = normalize_speech_locale(requested_locale, fallback="") \
            or rec["locale"]
        tier = "exact" if rec["locale"] == locale else "nearest"
        return {"voice_id": raw, "profile_id": "",
                "label": f"{rec['voice_id']} · {rec['locale']}",
                "locale": locale,
                "gender": str(rec.get("gender", "")).lower(),
                "tier": tier, "kind": "server"}, None
    return None, (f"Unknown voice '{raw}' — choose a country language "
                  "voice or a saved voice profile.")


def _edge_synthesize(text, voice_id):
    import asyncio
    import edge_tts  # type: ignore

    async def _run():
        comm = edge_tts.Communicate(text, voice=voice_id)
        chunks = []
        async for c in comm.stream():
            if c["type"] == "audio":
                chunks.append(c["data"])
        return b"".join(chunks)
    # Bounded: a hung Edge socket must fall through to the next
    # labelled provider instead of adding unbounded voice delay.
    return asyncio.run(asyncio.wait_for(_run(), timeout=25)) or None


def _azure_synthesize(text, voice_id, locale):
    """Azure Speech REST SSML. Text/attributes are XML-escaped and
    the voice name was validated against the catalog, so no SSML
    injection. The key is sent as a header only, never logged."""
    from xml.sax.saxutils import escape as _xml_escape, quoteattr
    key, region = azure_speech_config()
    if not key:
        raise RuntimeError("Azure Speech is not configured "
                           "(AZURE_SPEECH_KEY/AZURE_SPEECH_REGION).")
    if not VOICE_NAME_RE.match(voice_id or ""):
        raise RuntimeError(f"Invalid Azure voice name '{voice_id}'.")
    ssml = (f"<speak version='1.0' xml:lang={quoteattr(locale)}>"
            f"<voice name={quoteattr(voice_id)}>"
            f"{_xml_escape(text)}</voice></speak>")
    resp = httpx.post(
        f"https://{region}.tts.speech.microsoft.com"
        "/cognitiveservices/v1",
        content=ssml.encode("utf-8"),
        headers={"Ocp-Apim-Subscription-Key": key,
                 "Content-Type": "application/ssml+xml",
                 "X-Microsoft-OutputFormat":
                     "audio-24khz-48kbitrate-mono-mp3",
                 "User-Agent": "AgentBench"},
        timeout=60)
    if resp.status_code != 200 or not resp.content:
        raise RuntimeError(
            f"Azure Speech synthesis failed: HTTP {resp.status_code}")
    return resp.content


def edge_voice_for(voice_id, locale, gender=""):
    """(bundled Edge voice name, locale actually used) for persona +
    accent, from the bundled catalog only. ('', '') when the language
    has no bundled neural voice -- never a silent en-US substitute."""
    loc = normalize_speech_locale(locale) or "en-US"
    used = loc if loc in EDGE_TTS_VOICES else \
        nearest_locale_for(loc, set(EDGE_TTS_VOICES))
    if not used:
        return "", ""
    female, male = EDGE_TTS_VOICES[used]
    want_male = gender == "male" or (not gender and voice_id == "helio")
    return (male if want_male else female), used


# gTTS accent TLDs: only these locales have a real gTTS accent.
# Any other locale must NOT use gTTS with the generic .com TLD --
# that resolves by server geography and masquerades as the selected
# country's accent.
GTTS_ACCENT_TLDS = {
    "en-US": "com", "en-GB": "co.uk", "en-CA": "ca",
    "en-AU": "com.au", "en-IE": "ie", "en-IN": "co.in",
    "en-ZA": "co.za", "en-NG": "com.ng", "fr-CA": "ca",
    "es-MX": "com.mx", "pt-PT": "pt", "pt-BR": "com.br",
}


def gtts_accent_for(locale):
    """gTTS language + explicit accent TLD, or (lang, '') when the
    locale has no explicit gTTS accent TLD."""
    loc = normalize_speech_locale(locale) or "en-US"
    lang = loc.split("-")[0]
    if lang == "fil":
        lang = "tl"
    return lang, GTTS_ACCENT_TLDS.get(loc, "")


def espeak_voice_for(locale):
    """espeak-ng voice name for a locale (aliases where names differ)."""
    loc = normalize_speech_locale(locale) or "en-US"
    return {"zh-CN": "cmn", "zh-TW": "cmn", "zh-HK": "yue",
            "zh-MO": "yue", "fil-PH": "tl", "nb-NO": "nb",
            "pt-BR": "pt-BR", "en-GB": "en-GB"}.get(loc, loc)


VOICE_PROFILES_REL = "data/voice_profiles.json"
SPEECH_JOBS = {}
SPEECH_JOBS_LOCK = threading.Lock()
# Latency cache: identical text+voice+locale+gender replays the
# already-synthesized clip instantly (test voice, greetings,
# repeated replies) instead of re-synthesizing for seconds.
SPEECH_CACHE = {}
SPEECH_CACHE_MAX = 200


def _speech_cache_key(text, server_voice, voice_id, locale, gender):
    import hashlib
    raw = "\x1f".join([text or "", server_voice or "",
                       voice_id or "", locale or "", gender or ""])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
AUDIO_EXTS = (".mp3", ".wav", ".ogg", ".m4a", ".aac", ".flac", ".opus", ".webm")


def load_voice_profiles() -> list:
    try:
        full = safe_path(VOICE_PROFILES_REL)
        if os.path.isfile(full):
            with open(full, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return [_normalize_voice_profile(p) for p in data if isinstance(p, dict)]
    except Exception as e:
        log_console("AUDIO", f"Could not read voice profiles: {e}")
    return []


def _normalize_voice_profile(p: dict) -> dict:
    """Clone semantics (twelfth batch): a profile IS its original sample.
    Preset voice fields are stripped; creations clone the sample and never
    substitute a default voice."""
    p = dict(p)
    for k in ("speaks_with", "preset_voice", "preset"):
        p.pop(k, None)
    # A voice STYLE is designed from a text description (Maya1); it has
    # no sample and must never be treated as a clone or a default voice.
    is_style = (p.get("kind") == "style" or p.get("source") == "maya1-design"
                or bool((p.get("description") or "").strip())
                and not (p.get("sample_path") or p.get("recording_path")))
    p["kind"] = "style" if is_style else "clone"
    if is_style:
        p["source"] = "maya1-design"
        p["description"] = (p.get("description") or "").strip()
        tags = p.get("emotion_tags") or []
        p["emotion_tags"] = [str(t) for t in tags if str(t).strip()][:8] \
            if isinstance(tags, list) else []
        p["voice_id"] = "maya1"
        p["voice_label"] = "🎭 Voice style — designed from description (Maya1)"
        p["recording_path"] = None
        p["sample_path"] = None
    else:
        p["voice_id"] = "clone"
        p["voice_label"] = "Cloned from your original sample"
        p.setdefault("recording_path", p.get("sample_path"))
    p.setdefault("language", "en-US")
    return p


def save_voice_profiles(profiles: list):
    full = safe_path(VOICE_PROFILES_REL)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        json.dump(profiles, f, indent=2)


def seed_voice_profiles():
    """Example profiles (no recordings) so the Audio panel is never empty."""
    try:
        full = safe_path(VOICE_PROFILES_REL)
        if not os.path.exists(full):
            save_voice_profiles([
                {"id": "narrator", "name": "Narrator", "voice_id": "default",
                 "voice_label": "Your voice (default)", "language": "en-US",
                 "recording_path": None, "duration_ms": 0, "size": 0,
                 "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
                {"id": "sofia", "name": "Sofia", "voice_id": "aria",
                 "voice_label": "Aria — warm, friendly (F)", "language": "es-ES",
                 "recording_path": None, "duration_ms": 0, "size": 0,
                 "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
            ])
    except Exception as e:
        log_console("AUDIO", f"Could not seed voice profiles: {e}")


def speech_provider_status() -> dict:
    """Describe the configured TTS provider without exposing any key."""
    try:
        import edge_tts  # noqa: F401  (real import, not find_spec)
        has_edge = True
    except Exception:
        has_edge = False
    try:
        import gtts  # noqa: F401
        has_gtts = True
    except Exception:
        has_gtts = False
    has_espeak = bool(shutil.which("espeak-ng") or shutil.which("espeak"))
    has_genai_key = bool(ENGINE_CONFIG["keys"].get("genai"))
    providers = []
    if azure_speech_config()[0]:
        providers.append("azure")
    if has_edge:
        providers.append("edge-tts")
    if has_gtts:
        providers.append("gTTS")
    if has_genai_key:
        providers.append("genai")
    if has_espeak:
        providers.append("espeak")
    if not providers:
        return {"providers": [], "has_provider": False,
                "error": "No text-to-speech provider is configured. Install edge-tts "
                         "(python -m pip install edge-tts) or set GEMINI_API_KEY to speak text."}
    return {"providers": providers, "has_provider": True, "error": None}


def _run_speech_job(job_id: str):
    """Background worker: synthesise one audio clip with a REAL server
    country voice. Order: exact Edge/Azure neural voice -> nearest
    same-language neural voice (labelled) -> gTTS only with an
    explicit accent TLD -> espeak language voice (language-only) ->
    Gemini prompted accent (simulated, labelled). A language with no
    neural voice never silently becomes en-US. The job always names
    the actual provider + exact voice + locale + tier. Fail-closed:
    no provider / no audio = failed job, never a fake clip and never
    an automatic browser-voice substitute (that is the UI's explicit
    user choice only)."""
    with SPEECH_JOBS_LOCK:
        job = SPEECH_JOBS.get(job_id)
    if not job:
        return
    try:
        status = speech_provider_status()
        if not status["has_provider"]:
            raise RuntimeError(status["error"])
        text = job["text"]
        voice_id = job.get("voice_id", "default")
        locale = normalize_speech_locale(job.get("locale")) or "en-US"
        gender = job.get("gender") or \
            ("male" if voice_id == "helio" else "female")
        # Simulated-accent persona follows the requested gender, so
        # a language-only male option never speaks in the female
        # persona (or the reverse).
        gemini_voice = SPEECH_VOICES["helio"][1] if gender == "male" \
            else SPEECH_VOICES.get(voice_id,
                                   SPEECH_VOICES["default"])[1]
        if gender == "female" and voice_id == "helio":
            gemini_voice = SPEECH_VOICES["aria"][1]
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        rel = f"data/audio/chat-audio/{job_id}-{stamp}.mp3"
        full = safe_path(rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        audio_bytes = None
        audio_written = False
        provider_used = ""
        voice_name_used = ""
        voice_locale_used = ""
        tier_used = ""
        _speech_local_note = ""
        attempts = []  # (provider, voice_name, voice_locale, tier)

        def add_attempt(provider, name, vlocale, tier):
            entry = (provider, name, vlocale, tier)
            if name and entry not in attempts:
                attempts.append(entry)

        catalog = get_voice_catalog()
        voices = catalog["voices"]
        explicit = job.get("server_voice") or ""
        explicit_record = None
        if explicit:
            prov, _, name = explicit.partition(":")
            explicit_record = find_catalog_voice(prov, name, voices)
            if explicit_record:
                vloc = explicit_record["locale"]
                tier = "exact" if vloc == locale else \
                    ("nearest" if vloc.split("-")[0] ==
                     locale.split("-")[0] else "selected")
                add_attempt(prov, name, vloc, tier)
                if tier == "exact":
                    # Same-locale, same-gender alternative provider
                    # only; never a different accent substitute.
                    alt = _pick_catalog_record(
                        [r for r in voices if r["provider"] != prov],
                        vloc, explicit_record["gender"])
                    if alt:
                        add_attempt(alt["provider"], alt["voice_id"],
                                    vloc, "exact")
        resolved = resolve_server_voice(
            locale, gender, voices,
            strict_gender=bool(job.get("gender")))
        if not explicit_record and resolved["record"]:
            rec = resolved["record"]
            add_attempt(rec["provider"], rec["voice_id"],
                        rec["locale"], resolved["tier"])
            alt = _pick_catalog_record(
                [r for r in voices if r["provider"] != rec["provider"]],
                rec["locale"], gender)
            if alt:
                add_attempt(alt["provider"], alt["voice_id"],
                            rec["locale"], resolved["tier"])
        neural_attempts = list(attempts)

        for provider, name, vlocale, tier in neural_attempts:
            try:
                if provider == "azure":
                    audio_bytes = _azure_synthesize(text, name, vlocale)
                else:
                    audio_bytes = _edge_synthesize(text, name)
            except Exception as _e:
                log_console("AUDIO", _redact_secrets(
                    f"{provider} voice {name} failed, falling "
                    f"through: {_e}"))
                audio_bytes = None
            if audio_bytes:
                provider_used = "azure" if provider == "azure" \
                    else "edge-tts"
                voice_name_used = name
                voice_locale_used = vlocale
                tier_used = tier
                break

        # gTTS only with an explicit accent TLD for the requested
        # locale; the generic .com voice masquerading as another
        # country's accent is never used.
        if not audio_bytes and not audio_written \
                and locale in GTTS_ACCENT_TLDS:
            try:
                from gtts import gTTS  # type: ignore
                import io
                buf = io.BytesIO()
                _lang, _tld = gtts_accent_for(locale)
                gTTS(text=text, lang=_lang, tld=_tld).write_to_fp(buf)
                audio_bytes = buf.getvalue() or None
                if audio_bytes:
                    provider_used = "gTTS"
                    voice_name_used = f"gTTS {_lang} (tld {_tld})"
                    voice_locale_used = locale
                    tier_used = "exact"
            except Exception as _e:
                log_console("AUDIO", f"gTTS failed, falling through: {_e}")
                audio_bytes = None

        def try_espeak():
            """espeak-ng language voice (Tier C, language-only)."""
            nonlocal rel, full, audio_written
            espeak = shutil.which("espeak-ng") or shutil.which("espeak")
            if not espeak:
                return ""
            wav_tmp = full + ".tmp.wav"
            # Gendered language-only option: espeak variant f2/m2
            # first, plain language voice only as labelled fallback.
            variant = "+m2" if gender == "male" else "+f2"
            bases = [espeak_voice_for(locale)]
            if "-" in locale:
                bases.append(espeak_voice_for(locale.split("-")[0]))
            used = ""
            r = None
            for cand in [b + variant for b in bases] + bases:
                r = subprocess.run([espeak, "-v", cand, "-w", wav_tmp,
                                    text], capture_output=True,
                                   text=True, timeout=120)
                used = cand
                if r.returncode == 0:
                    break
            if r.returncode == 0 and os.path.isfile(wav_tmp) \
                    and os.path.getsize(wav_tmp) > 0:
                if shutil.which("ffmpeg"):
                    r = subprocess.run(["ffmpeg", "-y", "-i", wav_tmp, full],
                                       capture_output=True, text=True,
                                       timeout=120)
                    os.remove(wav_tmp)
                    if r.returncode != 0:
                        log_console("AUDIO", "ffmpeg failed, falling "
                                    f"through: {r.stderr[-500:]}")
                        return ""
                else:
                    os.replace(wav_tmp, full.rsplit(".", 1)[0] + ".wav")
                    rel = rel.rsplit(".", 1)[0] + ".wav"
                    full = safe_path(rel)
                audio_written = True
                return used
            log_console("AUDIO", f"espeak failed, falling through: "
                                 f"{r.stderr[-500:]}")
            try:
                os.remove(wav_tmp)
            except OSError:
                pass
            return ""

        def try_gemini():
            """Gemini prompted accent (Tier D, simulated, labelled)."""
            nonlocal rel, full, audio_written, _speech_local_note
            if not ENGINE_CONFIG["keys"].get("genai"):
                return False
            try:
                client = genai.Client(
                    api_key=ENGINE_CONFIG["keys"]["genai"],
                    http_options={"api_version": "v1beta",
                                  "timeout": MODEL_TIMEOUT * 1000})
                model = current_model(
                    "genai", clean_env("SPEECH_MODEL",
                                       "gemini-3.8-flash-lite-tts"))
                resp = client.models.generate_content(
                    model=model,
                    contents=[f"Read the following text aloud exactly, "
                              f"with natural {locale} pronunciation and "
                              f"accent. Do not translate it or add words:\n"
                              f"{text}"],
                    config=types.GenerateContentConfig(
                        response_modalities=["AUDIO"],
                        speech_config=types.SpeechConfig(
                            voice_config=types.VoiceConfig(
                                prebuilt_voice_config=types.PrebuiltVoiceConfig(
                                    voice_name=gemini_voice)))))
                pcm = None
                for cand in getattr(resp, "candidates", []) or []:
                    for part in getattr(getattr(cand, "content", None),
                                        "parts", []) or []:
                        inline = getattr(part, "inline_data", None)
                        if inline and getattr(inline, "data", None):
                            pcm = inline.data
                            break
                if not pcm:
                    raise RuntimeError("Gemini TTS returned no audio.")
                import wave
                wav_rel = rel.rsplit(".", 1)[0] + ".wav"
                wav_full = safe_path(wav_rel)
                with wave.open(wav_full, "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(24000)
                    w.writeframes(pcm)
                rel = wav_rel
                full = wav_full
                audio_written = True
                return True
            except Exception as _ge:
                if classify_provider_error(_ge) in LIMIT_KINDS \
                        and _local_fallback_enabled():
                    _speech_local_note = _local_fallback_handoff("audio", {
                        "text": text, "voice_id": voice_id,
                        "locale": locale, "accent_locale": locale,
                        "voice_label": job.get("voice_label", "")})
                else:
                    log_console("AUDIO", "Gemini TTS failed, falling "
                                         f"through: {_ge}")
                return False

        if not audio_bytes and not audio_written:
            if neural_attempts:
                # A real neural voice exists but failed: simulated
                # accent next, then language-only, both labelled.
                if try_gemini():
                    provider_used = "genai"
                    voice_name_used = gemini_voice
                    voice_locale_used = locale
                    tier_used = "prompted"
                else:
                    used = try_espeak()
                    if used:
                        provider_used = "espeak"
                        voice_name_used = used
                        voice_locale_used = locale
                        tier_used = "language-only"
            else:
                # No neural voice for this language: real language
                # voice (espeak) before a simulated prompted accent.
                used = try_espeak()
                if used:
                    provider_used = "espeak"
                    voice_name_used = used
                    voice_locale_used = locale
                    tier_used = "language-only"
                elif try_gemini():
                    provider_used = "genai"
                    voice_name_used = gemini_voice
                    voice_locale_used = locale
                    tier_used = "prompted"

        if not audio_bytes and not audio_written:
            if explicit_record:
                raise RuntimeError(
                    f"Selected voice {explicit_record['voice_id']} "
                    f"({explicit_record['provider']}, "
                    f"{explicit_record['locale']}) could not speak; "
                    "no substitute accent was used.")
            raise RuntimeError(
                f"No voice found for {locale}: no exact or nearest "
                "neural voice for this language, and the language-only "
                "/ simulated providers produced no audio.")
        if audio_bytes:
            with open(full, "wb") as f:
                f.write(audio_bytes)
        if not os.path.isfile(full) or os.path.getsize(full) == 0:
            raise RuntimeError("Speech synthesis finished but produced "
                               "no audio file.")
        tier_label = {"exact": "exact accent",
                      "nearest": "nearest accent",
                      "language-only": "language-only",
                      "prompted": "simulated accent (prompted)",
                      "selected": "selected voice"}.get(tier_used,
                                                         tier_used)
        provider_label = {"edge-tts": "Edge", "azure": "Azure",
                          "gTTS": "gTTS", "genai": "Gemini",
                          "espeak": "espeak"}.get(provider_used,
                                                  provider_used)
        voice_label = (f"{provider_label} {voice_name_used} · "
                       f"{voice_locale_used} · {tier_label}")
        if tier_used in ("language-only", "prompted"):
            voice_label += (" · Male (M)" if gender == "male"
                            else " · Female (F)")
        if tier_used == "nearest":
            voice_label += f" (requested {locale})"
        with SPEECH_JOBS_LOCK:
            job.update({"status": "ready", "audio_path": rel,
                        "error": None, "note": _speech_local_note,
                        "locale": locale, "accent_locale": locale,
                        "voice_label": voice_label,
                        "voice_name": voice_name_used,
                        "voice_locale": voice_locale_used,
                        "tier": tier_used, "tier_label": tier_label,
                        "gender": gender,
                        "speech_provider": provider_used,
                        "provider": provider_used,
                        "edge_voice": voice_name_used
                        if provider_used == "edge-tts" else
                        job.get("edge_voice", ""),
                        "edge_locale": voice_locale_used
                        if provider_used == "edge-tts" else
                        job.get("edge_locale", ""),
                        "exact_locale_voice": tier_used == "exact"})
            if job.get("cache_key"):
                SPEECH_CACHE[job["cache_key"]] = {
                    "audio_path": rel, "voice_label": voice_label,
                    "voice_name": voice_name_used,
                    "voice_locale": voice_locale_used,
                    "tier": tier_used}
                while len(SPEECH_CACHE) > SPEECH_CACHE_MAX:
                    SPEECH_CACHE.pop(next(iter(SPEECH_CACHE)))
        record_outcome(job.get("agent_id", "tts"), "audio")
        if job.get("session_id") and not job.get("session_recorded"):
            job["session_recorded"] = True
            try:
                record_media_session(
                    "audio", job["session_id"], job.get("folder_id", ""),
                    user_text=job.get("text", ""),
                    assistant_text=f"🔊 {voice_label}",
                    media_path=rel,
                    extra={"voice_label": voice_label,
                           "voice_profile_id": job.get("profile_id")})
            except Exception as _e:
                log_console("AUDIO", f"Audio session record failed: {_e}")
        log_console("AUDIO", f"Speech ready: {rel} ({voice_label})")
    except Exception as e:
        _kind, _msg = format_provider_error(
            e, "genai",
            current_model("genai", clean_env(
                "SPEECH_MODEL", "gemini-3.8-flash-lite-tts")))
        with SPEECH_JOBS_LOCK:
            job.update({"status": "failed",
                        "error": _msg if _kind
                        else _redact_secrets(str(e))})
        log_console("AUDIO", _redact_secrets(f"Speech failed: {e}"))



# ---------------------------------------------------------------------------
# PATH HELPERS
# ---------------------------------------------------------------------------
def safe_path(rel: str) -> str:
    """Resolve a workspace-relative path; cannot escape the workspace.

    Every spelling of the one live file resolves to the same copy
    (Hoang, Dec 26: apps/Mark-LVIII/config vs
    apps/workspace/apps/Mark-LVIII/config): clean_parts collapses
    host/container/nested-duplicate prefixes before joining, so a
    save through any spelling never creates a second tree."""
    rel = "/".join(clean_parts(rel))
    root = os.path.realpath(WORKSPACE_DIR)
    full = os.path.realpath(os.path.join(root, rel))
    if full != root and not full.startswith(root + os.sep):
        raise ValueError("Path escapes the workspace.")
    return full


def clean_parts(path: str) -> list:
    parts = [p for p in (path or "").replace("\\", "/").split("/") if p not in ("", ".")]
    if ".." in parts:
        raise ValueError("'..' is not allowed in paths.")
    # Localhost path parity -- ONE live copy, every spelling:
    #   apps/Mark-LVIII/config/api_keys.json            (workspace)
    #   workspace/apps/Mark-LVIII/config/api_keys.json  (host)
    #   /app/workspace/apps/Mark-LVIII/config/...       (container)
    #   apps/workspace/apps/Mark-LVIII/config/...       (nested dup:
    #     a category prefix applied twice used to create
    #     workspace/apps/workspace/apps/... as a second tree, so a
    #     key saved through one spelling was invisible to Mark
    #     reading the other -- Hoang, Dec 26)
    # Collapse redundant prefixes repeatedly; a real app literally
    # named "workspace" with its own apps/ subfolder on disk is
    # preserved (the nested path exists and the canonical app does
    # not), so only the duplicate-tree spelling is folded.
    while True:
        if parts[:2] == ["app", "workspace"] and len(parts) > 2 \
                and parts[2] in CATEGORIES:
            parts = parts[2:]
        elif parts[:1] == ["workspace"] and len(parts) > 1 \
                and parts[1] in CATEGORIES:
            parts = parts[1:]
        elif len(parts) > 3 and parts[0] in CATEGORIES \
                and parts[1] == "workspace" and parts[2] == parts[0]:
            nested = os.path.join(WORKSPACE_DIR, *parts)
            canonical = os.path.join(WORKSPACE_DIR, parts[0], *parts[3:])
            if os.path.exists(nested) and not os.path.exists(
                    os.path.join(WORKSPACE_DIR, parts[0], parts[3])):
                break  # a real apps/workspace app, not a duplicate
            parts = [parts[0]] + parts[3:]
        else:
            break
    return parts


def normalize_rel(path: str, category: str = "") -> str:
    """Return a workspace-relative path that always lives inside a category folder."""
    parts = clean_parts(path)
    if not parts:
        raise ValueError("Empty path.")
    # Legacy spellings fold to the proper project folder (the legacy
    # agents/ tools/ models/ packages/ folders were moved into
    # apps/<project>/ and deleted, Hoang 2026-12-30).
    if len(parts) == 2 and parts[0] == "agents":
        aid = parts[1][:-5] if parts[1].endswith(".json") else parts[1]
        return agent_project_rel(aid)
    if len(parts) == 2 and parts[0] == "tools":
        home = ("apps/git_deployer/tools" if parts[1].startswith("git_deployer.")
                else "apps/media_studio/tools"
                if parts[1] in ("zipvoice_runner.py", "maya1_runner.py")
                else "apps/_core/tools")
        return home + "/" + parts[1]
    if len(parts) == 2 and parts[0] == "models":
        return "apps/_core/models/" + parts[1]
    if len(parts) >= 3 and parts[0] == "packages":
        return "/".join(["apps", parts[1]] + parts[2:])
    if parts[0] in CATEGORIES:
        return "/".join(parts)
    cat = category if category in CATEGORIES else "data"
    return "/".join([cat] + parts)


def resolve_existing(path: str):
    """Find an existing file: as given, then inside data/ (backward-compat with flat workspaces)."""
    try:
        p = "/".join(clean_parts(path))
    except ValueError:
        return None
    for cand in (p, "data/" + p):
        try:
            full = safe_path(cand)
        except ValueError:
            continue
        if os.path.exists(full):
            return full
    return None


def rel_of(full: str) -> str:
    return os.path.relpath(full, WORKSPACE_DIR).replace(os.sep, "/")


SECRET_WORKSPACE_FILES = {"api_keys.json", "engine_config.json",
                          "token.json", "client_secrets.json"}


def is_secret_workspace_rel(rel: str) -> bool:
    base = os.path.basename(rel or "").lower()
    return base in SECRET_WORKSPACE_FILES or base.startswith(".env")


def host_workspace_rel(rel: str) -> str:
    """Host spelling of a workspace-relative path (bind mount)."""
    return "workspace/" + rel.lstrip("/")


def repair_workspace_permissions(full: str):
    """Best-effort owner rwx on parent dirs + owner rw on the file.

    A read-only (0555) app/config dir or 0444 config file on the bind
    mount defeats atomic save and delete even for its owner. Bounded:
    only the target and its parent chain inside the workspace.
    Windows bind mounts may no-op chmod; callers surface the real
    OSError plainly if the write still fails."""
    try:
        root = os.path.realpath(WORKSPACE_DIR)
        parent = os.path.dirname(os.path.realpath(full))
        chain = []
        while parent == root or parent.startswith(root + os.sep):
            chain.append(parent)
            if parent == root:
                break
            parent = os.path.dirname(parent)
        for d in reversed(chain):
            try:
                os.chmod(d, (os.stat(d).st_mode & 0o777) | 0o700)
            except OSError:
                pass
        if os.path.isfile(full):
            try:
                os.chmod(full, (os.stat(full).st_mode & 0o777) | 0o600)
            except OSError:
                pass
    except OSError:
        pass


def workspace_os_error(rel: str, action: str, exc: OSError) -> ValueError:
    return ValueError(
        f"Could not {action} {host_workspace_rel(rel)} "
        f"(container {WORKSPACE_DIR}/{rel}): {exc}. Check the host "
        "./workspace folder beside docker-compose.yml is writable, "
        "then recreate (docker compose up --build --force-recreate; "
        "never down -v).")


def sandbox_env(**extra) -> dict:
    """Minimal environment for generated code: API keys are NOT inherited unless allow-listed."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": "/tmp",
        "PYTHONUNBUFFERED": "1",
        "WORKSPACE_DIR": WORKSPACE_DIR,
    }
    for k in clean_env("SANDBOX_PASSTHROUGH_ENV").split(","):
        k = k.strip()
        if k and k in os.environ:
            env[k] = os.environ[k]
    env.update({k: str(v) for k, v in extra.items()})
    return env


# safe_path is defined above; seed the example voice profiles now that
# the path helpers exist (the audio section above only defines the function).
seed_voice_profiles()


# ---------------------------------------------------------------------------
# VALIDATION (keeps every artifact in the right category with the right shape)
# ---------------------------------------------------------------------------
BUILTIN_TOOL_NAMES = {
    "list_files", "read_file", "write_file", "edit_file", "search_news",
    "search_web",
    "create_agent", "create_model", "create_tool", "create_app",
    "run_python", "manage_app", "delegate_task",
}


def validate_content(rel: str, content: str):
    """Return an error string if the file would be misplaced or malformed, else None."""
    parts = rel.split("/")
    cat = parts[0]
    name = parts[-1]
    stem, _, ext = name.rpartition(".")
    top_level = len(parts) == 2

    if cat in ("agents", "models", "tools") and not top_level:
        return f"Files in {cat}/ must sit directly in the folder (e.g. {cat}/<name>.json), not in subfolders."

    if cat == "agents":
        if ext != "json":
            return "agents/ only holds <id>.json files. Use create_agent."
        if not SLUG_RE.match(stem):
            return "Agent id must be lowercase letters, digits, '-' or '_' (max 40 chars)."
    if cat == "models":
        if ext != "json":
            return "models/ only holds <name>.json files. Use create_model."
        if not SLUG_RE.match(stem):
            return "Model profile name must be lowercase letters, digits, '-' or '_'."
    if cat == "tools":
        if ext not in ("py", "json"):
            return "tools/ only holds <name>.py + <name>.json pairs. Use create_tool."
        if not TOOL_NAME_RE.match(stem):
            return "Tool name must be snake_case: lowercase letters, digits, '_' (start with a letter)."
        if stem in BUILTIN_TOOL_NAMES:
            return f"'{stem}' is a built-in tool name; choose another."

    if ext == "py":
        try:
            compile(content, rel, "exec")
        except SyntaxError as e:
            return f"Python syntax error in {rel} line {e.lineno}: {e.msg}"
        if cat == "tools" and not re.search(r"^def\s+run\s*\(", content, re.M):
            return "Tool modules must define `def run(**kwargs):` returning a string (or JSON-serialisable value)."

    if ext == "json":
        try:
            data = json.loads(content)
        except Exception as e:
            return f"Invalid JSON in {rel}: {e}"
        if cat == "agents" and not (isinstance(data, dict) and data.get("name") and data.get("role")):
            return "Agent JSON needs at least 'name' and 'role'."
        if cat == "models":
            if not (isinstance(data, dict) and data.get("provider") and data.get("model")):
                return "Model profile JSON needs 'provider' and 'model'."
            if data["provider"] not in VALID_PROVIDERS:
                return f"provider must be one of {VALID_PROVIDERS}."
        if cat == "tools":
            if not (isinstance(data, dict) and data.get("description")):
                return "Tool JSON needs a 'description'."
            if not isinstance(data.get("parameters", {}), dict):
                return "Tool JSON 'parameters' must be a JSON-schema object."
    return None


# ---------------------------------------------------------------------------
# FILES EXPLORER (rename / folders / move / delete, ported from the preview)
# ---------------------------------------------------------------------------
PROTECTED_ROOTS = set(CATEGORIES.keys())


def is_protected_root(rel: str) -> bool:
    parts = clean_parts(rel)
    return len(parts) == 1 and parts[0] in PROTECTED_ROOTS


def _check_workspace_target(rel: str, what: str):
    if is_protected_root(rel):
        raise ValueError(
            f"The built-in folder '{rel}' cannot be {what}. "
            "Built-in roots (agents/, models/, tools/, apps/, data/) are protected.")


def _validate_moved_file(new_rel: str, full: str):
    """Validate a file landing at new_rel (text files only; binary is skipped)."""
    if os.path.splitext(new_rel)[1].lower() not in (".py", ".json"):
        return
    try:
        with open(full, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        return
    err = validate_content(new_rel, content)
    if err:
        raise ValueError(err)


def rename_workspace_path(old_rel: str, new_rel: str) -> str:
    old_rel = "/".join(clean_parts(old_rel))
    new_rel = "/".join(clean_parts(new_rel))
    if not old_rel or not new_rel:
        raise ValueError("Both the current path and the new path are required.")
    _check_workspace_target(old_rel, "renamed")
    _check_workspace_target(new_rel, "renamed")
    old_full = safe_path(old_rel)
    if not os.path.exists(old_full):
        raise ValueError(f"'{old_rel}' does not exist.")
    new_full = safe_path(new_rel)
    if os.path.exists(new_full):
        raise ValueError(f"'{new_rel}' already exists.")
    if os.path.isfile(old_full):
        _validate_moved_file(new_rel, old_full)
    else:
        for root, _dirs, files in os.walk(old_full):
            for fn in files:
                src = os.path.join(root, fn)
                _validate_moved_file(rel_of(src).replace(old_rel, new_rel, 1), src)
    repair_workspace_permissions(old_full)
    try:
        os.makedirs(os.path.dirname(new_full), exist_ok=True)
        repair_workspace_permissions(new_full)
        os.rename(old_full, new_full)
    except OSError as exc:
        raise workspace_os_error(old_rel, "rename", exc)
    log_console("FILES", f"Renamed {old_rel} -> {new_rel}")
    return new_rel


def move_workspace_path(src_rel: str, target_folder: str) -> str:
    src_rel = "/".join(clean_parts(src_rel))
    target_folder = "/".join(clean_parts(target_folder)) if (target_folder or "").strip() else "data"
    if not src_rel:
        raise ValueError("A source path is required.")
    _check_workspace_target(src_rel, "moved")
    src_full = safe_path(src_rel)
    if not os.path.exists(src_full):
        raise ValueError(f"'{src_rel}' does not exist.")
    target_full = safe_path(target_folder)
    if not os.path.isdir(target_full):
        raise ValueError(f"'{target_folder}' is not a folder.")
    new_rel = f"{target_folder}/{os.path.basename(src_rel.rstrip('/'))}"
    return rename_workspace_path(src_rel, new_rel)


def delete_workspace_path(rel: str, recursive: bool = False) -> str:
    rel = "/".join(clean_parts(rel))
    if not rel:
        raise ValueError("A path is required.")
    _check_workspace_target(rel, "deleted")
    full = safe_path(rel)
    if not os.path.exists(full):
        raise ValueError(f"'{rel}' does not exist.")
    repair_workspace_permissions(full)
    try:
        if os.path.isfile(full):
            os.remove(full)
        else:
            contents = os.listdir(full)
            if contents and not recursive:
                raise ValueError(
                    f"'{rel}' is not empty ({len(contents)} item(s)). "
                    "Delete it recursively to remove everything inside it.")
            def _on_rm_error(func, path, _exc):
                try:
                    os.chmod(path, 0o700)
                    func(path)
                except OSError:
                    raise
            shutil.rmtree(full, onerror=_on_rm_error)
    except OSError as exc:
        raise workspace_os_error(rel, "delete", exc)
    log_console("FILES", f"Deleted {rel}")
    return rel


# ---------------------------------------------------------------------------
# WRITE / EDIT WITH OPTIONAL USER APPROVAL
# ---------------------------------------------------------------------------
def write_workspace_file(rel: str, content: str) -> str:
    rel = "/".join(clean_parts(rel))
    if is_secret_workspace_rel(rel) and rel.lower().endswith(".json"):
        try:
            json.loads(content)
        except Exception as exc:
            raise ValueError(
                f"Refusing to save invalid JSON to "
                f"{host_workspace_rel(rel)}: {exc}. The existing "
                "file was left unchanged.")
    full = safe_path(rel)
    try:
        os.makedirs(os.path.dirname(full), exist_ok=True)
        repair_workspace_permissions(full)
        tmp = full + f".tmp-{uuid.uuid4().hex[:8]}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, 0o600 if is_secret_workspace_rel(rel) else 0o644)
        except OSError:
            pass
        os.replace(tmp, full)
    except OSError as exc:
        raise workspace_os_error(rel, "save", exc)
    log_console("FILES", f"Wrote {len(content)} chars to {rel}")
    return f"Successfully saved {rel}."


def stage_approval(kind: str, rel: str, preview: str, **data) -> dict:
    approval_id = uuid.uuid4().hex[:10]
    rec = {
        "id": approval_id, "kind": kind, "path": rel, "preview": preview,
        "status": "pending", "created_at": datetime.now().strftime("%H:%M:%S"), **data
    }
    PENDING_APPROVALS[approval_id] = rec
    log_console("DIRECTOR", f"Queued {kind} of '{rel}' for user approval [{approval_id}]")
    return rec


def do_write(rel: str, content: str, require_approval: bool):
    err = validate_content(rel, content)
    if err:
        log_console("FILES", f"Rejected write to {rel}: {err}")
        return f"Error: {err}", []
    if require_approval:
        rec = stage_approval("write", rel, content[:600], content=content)
        return (f"'{rel}' ({len(content)} chars) is staged and awaiting user approval. "
                "It does NOT exist in the workspace yet, so it cannot be read, run or used until approved."), [rec]
    return write_workspace_file(rel, content), []


def do_edit(rel_in: str, old: str, new: str, require_approval: bool):
    full = resolve_existing(rel_in)
    if not full or not os.path.isfile(full):
        return f"Error: {rel_in} does not exist. Use list_files.", []
    rel = rel_of(full)
    with open(full, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()
    n = content.count(old) if old else 0
    if n != 1:
        return (f"Error: old_text must match exactly once in {rel} (found {n}). "
                "Read the file again and copy the exact text."), []
    err = validate_content(rel, content.replace(old, new, 1))
    if err:
        return f"Error: edit would break the file: {err}", []
    if require_approval:
        rec = stage_approval("edit", rel, f"- {old}\n+ {new}"[:600], old_text=old, new_text=new)
        return f"Edit to '{rel}' is staged and awaiting user approval.", [rec]
    write_workspace_file(rel, content.replace(old, new, 1))
    return f"Edited {rel}.", []


def apply_approval(ap: dict):
    """Execute a staged approval. Returns (ok, message)."""
    if ap["kind"] == "write":
        err = validate_content(ap["path"], ap["content"])
        if err:
            return False, err
        write_workspace_file(ap["path"], ap["content"])
        return True, "saved"
    full = resolve_existing(ap["path"])
    if not full:
        return False, f"{ap['path']} no longer exists."
    with open(full, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()
    if content.count(ap["old_text"]) != 1:
        return False, "File changed since the edit was staged; text no longer matches once."
    new_content = content.replace(ap["old_text"], ap["new_text"], 1)
    err = validate_content(ap["path"], new_content)
    if err:
        return False, err
    write_workspace_file(ap["path"], new_content)
    return True, "edited"


IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp")
VIDEO_EXTS = (".mp4", ".webm", ".mov", ".m4v", ".avi", ".mkv", ".mpeg", ".mpg",
              ".wmv", ".flv", ".3gp", ".ogv", ".ts", ".m2ts", ".vob")
IMAGES_DIR = os.path.join(WORKSPACE_DIR, "data", "images")
os.makedirs(IMAGES_DIR, exist_ok=True)


def image_snapshot() -> dict:
    snap = {}
    for root, dirs, files in os.walk(WORKSPACE_DIR):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__pycache__"]
        for fn in files:
            if fn.lower().endswith(IMAGE_EXTS):
                p = os.path.join(root, fn)
                try:
                    snap[p] = os.stat(p).st_mtime_ns
                except OSError:
                    pass
    return snap


def image_markers(before: dict, after: dict) -> str:
    """Stream markers for images that appeared or changed while a tool ran (UI renders preview + download)."""
    out = ""
    for p, mt in sorted(after.items()):
        if before.get(p) != mt:
            payload = {"path": rel_of(p), "name": os.path.basename(p), "v": mt}
            b64 = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
            out += f"\n[[IMAGE:{b64}]]"
    return out


# --- Direct image generation (Media Studio Image / video preview) -------
# Image mode used to rely on the chat model calling the text_to_image
# dynamic tool; that tool was pruned 2026-12-18 (tombstone only), so the
# call crashed in dyn_tool and nothing was saved. Generate server-side
# instead: GenAI image model, failover on
# quota/rate-limit/unavailable, file saved + session message persisted.
def _genai_image_bytes(prompt, refs):
    key = ENGINE_CONFIG["keys"].get("genai", "")
    if not key:
        raise RuntimeError("no GEMINI_API_KEY configured")
    model = current_model(
        "genai", clean_env("IMAGE_MODEL") or "gemini-3.1-flash-lite-image")
    client = genai.Client(api_key=key, http_options={"api_version": "v1beta", "timeout": MODEL_TIMEOUT * 1000})
    parts = [types.Part.from_text(text=prompt)]
    for att in refs or []:
        parts.append(types.Part.from_bytes(
            data=base64.b64decode(att["data_b64"]), mime_type=att["mime_type"]))
    resp = client.models.generate_content(
        model=model, contents=[types.Content(role="user", parts=parts)],
        config=types.GenerateContentConfig(response_modalities=["IMAGE", "TEXT"]))
    for cand in (getattr(resp, "candidates", None) or []):
        for part in (getattr(getattr(cand, "content", None), "parts", None) or []):
            inline = getattr(part, "inline_data", None)
            data = getattr(inline, "data", None) if inline else None
            if data:
                if isinstance(data, str):
                    data = base64.b64decode(data)
                mime = getattr(inline, "mime_type", "") or "image/png"
                ext = ".jpg" if "jpeg" in mime else ".webp" if "webp" in mime else ".png"
                return data, ext, "Google GenAI (Gemini)", model
    raise RuntimeError("GenAI returned no image (the model may have refused the prompt)")



def _is_auth_error(e) -> bool:
    raw = str(e or "").lower()
    status = _provider_error_status(e) if not isinstance(e, str) else None
    return status in (401, 403) or any(m in raw for m in (
        "401", "403", "unauthorized", "invalid api key", "incorrect api key",
        "authentication", "no gemini_api_key",
        "api key not valid", "permission denied"))


def generate_image_bytes(prompt, refs=None, media_kind="image"):
    """(bytes, ext, provider_label, model); plain RuntimeError on failure.

    Failover: quota/rate-limit/failure/unavailable/blocked (incl.
    auth/model-gone) switches cloud provider; invalid/context never
    switches between cloud providers. When
    every cloud route is unavailable -- including no key configured at
    all, or an auth failure -- the local media_studio procedural
    fallback is the last resort (LOCAL_MEDIA_FALLBACK on), so a
    creation still produces an image instead of nothing."""
    attempts = []
    order = ["genai"]
    active = ENGINE_CONFIG.get("provider")
    if active in order:
        order.remove(active); order.insert(0, active)
    fns = {"genai": _genai_image_bytes}
    errors = []  # (provider, exception, kind)
    for prov in order:
        if not ENGINE_CONFIG["keys"].get(prov):
            continue
        attempts.append(prov)
        try:
            return fns[prov](prompt, refs)
        except Exception as e:
            kind = classify_provider_error(e)
            errors.append((prov, e, kind))
            log_console("ENGINE", _redact_secrets(
                f"Image generation via {prov} failed ({kind}): {e}"))
            if kind not in ("quota", "rate_limit", "unavailable"):
                break  # invalid/context: no cloud switch
            if prov != order[-1]:
                log_console("ENGINE", f"\U0001f500 Image provider switch: {prov} ({kind}) -> next available")
    local_reason = None
    if not attempts:
        local_reason = "no image provider key configured"
    elif errors and all(k in LIMIT_KINDS for _p, _e, k in errors):
        local_reason = "all image providers hit their usage limit / are unavailable"
    elif errors and any(_is_auth_error(e) and _k is None for _p, e, _k in errors):
        local_reason = "image provider authentication failed"
    if local_reason and _local_fallback_enabled():
        # Switch recorded in Console; the chat caption carries only the
        # final result, never the switch notice. A missing local app
        # must not block the procedural image itself.
        try:
            _local_fallback_handoff(media_kind, {"prompt": prompt,
                "references": [a.get("name") or a.get("path", "")
                               for a in (refs or [])]})
        except Exception as _he:
            log_console("ENGINE", f"Local fallback handoff unavailable ({_he}); "
                        "generating the local procedural image anyway.")
        log_console("ENGINE", f"\U0001f500 Local media_studio fallback: {local_reason}.")
        return _local_image_bytes(prompt, refs)
    if not attempts:
        raise RuntimeError("no image provider key configured -- set GEMINI_API_KEY "
                           "in .env / Engine, then recreate")
    raise RuntimeError("; ".join(
        f"{PROVIDER_LABELS.get(prov, prov)}: {e}" for prov, e, _k in errors)[:600])


def video_snapshot() -> dict:
    """Track workspace video files so completed renders can be previewed in Chat."""
    snap = {}
    for root, dirs, files in os.walk(WORKSPACE_DIR):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__pycache__"]
        for fn in files:
            if fn.lower().endswith(VIDEO_EXTS):
                p = os.path.join(root, fn)
                try:
                    stat = os.stat(p)
                    snap[p] = (stat.st_mtime_ns, stat.st_size)
                except OSError:
                    pass
    return snap


def video_markers(before: dict, after: dict) -> str:
    """Emit a chat marker for each new or changed video file."""
    out = ""
    for p, info in sorted(after.items()):
        if before.get(p) != info:
            payload = {"path": rel_of(p), "name": os.path.basename(p), "v": info[0]}
            b64 = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
            out += f"\n[[VIDEO:{b64}]]"
    return out


# ---------------------------------------------------------------------------
# VIDEO OPTIONS / ACTUAL-VIDEO JOBS
# ---------------------------------------------------------------------------
def _zoom_framing_value(raw, default=1):
    """Numeric zoom framing 0.5-5x (slider) or a legacy named tier.
    Returns float or None when invalid."""
    named = {"ultra-wide": 0.5, "wide": 0.75, "standard": 1,
             "telephoto-2x": 2, "telephoto-3x": 3, "super-telephoto-5x": 5}
    if raw is None or raw == "":
        return float(default)
    if isinstance(raw, (int, float)):
        v = float(raw)
    else:
        t = str(raw).strip().lower().rstrip("x")
        if t in named:
            return float(named[t])
        try:
            v = float(t)
        except ValueError:
            return None
    return v if 0.5 <= v <= 5 else None


def _zoom_label(v) -> str:
    v = _zoom_framing_value(v)
    return f"{v:g}x zoom" if v is not None else ""


def normalize_legacy_video_options(opts: dict) -> dict:
    """Map pre-Veo stored options tier-for-tier for anything NEW that
    inherits from an old clip (continuation/refinement/retry/actual video):
    5s->4s, 10s->6s, 15s->8s, Square/Cinematic->Landscape. Old clips keep
    their stored badges; only inheritance is mapped. A current clip
    stored as length "xlong" (10s, no length_sec) keeps 10s."""
    opts = dict(opts or {})
    secs = opts.get("length_sec") or opts.get("seconds")
    if secs is None and isinstance(opts.get("length"), str):
        m = re.match(r"^(\d+)s?$", opts["length"].strip().lower())
        if m: secs = int(m.group(1))
    if secs is not None:
        try: length = LEGACY_LENGTH_MAP.get(int(secs), "short")
        except Exception: length = "short"
    else:
        length = str(opts.get("length", "short")).lower()
        if length not in VIDEO_LENGTHS: length = "short"
    view = str(opts.get("view", "landscape")).lower()
    if view in LEGACY_VIDEO_VIEWS or view in ("1:1", "21:9"): view = "landscape"
    if view == "16:9": view = "landscape"
    if view == "9:16": view = "portrait"
    if view not in VIDEO_VIEWS: view = "landscape"
    quality = str(opts.get("quality", "standard")).lower()
    if quality not in VIDEO_QUALITIES: quality = "standard"
    cam = {}
    for key, table in (("camera_angle", VIDEO_CAMERA_ANGLES),
                       ("camera_view", VIDEO_CAMERA_VIEWS),
                       ("camera_range", VIDEO_CAMERA_RANGES),
                       ("camera_zoom", VIDEO_CAMERA_ZOOMS)):
        val = str(opts.get(key) or DEFAULT_VIDEO_OPTIONS[key]).strip().lower()
        cam[key] = val if val in table else DEFAULT_VIDEO_OPTIONS[key]
    framing = _zoom_framing_value(opts.get("camera_zoom_framing"))
    return {"length": length, "quality": quality, "view": view, **cam,
            "camera_zoom_framing": framing if framing is not None else 1}


def validate_video_options(opts: dict):
    """Validate/normalise NEW video options. Returns (options, error).
    Lengths are 4/6/8/10s (short/medium/long/xlong); legacy 5/15s and
    Square/Cinematic are rejected for new creations;
    normalize_legacy_video_options maps stored old options when inheriting."""
    opts = opts or {}
    length = str(opts.get("length", DEFAULT_VIDEO_OPTIONS["length"])).strip().lower()
    quality = str(opts.get("quality", DEFAULT_VIDEO_OPTIONS["quality"])).strip().lower()
    view = str(opts.get("view", DEFAULT_VIDEO_OPTIONS["view"])).strip().lower()
    cam = {}
    for key, table, label in (("camera_angle", VIDEO_CAMERA_ANGLES, "camera angle"),
                              ("camera_view", VIDEO_CAMERA_VIEWS, "camera view"),
                              ("camera_range", VIDEO_CAMERA_RANGES, "camera range"),
                              ("camera_zoom", VIDEO_CAMERA_ZOOMS, "camera zoom")):
        val = str(opts.get(key) or DEFAULT_VIDEO_OPTIONS[key]).strip().lower()
        if val not in table:
            return None, (f"Invalid {label} '{val}': choose "
                          + ", ".join(table) + ".")
        cam[key] = val
    m = re.match(r"^(\d+)s$", length)
    if m:
        secs = int(m.group(1))
        inv = {v: k for k, v in VIDEO_LENGTHS.items()}
        if secs not in inv:
            return None, f"Invalid video length '{length}': lengths are 4s, 6s, 8s or 10s (short, medium, long or xlong)."
        length = inv[secs]
    if length not in VIDEO_LENGTHS:
        return None, f"Invalid video length '{length}': lengths are 4s, 6s, 8s or 10s (short, medium, long or xlong)."
    if quality not in VIDEO_QUALITIES:
        return None, f"Invalid video quality '{quality}': choose low (360p), standard, hd or ultra."
    if view == "16:9": view = "landscape"
    if view == "9:16": view = "portrait"
    if view not in VIDEO_VIEWS:
        return None, f"Invalid video view '{view}': Veo 3.1 views are landscape 16:9 or portrait 9:16."
    framing = _zoom_framing_value(opts.get("camera_zoom_framing"))
    if framing is None:
        return None, "Invalid camera zoom framing: use the 0.5x-5x slider."
    return {"length": length, "quality": quality, "view": view, **cam,
            "camera_zoom_framing": framing}, None


def video_camera_direction(opts: dict) -> str:
    """Prompt clause for the selected camera angle/view/range/zoom."""
    opts = normalize_legacy_video_options(opts or {})
    return ("Camera: " + VIDEO_CAMERA_ANGLES[opts["camera_angle"]] + ", "
            + VIDEO_CAMERA_VIEWS[opts["camera_view"]] + ", "
            + VIDEO_CAMERA_RANGES[opts["camera_range"]] + ", "
            + VIDEO_CAMERA_ZOOMS[opts["camera_zoom"]]
            + f", {_zoom_label(opts.get('camera_zoom_framing'))} framing.")


def normalize_image_options(opts: dict) -> dict:
    """Stored image camera options, defaults for missing/invalid values."""
    opts = dict(opts or {})
    out = {}
    for key, table in (("camera_angle", VIDEO_CAMERA_ANGLES),
                       ("camera_view", VIDEO_CAMERA_VIEWS),
                       ("camera_range", VIDEO_CAMERA_RANGES)):
        val = str(opts.get(key) or DEFAULT_IMAGE_OPTIONS[key]).strip().lower()
        out[key] = val if val in table else DEFAULT_IMAGE_OPTIONS[key]
    zoom = _zoom_framing_value(opts.get("camera_zoom"))
    out["camera_zoom"] = zoom if zoom is not None else 1
    return out


def validate_image_options(opts: dict):
    """Validate NEW image camera options. Returns (options, error)."""
    opts = opts or {}
    out = {}
    for key, table, label in (("camera_angle", VIDEO_CAMERA_ANGLES, "image camera angle"),
                              ("camera_view", VIDEO_CAMERA_VIEWS, "image camera view"),
                              ("camera_range", VIDEO_CAMERA_RANGES, "image camera range")):
        val = str(opts.get(key) or DEFAULT_IMAGE_OPTIONS[key]).strip().lower()
        if val not in table:
            return None, (f"Invalid {label} '{val}': choose "
                          + ", ".join(table) + ".")
        out[key] = val
    zoom = _zoom_framing_value(opts.get("camera_zoom"))
    if zoom is None:
        return None, "Invalid image camera zoom: use the 0.5x-5x slider."
    out["camera_zoom"] = zoom
    return out, None


def image_camera_direction(opts: dict) -> str:
    """Prompt clause for the selected still-image camera setup."""
    opts = normalize_image_options(opts or {})
    return ("Camera: " + VIDEO_CAMERA_ANGLES[opts["camera_angle"]] + ", "
            + VIDEO_CAMERA_VIEWS[opts["camera_view"]] + ", "
            + VIDEO_CAMERA_RANGES[opts["camera_range"]]
            + f", {_zoom_label(opts['camera_zoom'])} framing.")


def image_options_label(opts: dict) -> str:
    if not opts:
        return ""
    opts = normalize_image_options(opts)
    labels = (
        {"auto": "Auto angle", "eye-level": "Eye-level", "low-angle": "Low angle",
         "high-angle": "High angle", "overhead": "Overhead", "dutch": "Dutch tilt",
         "over-shoulder": "Over-shoulder", "pov": "POV", "aerial": "Aerial"}[opts["camera_angle"]],
        {"auto": "Auto view", "wide": "Wide shot", "full": "Full shot", "medium": "Medium shot",
         "medium-close-up": "Medium close-up", "close-up": "Close-up",
         "extreme-close-up": "Extreme close-up"}[opts["camera_view"]],
        {"auto": "Auto range", "close": "Close range", "medium": "Medium range",
         "long": "Long range", "extreme-long": "Extreme long range"}[opts["camera_range"]],
        _zoom_label(opts["camera_zoom"]),
    )
    return " · ".join(labels)


def video_options_label(opts: dict) -> str:
    """Human-readable badge, e.g. 'Short 4s · Standard 720p · Landscape 16:9'.
    A stored pre-alignment clip (length_sec 5/10/15, square/cinematic) keeps
    its original badge."""
    if not opts:
        return ""
    legacy_secs = opts.get("length_sec") or opts.get("seconds")
    if legacy_secs:
        secs = int(legacy_secs)
        label = {5: "Short", 10: "Medium", 15: "Long"}.get(secs, "")
    else:
        secs = VIDEO_LENGTHS.get(opts.get("length", ""), "")
        label = {"short": "Short", "medium": "Medium", "long": "Long", "xlong": "Extra long"}.get(opts.get("length", ""), "")
    qual = VIDEO_QUALITIES.get(opts.get("quality", ""), "")
    view = VIDEO_VIEWS.get(opts.get("view", ""), "") or LEGACY_VIDEO_VIEWS.get(opts.get("view", ""), "")
    view_label = {"landscape": "Landscape", "portrait": "Portrait",
                  "square": "Square", "cinematic": "Cinematic"}.get(opts.get("view", ""), "")
    parts = []
    if secs:
        parts.append(f"{label} {secs}s" if label else f"{secs}s")
    if qual:
        parts.append({"low": "Low 360p", "standard": "Standard 720p", "hd": "HD 1080p", "ultra": "Ultra 4K"}.get(opts.get("quality", ""), qual))
    if view:
        parts.append(f"{view_label} {view}" if view_label else view)
    cam_labels = (("camera_angle", {"auto": "Auto angle", "eye-level": "Eye-level", "low-angle": "Low angle",
                    "high-angle": "High angle", "overhead": "Overhead", "dutch": "Dutch tilt",
                    "over-shoulder": "Over-shoulder", "pov": "POV", "aerial": "Aerial"}),
                  ("camera_view", {"auto": "Auto view", "wide": "Wide shot", "full": "Full shot", "medium": "Medium shot",
                    "medium-close-up": "Medium close-up", "close-up": "Close-up",
                    "extreme-close-up": "Extreme close-up"}),
                  ("camera_range", {"auto": "Auto range", "close": "Close range", "medium": "Medium range",
                    "long": "Long range", "extreme-long": "Extreme long range"}),
                  ("camera_zoom", {"none": "No zoom", "slow-in": "Slow zoom in",
                    "slow-out": "Slow zoom out", "fast-in": "Fast zoom in",
                    "fast-out": "Fast zoom out"}))
    for key, labels in cam_labels:
        if opts.get(key) in labels:
            parts.append(labels[opts[key]])
    if opts.get("camera_zoom_framing") is not None:
        parts.append(_zoom_label(opts["camera_zoom_framing"]) + " framing")
    return " · ".join(parts)


# --- Reference-image detection (eleventh batch) -----------------------------
# Image/Video chat detects which attached references a prompt points to --
# by position ("image 2", "the second image"), by file name, or by subject
# words in the file name ("the tiger", "the red car") -- and the creation
# uses those only. "both/all references" keeps every image; any doubt or
# no match falls back to ALL references (previous behaviour). The agent
# also gets the used set as vision input with an instruction to verify it
# against the actual image content before generating.
_REF_STOP = {"image", "img", "photo", "picture", "preview", "video", "frame",
             "ref", "reference", "the", "a", "an", "png", "jpg", "jpeg", "webp", "gif"}
_ORDINALS = {"first": 0, "second": 1, "third": 2, "fourth": 3, "fifth": 4,
             "1st": 0, "2nd": 1, "3rd": 2, "4th": 3, "5th": 4}

def detect_reference_images(message: str, ref_images: list):
    """Returns (used, detection_or_None). detection records attached/used/
    skipped (name+path) and the reason, for the reply caption and storage."""
    refs = list(ref_images or [])
    if len(refs) <= 1:
        return refs, None
    text = (message or "").lower()
    if re.search(r"\b(all|both|every|each)\b[^.]{0,30}\b(reference|references|image|images|photo|photos)\b", text) or \
       re.search(r"\buse (all|both|every)\b", text):
        return refs, None
    picked = set(); reasons = []
    for m in re.finditer(r"\b(?:image|photo|picture|reference)\s*#?(\d+)\b", text):
        i = int(m.group(1)) - 1
        if 0 <= i < len(refs): picked.add(i); reasons.append(f"position {i+1}")
    for word, i in _ORDINALS.items():
        if re.search(rf"\b{word}\s+(image|photo|picture|reference)\b", text) and i < len(refs):
            picked.add(i); reasons.append(f"{word} image")
    for i, r in enumerate(refs):
        name = (r.get("name") or r.get("path") or "").lower()
        stem = re.sub(r"\.[a-z0-9]+$", "", os.path.basename(name))
        if stem and stem in text:
            picked.add(i); reasons.append(f"file name '{stem}'"); continue
        tokens = [t for t in re.split(r"[^a-z0-9]+", stem) if len(t) >= 3 and t not in _REF_STOP and not t.isdigit()]
        hits = [t for t in tokens if re.search(rf"\b{re.escape(t)}\b", text)]
        if hits:
            picked.add(i); reasons.append(f"'{hits[0]}' matches {os.path.basename(name)}")
    if not picked or len(picked) == len(refs):
        return refs, None  # doubt / everything pointed to: keep all
    used = [refs[i] for i in sorted(picked)]
    skipped = [refs[i] for i in range(len(refs)) if i not in picked]
    detection = {"attached": len(refs),
                 "used": [{"name": r.get("name"), "path": r.get("path")} for r in used],
                 "skipped": [{"name": r.get("name"), "path": r.get("path")} for r in skipped],
                 "reason": "; ".join(dict.fromkeys(reasons))}
    return used, detection


def _vision_ask_images(prompt: str, loaded: list, label_prefix="Image"):
    """Ask a vision-capable configured provider about numbered images.

    loaded: [{name, mime_type, data, data_b64}]. Returns (text, provider)
    or None on ANY doubt/failure (no provider/key, auth/invalid error,
    timeout) -- callers must fail soft, never block on the check. Same
    provider clients / failover candidates as chat vision input; no new
    provider or key is invented."""
    try:
        provider, model, temp, base_url, api_key = resolve_engine(get_agent("default"))
        candidates = _failover_candidates(provider, model, temp, base_url, api_key)
    except Exception as e:
        log_console("MEDIA", f"Vision check unavailable ({e}).")
        return None
    if len(candidates) > 1 and not api_key and provider not in ("ollama", "custom"):
        candidates = candidates[1:]
    for cand in candidates[:3]:
        prov, mdl = cand["provider"], cand["model"]
        key, url = cand["api_key"], cand["base_url"]
        if not mdl or (not key and prov not in ("ollama", "custom")):
            continue
        try:
            if prov == "genai":
                client = genai.Client(api_key=key, http_options={
                    "api_version": "v1beta", "timeout": MODEL_TIMEOUT * 1000})
                parts = [types.Part.from_text(text=prompt)]
                for i, x in enumerate(loaded):
                    parts.append(types.Part.from_text(
                        text=f"{label_prefix} {i + 1}: {x['name']}"))
                    parts.append(types.Part.from_bytes(
                        data=x["data"], mime_type=x["mime_type"]))
                resp = client.models.generate_content(
                    model=mdl,
                    contents=[types.Content(role="user", parts=parts)],
                    config=types.GenerateContentConfig(**_temperature_kwargs(0 if cand.get('temperature') is not None else None)))
                text = (resp.text or "").strip()
            elif prov in OPENAI_COMPAT_PROVIDERS:
                client = _openai_compat_client(prov, key, url)
                content = [{"type": "text", "text": prompt}]
                for i, x in enumerate(loaded):
                    content.append({"type": "text",
                                    "text": f"{label_prefix} {i + 1}: {x['name']}"})
                    content.append({"type": "image_url", "image_url": {
                        "url": f"data:{x['mime_type']};base64,{x['data_b64']}"}})
                resp = client.chat.completions.create(
                    model=mdl, **_temperature_kwargs(0 if cand.get("temperature") is not None else None),
                    messages=[{"role": "user", "content": content}])
                text = (resp.choices[0].message.content or "").strip()
            elif prov == "claude":
                client = anthropic.Anthropic(api_key=key, base_url=url,
                                             timeout=MODEL_TIMEOUT)
                content = [{"type": "text", "text": prompt}]
                for i, x in enumerate(loaded):
                    content.append({"type": "text",
                                    "text": f"{label_prefix} {i + 1}: {x['name']}"})
                    content.append({"type": "image", "source": {
                        "type": "base64", "media_type": x["mime_type"],
                        "data": x["data_b64"]}})
                # No temperature: anthropic SDK 2.x rejects the kwarg.
                resp = client.messages.create(
                    model=mdl, max_tokens=512,
                    messages=[{"role": "user", "content": content}])
                text = "".join(b.text for b in resp.content
                               if getattr(b, "type", "") == "text").strip()
            else:
                continue
        except Exception as e:
            kind = classify_provider_error(e)
            log_console("MEDIA", _redact_secrets(
                f"Vision check via {prov} failed ({kind}): {e}"))
            if kind in FAILOVER_KINDS:
                _mark_provider_cooldown(prov, kind)
                continue
            return None  # auth/invalid/context: doubt -> caller decides
        return text, prov
    return None


def _vision_pick_references(message: str, refs: list):
    """Ask a vision-capable configured provider which numbered reference
    images the prompt points to. Returns (used_indices, reason, provider)
    or None on ANY doubt/failure (caller then uses ALL references).
    Uses the same provider clients / failover candidates as chat vision
    input in stream_agent_turn; no new provider or key is invented."""
    loaded = []
    for r in refs:
        full = resolve_existing(r.get("path") or "")
        if not full or not os.path.isfile(full):
            return None
        ext = os.path.splitext(full)[1].lower()
        mime = {".png": "image/png", ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg", ".gif": "image/gif",
                ".webp": "image/webp"}.get(ext)
        if not mime:
            return None
        try:
            with open(full, "rb") as f:
                data = f.read(MAX_ATTACHMENT_BYTES)
        except OSError:
            return None
        loaded.append({"name": r.get("name") or os.path.basename(full),
                       "mime_type": mime, "data": data,
                       "data_b64": base64.b64encode(data).decode("ascii")})
    listing = "\n".join(f"Reference {i + 1}: {x['name']}"
                        for i, x in enumerate(loaded))
    prompt = (
        "You decide which attached reference images a creation prompt "
        "points to. The images follow, numbered in attach order.\n"
        f"{listing}\nCreation prompt: {message}\n"
        "Rules: an explicit position ('image 2', 'the second image'), "
        "file name, or a subject/look visible in only some images picks "
        "those. 'All/both/every reference', combining/merging them, or "
        "ANY doubt means ALL of them. Never leave out an image the "
        "prompt might mean. Reply with ONLY JSON: "
        '{"used": [1, 3], "reason": "short reason"} using 1-based '
        "reference numbers.")
    got = _vision_ask_images(prompt, loaded, label_prefix="Reference")
    if not got:
        return None
    text, prov = got
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        log_console("MEDIA", "Reference vision returned no JSON; using all references.")
        return None
    try:
        parsed = json.loads(m.group(0))
        used = sorted({int(i) - 1 for i in parsed.get("used") or []})
    except Exception:
        log_console("MEDIA", "Reference vision reply unparsable; using all references.")
        return None
    if not used or any(i < 0 or i >= len(refs) for i in used):
        return None
    reason = str(parsed.get("reason") or "vision match").strip()[:160]
    return used, reason, prov



def detect_reference_images_vision(message: str, ref_images: list):
    """(used, detection_or_None): vision decides the used set when the
    prompt points to a subset; all references on doubt/failure, and no
    detection record (so no caption) when everything is used. The
    filename heuristic stays only as the explicit all/both shortcut
    check -- it no longer drops references by itself."""
    refs = list(ref_images or [])
    if len(refs) <= 1:
        return refs, None
    text = (message or "").lower()
    if re.search(r"\b(all|both|every|each)\b[^.]{0,30}\b(reference|references|image|images|photo|photos)\b", text) or \
       re.search(r"\buse (all|both|every)\b", text):
        return refs, None
    pick = _vision_pick_references(message, refs)
    if not pick:
        return refs, None
    picked, reason, prov = pick
    if len(picked) >= len(refs):
        return refs, None
    used = [refs[i] for i in picked]
    skipped = [refs[i] for i in range(len(refs)) if i not in picked]
    detection = {"attached": len(refs), "method": "vision",
                 "provider": prov,
                 "used": [{"name": r.get("name"), "path": r.get("path")} for r in used],
                 "skipped": [{"name": r.get("name"), "path": r.get("path")} for r in skipped],
                 "reason": reason}
    log_console("MEDIA", f"Reference detection (vision/{prov}): used "
                + ", ".join(str(r.get("name")) for r in used) + "; left out "
                + ", ".join(str(r.get("name")) for r in skipped))
    return used, detection


# --- Character identity checks + cloned-dialogue pipeline (Video) ----------
# Preview pre-save check and actual-video check compare the generated
# frame(s) against each character sheet (face + signature headwear) with
# the configured vision provider. One correction regeneration naming the
# fault is spent when the check finds a mismatch. Checks are gated on
# sheets being present and a vision provider being configured; any
# check failure/timeout fails soft (Console log, saving never blocks).
VIDEO_RETRY_WAITS = (30, 60, 120)   # auto-retry backoff, 4 attempts total
VIDEO_POLL_SECONDS = 20
_OVERLOAD_MARKERS = ("overload", "model_overloaded", "busy", "unavailable",
                     "503", "500", "429", "rate", "timeout", "timed out",
                     "temporarily", "resource_exhausted", "high demand")


def _is_overloaded_error(err) -> bool:
    txt = str(err or "").lower()
    return any(k in txt for k in _OVERLOAD_MARKERS)


def _load_image_entry(path_or_bytes, name, mime=None):
    """{name, mime_type, data, data_b64} for vision / generation refs,
    or None when the file cannot be read."""
    if isinstance(path_or_bytes, (bytes, bytearray)):
        data = bytes(path_or_bytes)
        mime = mime or "image/png"
    else:
        full = resolve_existing(path_or_bytes or "")
        if not full or not os.path.isfile(full):
            return None
        ext = os.path.splitext(full)[1].lower()
        mime = mime or {".png": "image/png", ".jpg": "image/jpeg",
                        ".jpeg": "image/jpeg", ".gif": "image/gif",
                        ".webp": "image/webp"}.get(ext)
        if not mime:
            return None
        try:
            with open(full, "rb") as f:
                data = f.read(MAX_ATTACHMENT_BYTES)
        except OSError:
            return None
    if not data:
        return None
    return {"name": name, "mime_type": mime, "data": data,
            "data_b64": base64.b64encode(data).decode("ascii")}


def _sheet_reference_attachments(sheets):
    """Sheet images as generation references (identity references), in
    sheet order. Unreadable sheets are named in Console, never silently
    dropped from the direction text."""
    out = []
    for i, sh in enumerate(sheets or []):
        path = sh.get("path") or ""
        name = sh.get("voice_name") or sh.get("name") or f"character {i + 1}"
        entry = _load_image_entry(path, f"character sheet {i + 1} ({name})")
        if entry:
            entry["path"] = path
            out.append(entry)
        else:
            log_console("VIDEO", f"Character sheet image unreadable, "
                                 f"identity reference skipped: {path}")
    return out


def _identity_verdict(prompt, loaded):
    """(ok, fault): ok True/False from the vision reply, None when the
    check could not run or could not be parsed (fail soft)."""
    got = _vision_ask_images(prompt, loaded, label_prefix="Image")
    if not got:
        return None, ""
    text, prov = got
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        log_console("VIDEO", "Identity check returned no JSON; keeping "
                             "the generated frame as-is.")
        return None, ""
    try:
        parsed = json.loads(m.group(0))
    except Exception:
        log_console("VIDEO", "Identity check reply unparsable; keeping "
                             "the generated frame as-is.")
        return None, ""
    ok = parsed.get("matches")
    if not isinstance(ok, bool):
        return None, ""
    fault = str(parsed.get("fault") or "").strip()[:300]
    log_console("VIDEO", f"Identity check via {prov}: "
                         f"{'match' if ok else 'MISMATCH — ' + fault}")
    return ok, fault


def _sheet_names(sheets):
    return [str(sh.get("voice_name") or sh.get("name")
                or f"character {i + 1}")
            for i, sh in enumerate(sheets or [])]


def check_preview_identity(data, ext, sheets):
    """Pre-save check: generated preview (Image 1) vs each sheet
    (Images 2..n). (ok, fault); ok None = check unavailable."""
    if not sheets:
        return None, ""
    mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".webp": "image/webp", ".gif": "image/gif"}.get(
                (ext or "").lower(), "image/png")
    loaded = [_load_image_entry(data, "generated video preview frame", mime)]
    loaded += _sheet_reference_attachments(sheets)
    if len(loaded) < 2 or loaded[0] is None:
        return None, ""
    names = _sheet_names(sheets)
    listing = "; ".join(f"Image {i + 2} is the character sheet for "
                        f"{n}" for i, n in enumerate(names))
    prompt = (
        "Image 1 is a generated video preview frame. " + listing + ". "
        "For EACH character in Image 1, compare against their sheet: "
        "face identity (species, head/face shape, fur/skin colour and "
        "pattern, markings, eye colour/size/spacing, nose/muzzle, "
        "mouth, cheeks, ears) and signature headwear (beanie/hat "
        "design, colour, full head coverage — never shrunk to a small "
        "patch — ears/features on the headwear, position; headwear "
        "animal features must stay on the headwear, not merge into the "
        "face). Headwear must not be dropped or swapped between "
        "characters. Reply with ONLY JSON: {\"matches\": true, "
        "\"fault\": \"\"} when every character matches, otherwise "
        "{\"matches\": false, \"fault\": \"name the character and the "
        "exact face/headwear fault\"}.")
    return _identity_verdict(prompt, loaded)


def check_video_identity(video_full, sheets, dialogue):
    """Actual-video check: frames at dialogue timestamps vs sheets,
    plus speaker mouth movement / other mouths closed. (ok, fault);
    ok None = check unavailable. Bounded: at most 4 frames."""
    if not sheets or not video_full or not os.path.isfile(video_full):
        return None, ""
    if not shutil.which("ffmpeg"):
        log_console("VIDEO", "Identity check skipped: ffmpeg unavailable.")
        return None, ""
    duration = _ffprobe_duration(video_full) or 4
    lines = dialogue or []
    if lines:
        stamps = [duration * (i + 0.5) / len(lines)
                  for i in range(len(lines))][:4]
    else:
        stamps = [duration * 0.25, duration * 0.75]
    loaded = []
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        for i, ts in enumerate(stamps):
            frame = os.path.join(td, f"frame{i}.png")
            r = subprocess.run(
                ["ffmpeg", "-y", "-ss", f"{max(0.0, ts):.2f}", "-i",
                 video_full, "-frames:v", "1", frame],
                capture_output=True, text=True, timeout=60)
            if r.returncode == 0 and os.path.isfile(frame):
                entry = _load_image_entry(
                    frame, f"actual video frame at {ts:.1f}s")
                # _load_image_entry resolves workspace paths; read the
                # temp frame directly when resolution fails.
                if entry is None:
                    with open(frame, "rb") as f:
                        entry = _load_image_entry(
                            f.read(), f"actual video frame at {ts:.1f}s")
                if entry:
                    loaded.append(entry)
    if not loaded:
        log_console("VIDEO", "Identity check skipped: no frames could "
                             "be extracted from the actual video.")
        return None, ""
    n_frames = len(loaded)
    loaded += _sheet_reference_attachments(sheets)
    if len(loaded) <= n_frames:
        return None, ""
    names = _sheet_names(sheets)
    listing = "; ".join(f"Image {n_frames + i + 1} is the character "
                        f"sheet for {n}" for i, n in enumerate(names))
    dialogue_desc = "; ".join(
        f"{names[d['speaker_index']]} says \"{d['line']}\""
        if d.get("speaker_index") is not None
        and d["speaker_index"] < len(names) else f"\"{d.get('line', '')}\""
        for d in lines) or "no dialogue"
    prompt = (
        f"Images 1-{n_frames} are frames from a generated video at "
        f"dialogue moments ({dialogue_desc}). " + listing + ". "
        "Check EACH character: face identity matches their sheet "
        "(species, face shape, colour/pattern, markings, eyes, "
        "nose/muzzle, ears) and signature headwear matches exactly "
        "(design, colour, full head coverage — never shrunk to a "
        "patch — ears/features on the headwear, position; never "
        "dropped or swapped). Also check lip movement: at each "
        "dialogue moment the speaker faces camera with mouth open/"
        "moving for their own line, and every other character's mouth "
        "is closed. Reply with ONLY JSON: {\"matches\": true, "
        "\"fault\": \"\"} when all of that holds, otherwise "
        "{\"matches\": false, \"fault\": \"name the character and the "
        "exact face/headwear/mouth fault\"}.")
    return _identity_verdict(prompt, loaded)


def _zipvoice_runner():
    """Configured ZipVoice runner or None (never a substitute voice)."""
    try:
        from voice_runners import make_voice_runners
        return make_voice_runners(clean_env, WORKSPACE_DIR,
                                  log_console).get("zipvoice_runner")
    except Exception as e:
        log_console("VIDEO", f"ZipVoice runner wiring failed: {e}")
        return None


def _clone_profile_line(profile, text, out_dir):
    """Clone one dialogue line from the profile's exact original sample
    via ZipVoice. Returns the kept take path or raises RuntimeError
    naming why cloning is unavailable/failed. No default voice, ever."""
    from twelfth_voice_story import score_take, verify_transcript
    name = profile.get("name") or profile.get("id") or "profile"
    if profile.get("kind") == "style" or \
            profile.get("source") == "maya1-design":
        raise RuntimeError(
            f"'{name}' is a designed voice style (Maya1), not a clone "
            "sample, so it cannot clone dialogue.")
    sample = profile.get("sample_path") or profile.get("recording_path")
    if not sample:
        raise RuntimeError(
            f"Profile '{name}' has no original sample to clone from.")
    sample_full = resolve_existing(sample)
    if not sample_full or not os.path.isfile(sample_full):
        raise RuntimeError(
            f"The original sample for '{name}' is missing on disk "
            f"({sample}); cloning cannot run.")
    runner = _zipvoice_runner()
    if not callable(runner):
        raise RuntimeError(
            "ZipVoice cloning is not configured, so the cloned dialogue "
            "could not be made and no default voice was substituted. "
            "Set ZIPVOICE_RUNNER_CMD (local runner command receiving "
            "{request_json}) and ZIPVOICE_MODEL_DIR (or provision the "
            "model into workspace/apps/media_studio/models/zipvoice via "
            "ZIPVOICE_MODEL_URL + ZIPVOICE_MODEL_SHA256) in .env, then "
            "recreate the container.")
    model_dir = clean_env("ZIPVOICE_MODEL_DIR") or os.path.join(
        WORKSPACE_DIR, "apps", "media_studio", "models", "zipvoice")
    _legacy_model_dir = os.path.join(WORKSPACE_DIR, "data", "models",
                                     "zipvoice")
    if not (os.path.isdir(model_dir) and os.listdir(model_dir)) and \
            os.path.isdir(_legacy_model_dir) and os.listdir(_legacy_model_dir):
        model_dir = _legacy_model_dir
    if not os.path.isdir(model_dir) or not os.listdir(model_dir):
        raise RuntimeError(
            "The ZipVoice model is not cached/provisioned, so the "
            "cloned dialogue could not be made.")
    locale = profile.get("language") or profile.get("locale") or ""
    try:
        takes = runner(text, sample_full, out_dir, 3,
                       sample_text=profile.get("sample_text", ""),
                       language=locale) or []
    except TypeError:
        takes = runner(text, sample_full, out_dir, 3) or []
    scored = []
    for t in takes:
        if isinstance(t, dict) and t.get("path"):
            path = t["path"]
            if not os.path.isabs(path):
                cand = os.path.join(out_dir, os.path.basename(path))
                path = cand if os.path.isfile(cand) else \
                    (resolve_existing(path) or path)
            scored.append({**t, "path": path,
                           "score": score_take(t, text),
                           "transcript_exact": verify_transcript(
                               text, t.get("transcript") or "")})
    usable = [t for t in scored if t["score"] >= 0
              and t["transcript_exact"] and os.path.isfile(t["path"])]
    if not usable:
        raise RuntimeError(
            f"No ZipVoice take of '{name}' verified word-for-word "
            f"against \"{text}\", so none was kept.")
    return max(usable, key=lambda t: t["score"])["path"]


def _dialogue_clone_plan(job):
    """[(line_dict, profile)] for dialogue lines that have a clone
    profile: the speaker sheet's mapped profile wins; an unattributed
    line uses the selected clone profile. Lines without a clone
    profile are returned in the second list (never default-voiced)."""
    sheets = job.get("character_sheets") or []
    dialogue = job.get("dialogue") or []
    profiles = {str(p.get("id")): p for p in load_voice_profiles()}
    selected = None
    voice = job.get("video_voice") or {}
    sel_id = str(job.get("voice_profile_id")
                 or voice.get("profile_id") or "")
    if sel_id and sel_id in profiles:
        selected = profiles[sel_id]
    plan, uncloned = [], []
    for d in dialogue:
        idx = d.get("speaker_index")
        profile = None
        if idx is not None and 0 <= idx < len(sheets):
            mapped = sheets[idx].get("audio_profile_id")
            if mapped and str(mapped) in profiles:
                profile = profiles[str(mapped)]
        if profile is None and (idx is None or len(sheets) <= 1):
            profile = selected
        if profile is not None and profile.get("kind") != "style":
            plan.append((d, profile))
        else:
            uncloned.append(d)
    return plan, uncloned


def _apply_cloned_dialogue(video_bytes, job):
    """Clone each planned line and mix over the scene audio.
    Returns (bytes, note): on any clone/mix failure the original
    voiceless+scene bytes come back with a plain note — a default
    voice is never substituted."""
    plan, uncloned = _dialogue_clone_plan(job)
    if not plan:
        if uncloned:
            voice = job.get("video_voice") or {}
            if voice and voice.get("kind") in ("server", "persona",
                                               "style"):
                return video_bytes, (
                    f"Dialogue uses the selected {voice.get('label', '')} "
                    "country/server voice in the generated audio (not a "
                    "cloned profile — no clone profile is mapped/selected).")
            return video_bytes, (
                "Dialogue has no mapped/selected clone profile, so no "
                "cloned voice was mixed in and no default voice was "
                "substituted; the clip keeps scene sound only.")
        return video_bytes, ""
    import tempfile
    from thirteenth_video import mix_voice_over_scene
    names = _sheet_names(job.get("character_sheets") or [])
    try:
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "scene.mp4")
            with open(src, "wb") as f:
                f.write(video_bytes)
            duration = _ffprobe_duration(src) or \
                VIDEO_LENGTHS.get((job.get("options") or {}).get(
                    "length", "short"), 4)
            # Sequential line timings: each line starts after the
            # previous cloned line ends (+0.3s gap), from 0.4s.
            voice_tracks = []
            cursor_ms = 400
            for i, (d, profile) in enumerate(plan):
                out_dir = os.path.join(td, f"line{i}")
                os.makedirs(out_dir, exist_ok=True)
                take = _clone_profile_line(profile, d["line"], out_dir)
                voice_tracks.append((take, cursor_ms))
                take_dur = _ffprobe_duration(take) or 1.5
                cursor_ms += int(take_dur * 1000) + 300
                speaker = (names[d["speaker_index"]]
                           if d.get("speaker_index") is not None
                           and d["speaker_index"] < len(names)
                           else profile.get("name", "speaker"))
                log_console("VIDEO", f"Cloned dialogue for {speaker} "
                                     f"from '{profile.get('name')}' "
                                     f"sample: \"{d['line']}\"")
            if cursor_ms / 1000 > duration + 0.5:
                log_console("VIDEO", "Cloned dialogue runs past the clip "
                                     "length; later lines may be cut — "
                                     "use a longer clip length.")
            mixed = os.path.join(td, "mixed.mp4")
            ok, reason = mix_voice_over_scene(src, voice_tracks, mixed)
            if not ok:
                raise RuntimeError(f"mixing cloned dialogue over the "
                                   f"scene audio failed: {reason}")
            with open(mixed, "rb") as f:
                out = f.read()
        note = ("Cloned dialogue mixed over scene sound: "
                + "; ".join(f"{p.get('name')}: \"{d['line']}\""
                            for d, p in plan) + ".")
        if uncloned:
            note += (" Some lines had no clone profile and were left "
                     "unvoiced (no default voice substituted).")
        return out, note
    except Exception as e:
        note = (f"Cloned dialogue could not be made ({e}) The clip is "
                "saved voiceless with scene sound only — no default "
                "voice was substituted. Tap Retry actual video / "
                "Regenerate with audio + voice once cloning is ready.")
        log_console("VIDEO", note)
        return video_bytes, note


def _stored_clip_record(preview_path):
    """Stored clip fidelity: the session record for a preview frame —
    its prompt, options, sheets, dialogue and voice as created, so
    View actual / Retry / Regenerate never pick up current UI picks.
    Returns {} when no session message owns this preview."""
    with CHAT_SESSIONS_LOCK:
        sessions = [dict(s) for s in CHAT_SESSIONS.values()]
    for sess in sessions:
        msgs = sess.get("messages", [])
        for i, m in enumerate(msgs):
            if preview_path not in _message_preview_paths(m):
                continue
            if m.get("media_mode") not in ("video", None) and \
                    not m.get("video_options"):
                continue
            user = next((x for x in reversed(msgs[:i])
                         if x.get("role") == "user"), {})
            src = m if (m.get("video_options")
                        or m.get("character_sheets")) else user
            return {
                "prompt": user.get("content") or "",
                "options": src.get("video_options")
                           or user.get("video_options") or {},
                "character_sheets": src.get("character_sheets")
                                    or user.get("character_sheets") or [],
                "video_profile_sheet_ids":
                    src.get("video_profile_sheet_ids")
                    or user.get("video_profile_sheet_ids") or [],
                "dialogue": src.get("dialogue_attribution")
                            or user.get("dialogue_attribution") or [],
                "video_voice": src.get("video_voice")
                               or user.get("video_voice"),
                "session_id": sess.get("id", ""),
                "youtube_draft": (src.get("youtube_draft")
                                  or user.get("youtube_draft") or {}),
            }
    return {}


def _video_meta_record(video_path):
    """Sidecar meta for a finished clip (preview_path/options/prompt/
    sheets/dialogue/voice), or {}."""
    full = resolve_existing(video_path or "")
    if not full:
        return {}
    try:
        with open(full + ".meta.json", encoding="utf-8") as f:
            meta = json.load(f) or {}
    except Exception:
        return {}
    return meta if isinstance(meta, dict) else {}


def _resolve_preview_frame_path(path):
    """A clip's preview frame: the path itself when it is an image;
    for a finished MP4 (Files → Videos refine), its stored preview
    frame from the meta sidecar, else a first frame extracted beside
    the previews as a sidecar. Returns '' when none can be found."""
    path = (path or "").strip()
    if not path:
        return ""
    if path.lower().endswith(IMAGE_EXTS):
        full = resolve_existing(path)
        return path if full and os.path.isfile(full) else ""
    meta = _video_meta_record(path)
    preview = meta.get("preview_path") or ""
    if preview and preview.lower().endswith(IMAGE_EXTS):
        full = resolve_existing(preview)
        if full and os.path.isfile(full):
            return preview
    full = resolve_existing(path)
    if not full or not os.path.isfile(full) or not shutil.which("ffmpeg"):
        return ""
    stem = re.sub(r"[^a-z0-9_-]", "-",
                  os.path.splitext(os.path.basename(path))[0].lower())[:40]
    rel = f"data/videos/previews/{stem or 'clip'}-frame.png"
    dest = safe_path(rel)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    r = subprocess.run(["ffmpeg", "-y", "-i", full, "-frames:v", "1", dest],
                       capture_output=True, text=True, timeout=120)
    if r.returncode == 0 and os.path.isfile(dest):
        log_console("VIDEO", f"Extracted preview frame {rel} from {path} "
                             "for refinement (no stored preview frame).")
        return rel
    return ""


def video_provider_status() -> dict:
    """Describe the configured video provider without exposing any key."""
    provider = VIDEO_PROVIDER.lower()
    if provider == "genai":
        return {"provider": "genai", "model": VIDEO_MODEL,
                "has_key": bool(ENGINE_CONFIG["keys"].get("genai")),
                "error": None if ENGINE_CONFIG["keys"].get("genai") else
                "No Gemini API key is configured. Set GEMINI_API_KEY to generate actual videos."}
    return {"provider": provider, "model": VIDEO_MODEL, "has_key": False,
            "error": f"Video provider '{provider}' is not supported. Set VIDEO_PROVIDER=genai."}


def _download_veo_video(client, generated_video) -> bytes:
    """Download the bytes of a Veo generated video, tolerating SDK shape changes."""
    video = getattr(generated_video, "video", generated_video)
    # Newer SDK: client.files.download(file=video) returns bytes.
    for attr in ("uri", "gcs_uri"):
        uri = getattr(video, attr, None)
        if uri:
            try:
                data = client.files.download(file=video)
                if isinstance(data, (bytes, bytearray)):
                    return bytes(data)
            except Exception:
                pass
            # Fall back to a plain HTTP fetch of the URI if it is reachable.
            try:
                r = httpx.get(uri, timeout=120)
                r.raise_for_status()
                return r.content
            except Exception:
                pass
    data = getattr(video, "video_bytes", None) or getattr(video, "bytes", None)
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    raise RuntimeError("Veo returned a video I could not download (unexpected response shape).")


def _generate_videos_once(client, motion_prompt, image_bytes, mime, opts,
                          reference_images=None):
    """One Veo generate_videos call from the preview frame. Character
    sheets ride along as ASSET identity reference images after the
    starting frame when the installed SDK supports them
    (GenerateVideosConfig.reference_images); if the provider rejects
    reference images, fail soft to prompt-only with a Console note."""
    config_kwargs = dict(
        aspect_ratio=VIDEO_VIEWS[opts["view"]],
        duration_seconds=VIDEO_LENGTHS[opts["length"]],
        resolution="720p" if opts["quality"] == "low"
        else VIDEO_QUALITIES[opts["quality"]],
    )
    refs = [r for r in (reference_images or []) if r]
    if refs:
        try:
            config_kwargs["reference_images"] = [
                types.VideoGenerationReferenceImage(
                    image=types.Image(image_bytes=r["data"],
                                      mime_type=r["mime_type"]),
                    reference_type=types.VideoGenerationReferenceType.ASSET)
                for r in refs]
        except Exception as e:
            log_console("VIDEO", "Character-sheet identity references "
                                 f"unsupported by this SDK ({e}); "
                                 "generating prompt-only.")
            config_kwargs.pop("reference_images", None)
    try:
        return client.models.generate_videos(
            model=VIDEO_MODEL,
            prompt=motion_prompt,
            image=types.Image(image_bytes=image_bytes, mime_type=mime),
            config=types.GenerateVideosConfig(**config_kwargs),
        )
    except Exception as e:
        txt = str(e).lower()
        if "reference_images" in config_kwargs and not _is_overloaded_error(e) \
                and any(k in txt for k in ("reference", "unsupported",
                                           "invalid argument",
                                           "not supported")):
            log_console("VIDEO", "Veo rejected character-sheet identity "
                                 f"reference images ({e}); retrying "
                                 "prompt-only from the same preview frame.")
            config_kwargs.pop("reference_images", None)
            return client.models.generate_videos(
                model=VIDEO_MODEL,
                prompt=motion_prompt,
                image=types.Image(image_bytes=image_bytes, mime_type=mime),
                config=types.GenerateVideosConfig(**config_kwargs),
            )
        raise


def _omni_generate_and_download(client, motion_prompt, image_bytes, mime,
                                opts, reference_images=None):
    """Gemini Omni 1.2 Flash via Interactions API (Veo preview endpoints
    shut down 2026-10-22). First input image is the exact preview frame;
    character sheets follow as identity references (Omni supports up to
    6 reference images). Native 360p exists, so Low needs no downscale.
    """
    import base64 as _b64
    inputs = [{"type": "image",
               "data": _b64.b64encode(image_bytes).decode(),
               "mime_type": mime}]
    for r in (reference_images or [])[:6]:
        if r:
            inputs.append({"type": "image",
                           "data": _b64.b64encode(r["data"]).decode(),
                           "mime_type": r["mime_type"]})
    inputs.append({"type": "text", "text": motion_prompt})
    interaction = client.interactions.create(
        model=VIDEO_MODEL, input=inputs,
        response_format={"type": "video",
                         "aspect_ratio": VIDEO_VIEWS[opts["view"]],
                         "resolution": "360p" if opts["quality"] == "low"
                         else VIDEO_QUALITIES[opts["quality"]].lower(),
                         "duration": f"{VIDEO_LENGTHS[opts['length']]}s",
                         "delivery": "uri"})
    out = getattr(interaction, "output_video", None)
    if out is None:
        for step in getattr(interaction, "steps", None) or []:
            for part in getattr(step, "content", None) or []:
                if getattr(part, "type", "") == "video":
                    out = part
    if out is None:
        raise RuntimeError("Omni finished without producing a video.")
    data = getattr(out, "data", None)
    if data:
        return _b64.b64decode(data) if isinstance(data, str) else bytes(data)
    uri = getattr(out, "uri", None)
    if not uri:
        raise RuntimeError("Omni returned a video with no data or URI.")
    name = "files/" + str(uri).rstrip("/").split("/")[-1]
    deadline = time.time() + 600
    while time.time() < deadline:
        info = client.files.get(name=name)
        state = getattr(getattr(info, "state", None), "name", "") or ""
        if state == "ACTIVE":
            break
        if state == "FAILED":
            raise RuntimeError("Omni video file processing failed.")
        time.sleep(VIDEO_POLL_SECONDS)
    got = client.files.download(file=uri)
    if isinstance(got, (bytes, bytearray)) and got:
        return bytes(got)
    raise RuntimeError("Omni video download returned no bytes.")

def _veo_generate_and_download(client, motion_prompt, image_bytes, mime,
                               opts, reference_images=None):
    """Generate + poll + download, auto-retrying a busy/overloaded
    generator at EVERY stage (generate call, operation error, download
    failure): 4 attempts, 30/60/120s backoff, always from the same
    preview frame. Non-transient errors raise at once."""
    last_err = None
    for attempt in range(4):
        try:
            if VIDEO_MODEL.lower().startswith("gemini-omni"):
                return _omni_generate_and_download(
                    client, motion_prompt, image_bytes, mime, opts,
                    reference_images=reference_images)
            operation = _generate_videos_once(
                client, motion_prompt, image_bytes, mime, opts,
                reference_images=reference_images)
            deadline = time.time() + 600
            while not getattr(operation, "done", False):
                if time.time() > deadline:
                    raise RuntimeError(
                        "Video generation timed out after 10 minutes.")
                time.sleep(VIDEO_POLL_SECONDS)
                operation = client.operations.get(operation)
            if getattr(operation, "error", None):
                raise RuntimeError(
                    f"Video generation failed: {operation.error}")
            result = getattr(operation, "response", None) or \
                getattr(operation, "result", None)
            generated = getattr(result, "generated_videos", None) or []
            if not generated:
                raise RuntimeError(
                    "Video generation finished without producing a video.")
            video_bytes = _download_veo_video(client, generated[0])
            if not video_bytes:
                raise RuntimeError(
                    "Video generation finished but the video was empty.")
            return video_bytes
        except Exception as e:
            last_err = e
            if not _is_overloaded_error(e) or attempt == 3:
                raise
            wait = VIDEO_RETRY_WAITS[attempt]
            log_console("VIDEO", f"Video generator busy/overloaded "
                                 f"(attempt {attempt + 1}/4) — "
                                 f"auto-retrying from same preview frame "
                                 f"in {wait}s: {e}")
            time.sleep(wait)
    raise last_err  # unreachable; keeps the contract explicit


def _run_actual_video_job(job_id: str):
    """Background worker: generate one real video ONLY from the preview frame.

    Fail-closed: if the preview frame cannot be retrieved, or no video
    provider/key is configured, or generation fails, the job is marked
    failed with an explanation and no substitute source is used.
    Dialogue with a mapped/selected clone profile is NOT spoken by
    Veo: visuals are voiceless with scene sound, each speaker mouths
    their own line, and the line is cloned locally from that
    character's exact sample and mixed over the scene audio.
    """
    with VIDEO_JOBS_LOCK:
        job = VIDEO_JOBS.get(job_id)
    if not job:
        return
    try:
        preview_full = resolve_existing(job["preview_path"])
        if not preview_full or not os.path.isfile(preview_full):
            raise RuntimeError(
                "The preview starting image could not be found, so no actual video "
                "was generated. Ask the agent to create the video preview again.")
        if not preview_full.lower().endswith(IMAGE_EXTS):
            raise RuntimeError("The preview starting image is not an image file.")
        status = video_provider_status()
        if status["error"]:
            raise RuntimeError(status["error"])
        if status["provider"] != "genai":
            raise RuntimeError(status["error"] or "Unsupported video provider.")

        with open(preview_full, "rb") as f:
            image_bytes = f.read()
        mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp", ".gif": "image/gif"}.get(
            os.path.splitext(preview_full)[1].lower(), "image/png")
        opts = job["options"]
        sheets = job.get("character_sheets") or []
        dialogue = job.get("dialogue") or []
        clone_plan, _uncloned = _dialogue_clone_plan(job)
        # Motion-only prompt: the picture is the source; text only directs motion.
        motion_prompt = (job.get("prompt") or "").strip()
        if not motion_prompt:
            motion_prompt = "Animate this exact image: gentle, natural motion that keeps the scene, subject and framing identical to the first frame."
        else:
            motion_prompt = (
                "Animate this exact image as the first frame, keeping the scene, subject "
                "and framing identical to it. Motion only: " + motion_prompt)
        motion_prompt += " " + video_camera_direction(opts) + (
            " Start from this exact preview frame, then move only as "
            "that camera direction requires.")
        if sheets:
            from thirteenth_video import sheet_direction
            motion_prompt += " " + sheet_direction(
                sheets, dialogue, lip_sync=job.get("lip_sync", True))
        motion_prompt += (
            " FACE IDENTITY: every character's face must match their "
            "character sheet front view exactly — species, head/face shape, "
            "fur/skin colour and pattern, markings/stripes in the same "
            "places, eye colour/size/shape/spacing, nose/muzzle shape and "
            "colour, mouth, cheeks and ears — the same face at every angle, "
            "especially the face revealed turning to camera or ending "
            "front-facing; never invent, redesign, swap or average a face. "
            "SIGNATURE HEADWEAR: each character's beanie/hat is copied "
            "exactly from their sheet (design, colour, full head coverage, "
            "ears/features on the headwear, position) — never shrunk to a "
            "patch, dropped or swapped; headwear animal features (pig "
            "eyes/snout on a beanie) stay on the headwear and never merge "
            "into the character's own face. LIP-SYNC TIMING: each speaker "
            "turns face and mouth to camera BEFORE their first word (from a "
            "rear/overhead start, turn early), stays facing camera until "
            "their final word ends, mouth visibly opening/closing/reshaping "
            "word by word with clear jaw movement; nobody mouths before the "
            "first word, in gaps between lines, or after the final word; "
            "non-speakers' mouths stay closed; keep speakers large enough "
            "and camera steady enough during dialogue for mouths to read — "
            "lip-sync accuracy beats extra action/camera movement.")
        if clone_plan:
            # Voiceless visuals + scene sound; cloned lines are mixed
            # in locally afterwards. This overrides any instruction in
            # the user's prompt to speak the dialogue aloud.
            secs = VIDEO_LENGTHS[opts["length"]]
            names = _sheet_names(sheets)
            timings = []
            for i, (d, profile) in enumerate(clone_plan):
                start = secs * i / max(1, len(clone_plan))
                end = secs * (i + 1) / max(1, len(clone_plan))
                speaker = (names[d["speaker_index"]]
                           if d.get("speaker_index") is not None
                           and d["speaker_index"] < len(names)
                           else profile.get("name", "the speaker"))
                timings.append(
                    f"from {start:.1f}s to {end:.1f}s only {speaker} "
                    f"faces camera mouthing \"{d['line']}\" word by word, "
                    "every other mouth closed")
            motion_prompt += (
                " VOICELESS VISUALS: do NOT speak any dialogue or "
                "narration in the generated audio, whatever the prompt "
                "above says — audible scene sound only (ambience, "
                "footsteps, engine/road/wind). Each line is cloned "
                "locally from that character's original voice sample "
                "and mixed over the scene audio afterwards. Mouth "
                "timings: " + "; ".join(timings) + ".")
        else:
            _vv = job.get("video_voice") or {}
            if _vv and dialogue:
                # Country/server voice without a clone profile: Veo
                # speaks it; labelled honestly on the job/meta.
                motion_prompt += (
                    f" Dialogue/narration voice: {_vv.get('label', '')}"
                    + (f" in locale {_vv['locale']}" if _vv.get("locale") else "")
                    + "; speak in that country language/accent, lip-sync "
                      "only the speaker, other mouths closed. (This is "
                      "the selected country/server voice, not a cloned "
                      "profile.)")
            elif dialogue:
                motion_prompt += (
                    " No clone profile is mapped/selected for the "
                    "dialogue, so generate voiceless visuals with scene "
                    "sound only and mouth the lines; no default voice "
                    "may be substituted.")
        reference_images = _sheet_reference_attachments(sheets)
        client = genai.Client(api_key=ENGINE_CONFIG["keys"]["genai"],
                              http_options={"api_version": "v1beta", "timeout": MODEL_TIMEOUT * 1000})
        video_bytes = _veo_generate_and_download(
            client, motion_prompt, image_bytes, mime, opts,
            reference_images=reference_images)
        # Actual-video identity check (sheets only): one correction
        # regeneration naming the fault; check failure never blocks.
        if sheets:
            import tempfile
            with tempfile.TemporaryDirectory() as _td:
                _chk = os.path.join(_td, "check.mp4")
                with open(_chk, "wb") as _f:
                    _f.write(video_bytes)
                _ok, _fault = check_video_identity(_chk, sheets, dialogue)
            if _ok is False:
                log_console("VIDEO", "Actual-video identity check failed "
                                     f"({_fault}); one correction "
                                     "regeneration from the same frame.")
                try:
                    corrected = _veo_generate_and_download(
                        client,
                        motion_prompt + " CORRECTION — the previous "
                        f"generation got this wrong: {_fault}. Fix "
                        "exactly that: face and signature headwear must "
                        "match each character sheet exactly (design, "
                        "colour, full coverage, ears, position), the "
                        "speaker's mouth moves for their own line and "
                        "every other mouth stays closed.",
                        image_bytes, mime, opts,
                        reference_images=reference_images)
                    video_bytes = corrected
                except Exception as _ce:
                    log_console("VIDEO", "Correction regeneration failed "
                                         f"({_ce}); keeping the first "
                                         "generated video.")
        # Cloned dialogue over scene sound (before any 360p downscale,
        # so the downscale keeps the mixed audio).
        video_bytes, clone_note = _apply_cloned_dialogue(video_bytes, job)
        if opts["quality"] == "low" and not VIDEO_MODEL.lower().startswith("gemini-omni"):
            # 360p was below Veo's minimum: downscale the real generated
            # file to 640x360 / 360x640, audio kept (preview parity).
            import tempfile
            _w, _h = (360, 640) if opts["view"] == "portrait" else (640, 360)
            with tempfile.TemporaryDirectory() as _td:
                _src = os.path.join(_td, "in.mp4"); _dst = os.path.join(_td, "out.mp4")
                with open(_src, "wb") as _f: _f.write(video_bytes)
                _r = subprocess.run(["ffmpeg", "-y", "-i", _src, "-vf",
                                     f"scale={_w}:{_h}:flags=lanczos,format=yuv420p",
                                     "-c:v", "libx264", "-c:a", "aac",
                                     "-movflags", "+faststart", _dst],
                                    capture_output=True, text=True, timeout=300)
                if _r.returncode != 0 or not os.path.isfile(_dst):
                    raise RuntimeError(f"360p downscale failed: {_r.stderr[-400:]}")
                with open(_dst, "rb") as _f: video_bytes = _f.read()
            log_console("VIDEO", f"Actual video downscaled to {_w}x{_h} (Low 360p)")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        slug = re.sub(r"[^a-z0-9_-]", "-", os.path.splitext(os.path.basename(job["preview_path"]))[0].lower())[:40] or "video"
        rel = f"data/videos/{slug}-{stamp}.mp4"
        full = safe_path(rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(video_bytes)
        meta = {"preview_path": job["preview_path"], "video_path": rel,
                "options": opts, "prompt": job.get("prompt", ""),
                "video_voice": job.get("video_voice"),
                "voice_profile_id": job.get("voice_profile_id", ""),
                "character_sheets": sheets,
                "video_profile_sheet_ids": job.get(
                    "video_profile_sheet_ids", []),
                "dialogue": dialogue, "clone_note": clone_note,
                "length_label": video_options_label(opts),
                "youtube_draft": job.get("youtube_draft") or {}}
        with open(os.path.join(os.path.dirname(full), os.path.basename(full) + ".meta.json"),
                  "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)
        with VIDEO_JOBS_LOCK:
            job.update({"status": "ready", "video_path": rel, "error": None,
                        "note": clone_note})
        record_outcome("default", "actual_video")
        log_console("VIDEO", f"Actual video ready: {rel} (from {job['preview_path']})")
    except Exception as e:
        _kind, _msg = format_provider_error(e, "genai", VIDEO_MODEL)
        if _is_overloaded_error(e):
            # Plain busy/overloaded wording (the UI keeps the Retry
            # actual video button); detail stays in Console.
            _msg = ("The video generator is busy/overloaded right now — "
                    "it was auto-retried 4 times from the same preview "
                    "frame. Tap Retry actual video to try again.")
        # Usage limit on Veo -> switch to local media_studio: animate the
        # exact preview frame locally with ffmpeg (slow zoom), saved as
        # the actual video with the switch noted on the job.
        if _kind in LIMIT_KINDS and _local_fallback_enabled():
            try:
                note = _local_fallback_handoff("video", {
                    "prompt": job.get("prompt", ""),
                    "preview_path": job.get("preview_path", ""),
                    "options": job.get("options", {})})
                preview_full = resolve_existing(job["preview_path"])
                if not preview_full or not shutil.which("ffmpeg"):
                    raise RuntimeError("ffmpeg or preview frame missing for local video")
                opts = job["options"]
                secs = VIDEO_LENGTHS[opts["length"]]
                w, h = ((360, 640) if opts["view"] == "portrait" else (640, 360)) if opts.get("quality") == "low" else ((720, 1280) if opts["view"] == "portrait" else (1280, 720))
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                slug = re.sub(r"[^a-z0-9_-]", "-",
                              os.path.splitext(os.path.basename(job["preview_path"]))[0].lower())[:40] or "video"
                rel = f"data/videos/{slug}-local-{stamp}.mp4"
                full = safe_path(rel)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                vf = (f"scale={w*2}:{h*2},zoompan=z='min(zoom+0.0015,1.5)'"
                      f":d={secs*25}:s={w}x{h}:fps=25,format=yuv420p")
                r = subprocess.run(["ffmpeg", "-y", "-loop", "1", "-i", preview_full,
                                    "-vf", vf, "-t", str(secs), "-c:v", "libx264",
                                    "-movflags", "+faststart", full],
                                   capture_output=True, text=True, timeout=300)
                if r.returncode != 0 or not os.path.isfile(full):
                    raise RuntimeError(f"local ffmpeg video failed: {r.stderr[-400:]}")
                # Cloned dialogue still mixes over the local clip.
                with open(full, "rb") as _f:
                    _local_bytes = _f.read()
                _local_bytes, _clone_note = _apply_cloned_dialogue(
                    _local_bytes, job)
                with open(full, "wb") as _f:
                    _f.write(_local_bytes)
                if _clone_note:
                    note = (note + " " + _clone_note).strip()
                meta = {"preview_path": job["preview_path"], "video_path": rel,
                        "options": opts, "prompt": job.get("prompt", ""),
                        "local_fallback": note,
                        "video_voice": job.get("video_voice"),
                        "voice_profile_id": job.get("voice_profile_id", ""),
                        "character_sheets": job.get("character_sheets") or [],
                        "video_profile_sheet_ids": job.get(
                            "video_profile_sheet_ids", []),
                        "dialogue": job.get("dialogue") or [],
                        "clone_note": _clone_note,
                        "length_label": video_options_label(opts),
                "youtube_draft": job.get("youtube_draft") or {}}
                with open(full + ".meta.json", "w", encoding="utf-8") as f:
                    json.dump(meta, f, indent=2)
                with VIDEO_JOBS_LOCK:
                    job.update({"status": "ready", "video_path": rel,
                                "error": None, "note": note})
                record_outcome("default", "actual_video")
                log_console("VIDEO", f"Local media_studio video ready: {rel}")
                return
            except Exception as le:
                log_console("VIDEO", f"Local fallback failed: {le}")
                _msg = (_msg or str(e)) + f" Local media_studio fallback also failed: {le}"
        with VIDEO_JOBS_LOCK:
            job.update({"status": "failed",
                        "error": _msg if _kind or _is_overloaded_error(e)
                        else _redact_secrets(str(e))})
        log_console("VIDEO", _redact_secrets(
            f"Actual video failed for {job.get('preview_path')}: {e}"))


def _openai_compat_client(provider, api_key, base_url, timeout=None):
    """OpenAI-compatible chat client (OpenRouter / Custom / Ollama)."""
    url = (base_url or "").rstrip("/")
    if provider == "ollama" and url and not url.endswith("/v1"):
        url = f"{url}/v1"
    return OpenAI(api_key=api_key or "not-needed", base_url=url or None,
                  timeout=timeout or MODEL_TIMEOUT)


def _engine_slots_status():
    """Per-slot Engine status for the UI. Never includes key values."""
    chain = {c["provider"]: c for c in _failover_chain()}
    slots = []
    for prov, slot in PROVIDER_SLOTS.items():
        env_key = slot["env_key"]
        if prov == "ollama":
            has_key, source = True, "local"
        elif env_key and clean_env(env_key):
            has_key, source = True, "env"
        elif ENGINE_CONFIG["keys"].get(prov):
            has_key, source = True, "saved"
        else:
            has_key, source = False, "none"
        slots.append({
            "id": prov, "label": slot["label"], "kind": slot["kind"],
            "base_url": ENGINE_CONFIG["urls"].get(prov, ""),
            "default_url": slot["default_url"],
            "model": current_model(
                prov, ENGINE_CONFIG["models"].get(prov, "")),
            "model_cost": model_cost_info(
                prov, ENGINE_CONFIG["models"].get(prov, "")
                or slot["default_model"]),
            "default_model": slot["default_model"],
            "temperature": _engine_temperature(prov),
            "model_presets": [{"id": m, "cost": model_cost_info(prov, m)}
                              for m in without_deprecated_models(
                                  prov, MODEL_PRESETS.get(prov, []))[0]],
            "has_key": has_key, "key_source": source,
            "key_required": slot["key_required"],
            "env_key": env_key, "env_url": slot["env_url"],
            "capabilities": PROVIDER_CAPABILITIES.get(prov, {}),
            "active": prov == ENGINE_CONFIG["provider"],
            "configured": _provider_configured(prov),
            "failover_position": chain.get(prov, {}).get("position"),
            "failover_priority": chain.get(prov, {}).get("priority"),
            "is_next_provider": bool(chain.get(prov, {}).get("is_next")),
            "in_failover_chain": bool(chain.get(prov, {}).get("configured")),
            "failover_reason": chain.get(prov, {}).get("reason", ""),
            "cooling_down": _provider_cooling_down(prov),
            "cooldown_until": int(_PROVIDER_COOLDOWN_UNTIL.get(prov, 0))
                              if _provider_cooling_down(prov) else 0,
        })
    return slots


def refine_prompt_with_engine(draft: str, style_id: str) -> dict:
    """Rewrite a draft in a professional style.

    Uses the configured LLM engine when a key is available; otherwise falls
    back to a deterministic template that adds only generic style
    conventions around the user's own draft and invents no new subject
    matter. Returns {refined, style, category, mode, used_llm}.
    """
    style_id = LEGACY_REFINE_STYLE_ALIASES.get(style_id, style_id)
    style = REFINE_STYLES.get(style_id)
    if not style:
        return {"error": f"Unknown refine style '{style_id}'."}
    label, category, mode, hint, template = style
    fallback = _refine_fallback(style_id, draft, template)
    provider, model, temp, base_url, api_key = resolve_engine(get_agent("default"))
    candidates = _failover_candidates(provider, model, temp, base_url, api_key)
    # A primary with no key cannot succeed; start on a configured slot.
    if len(candidates) > 1 and not api_key and provider not in ("ollama", "custom"):
        candidates = candidates[1:]
    if not candidates or (not candidates[0]["api_key"]
                          and candidates[0]["provider"] not in ("ollama", "custom")):
        return {"refined": fallback, "style": style_id, "label": label,
                "category": category, "mode": mode, "hint": hint, "used_llm": False,
                "note": "No LLM key is configured, so a style template was used."}
    category_rule = {
        "general": "One short prompt: goal, needed context, and desired output only.",
        "image": "One short line: subject plus key visual descriptors only.",
        "audio": ("Spoken words only — no labels, delivery directions, or "
                  "explanation; punctuation marks the pauses."),
        "video": "One short line: subject, action, camera, light, and mood only.",
    }[category]
    system = (
        f"Rewrite the user's draft as a short {label} {category} prompt "
        f"({hint}). Keep the subject and meaning exactly; invent nothing new. "
        f"{category_rule} Keep it concise. "
        f"Return only the refined prompt, no explanation.")
    switch_notes = []
    tried = []
    for idx, cand in enumerate(candidates):
        provider, model = cand["provider"], cand["model"]
        base_url, api_key, temp = cand["base_url"], cand["api_key"], cand["temperature"]
        if idx == 0 and provider != ENGINE_CONFIG["provider"]:
            switch_notes.append(_record_provider_switch(
                ENGINE_CONFIG["provider"],
                ENGINE_CONFIG["models"].get(ENGINE_CONFIG["provider"], ""),
                provider, model, "cooldown"))
        tried.append(f"{PROVIDER_LABELS.get(provider, provider)} ({model})")
        try:
            if provider == "genai":
                client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta", "timeout": MODEL_TIMEOUT * 1000})
                resp = client.models.generate_content(
                    model=model, contents=[types.Content(role="user", parts=[types.Part.from_text(text=draft)])],
                    config=types.GenerateContentConfig(system_instruction=system, **_temperature_kwargs(temp)))
                refined = (resp.text or "").strip()
            elif provider in OPENAI_COMPAT_PROVIDERS:
                client = _openai_compat_client(provider, api_key, base_url)
                resp = client.chat.completions.create(
                    model=model, **_temperature_kwargs(temp),
                    messages=[{"role": "system", "content": system}, {"role": "user", "content": draft}])
                refined = (resp.choices[0].message.content or "").strip()
            elif provider == "claude":
                client = anthropic.Anthropic(api_key=api_key, base_url=base_url, timeout=MODEL_TIMEOUT)
                # No temperature: anthropic SDK 2.x rejects the kwarg.
                resp = client.messages.create(model=model, max_tokens=2048, system=system,
                                              messages=[{"role": "user", "content": draft}])
                refined = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
            else:
                refined = ""
            if not refined:
                raise RuntimeError("Empty response from engine.")
            # Provider switches were recorded in Console only; the
            # result carries only the refined prompt.
            if idx > 0 or switch_notes:
                _keep_switched_provider_active(provider, model)
            return {"refined": refined, "style": style_id, "label": label,
                    "category": category, "mode": mode, "hint": hint, "used_llm": True,
                    "provider": provider, "model": model}
        except Exception as e:
            kind = classify_provider_error(e)
            if kind in FAILOVER_KINDS and idx < len(candidates) - 1:
                _mark_provider_cooldown(provider, kind)
                nxt = candidates[idx + 1]
                switch_notes.append(_record_provider_switch(
                    provider, model, nxt["provider"], nxt["model"], kind))
                continue
            _kind, _msg = format_provider_error(e, provider, model)
            if len(tried) > 1 and _kind in FAILOVER_KINDS:
                _msg += (" Auto-switch tried, in order: " + " \u2192 ".join(tried) +
                         ". All configured providers are at their limit or unavailable.")
            log_console("ERROR", _redact_secrets(
                f"LLM refine failed: {_msg} Using template fallback."))
            return {"refined": fallback, "style": style_id, "label": label,
                    "category": category, "mode": mode, "hint": hint, "used_llm": False,
                    "error_kind": _kind,
                    "note": "A style template was used instead; details are "
                            "in the Console log."}

# ---------------------------------------------------------------------------
# BASIC WORKSPACE TOOLS
# ---------------------------------------------------------------------------
# Heavy/runtime trees never belong in a file listing: a localhost
# workspace with app venvs + node_modules holds 30k+ files, and
# walking/stat-ing all of it over a Windows bind mount made
# /api/files huge and minutes-slow, so Files showed empty while
# Apps (apps/ scan only) and Engine (static slots) listed fine.
FILES_PRUNE_DIRS = {"__pycache__", ".venv", "node_modules", ".twelfth",
                    ".logs", ".git", ".next", "dist", "build"}

def tool_list_files(category: str = "") -> str:
    out = []
    for root, dirs, files in os.walk(WORKSPACE_DIR):
        dirs[:] = sorted(d for d in dirs
                         if not d.startswith(".")
                         and d not in FILES_PRUNE_DIRS)
        for fn in sorted(files):
            rel = rel_of(os.path.join(root, fn))
            if category and not rel.startswith(category.strip("/") + "/"):
                continue
            out.append(rel)
    out.sort()
    out = out[:500]
    log_console("FILES", f"Listed {len(out)} file(s){' in ' + category if category else ''}")
    return json.dumps(out)


def tool_read_file(path: str) -> str:
    full = resolve_existing(path)
    if not full or not os.path.isfile(full):
        log_console("FILES", f"Read failed: {path} not found")
        return f"Error: {path} does not exist. Use list_files to see exact paths."
    if is_secret_workspace_rel(rel_of(full)):
        return ("Error: secret config files are not read into chat; "
                "edit workspace/" + rel_of(full) +
                " in owner-authenticated Files/Web IDE.")
    with open(full, "r", encoding="utf-8", errors="replace") as f:
        raw = f.read()
    content = raw[:12000]
    if len(raw) > 12000:
        content += "\n...[truncated at 12000 chars - use edit_file for targeted changes rather than rewriting the whole file]"
    log_console("FILES", f"Read {len(content)} chars from {rel_of(full)}")
    return content


def _linked_source(name: str, url: str) -> str:
    """Short linked source name for a bullet; the full URL is the link
    target only and is never printed as text."""
    src = str(name or "Source").replace("[", "").replace("]", "").strip() or "Source"
    url = str(url or "").strip()
    if url.startswith(("http://", "https://")) and " " not in url and ")" not in url:
        return f"[{src}]({url})"
    return src


def _search_bullets(results, url_key: str, source_of) -> str:
    # Professional bullet format: bold title + linked source name,
    # snippet indented under its bullet. No full URLs printed.
    lines = []
    for r in results:
        title = str(r.get("title") or "").strip().replace("[", "").replace("]", "")
        cite = _linked_source(source_of(r), r.get(url_key) or "")
        date = f", {r.get('date')}" if r.get("date") else ""
        lines.append(f"- **{title}** — {cite}{date}")
        if r.get("body"):
            lines.append(f"  {str(r.get('body')).strip()}")
    return "\n".join(lines)


def tool_search_news(query: str) -> str:
    log_console("NEWS", f"Searching live news for: {query}")
    try:
        results = DDGS().news(query, max_results=5)
        if results:
            return _search_bullets(results, "url",
                                   lambda r: r.get("source") or "Source")
    except Exception as e:
        log_console("NEWS", f"DDGS search error: {e}; trying RSS sources")
    news = fetch_live_news(topic=query, limit=5)
    if news["items"]:
        return _search_bullets(
            [{"title": i["title"], "url": i["link"],
              "source": i["source"], "date": i["published"],
              "body": i["summary"]} for i in news["items"]],
            "url", lambda r: r.get("source") or "Source")
    log_console("NEWS", "News search failed for "
                f"{query}: {'; '.join(news['errors'])}")
    return ("No recent news articles found for that query — every "
            "live source returned nothing (detail in Console).")


def tool_search_web(query: str) -> str:
    """General web search (DDGS text) for Chat: facts, docs, how-tos
    and anything that is not specifically current news."""
    log_console("WEB", f"Searching the web for: {query}")
    try:
        results = DDGS().text(query, max_results=5)
        if not results:
            return "No web results found for that query."
        from urllib.parse import urlparse

        def _host(r):
            host = (urlparse(str(r.get("href") or "")).hostname or "").lower()
            return host[4:] if host.startswith("www.") else (host or "Source")

        return _search_bullets(results, "href", _host)
    except Exception as e:
        log_console("WEB", f"Search error: {e}")
        return f"Web search failed: {e}"


# ---------------------------------------------------------------------------
# BUILDERS: agents, model profiles, tools, apps
# ---------------------------------------------------------------------------
def tool_create_agent(args: dict, require_approval: bool):
    aid = str(args.get("id", "")).strip().lower()
    tools = args.get("tools") or []
    if isinstance(tools, str):
        tools = [t.strip() for t in tools.split(",") if t.strip()]
    data = {
        "name": args.get("name", aid),
        "role": args.get("role", ""),
        "tools": list(tools),
        "model_profile": args.get("model_profile", "") or "",
    }
    return do_write(agent_project_rel(aid), json.dumps(data, indent=2), require_approval)


def tool_create_model(args: dict, require_approval: bool):
    name = str(args.get("name", "")).strip().lower()
    data = {
        "description": args.get("description", ""),
        "provider": args.get("provider", ""),
        "model": current_model(str(args.get("provider", "")).strip().lower(),
                               str(args.get("model", "") or "")),
        "temperature": (None if args.get("temperature") is None else float(args["temperature"])),  # null/absent = unset
    }
    if args.get("base_url"):
        data["base_url"] = args["base_url"]
    return do_write(f"apps/_core/models/{name}.json", json.dumps(data, indent=2), require_approval)


def tool_create_tool(args: dict, require_approval: bool):
    name = str(args.get("name", "")).strip()
    raw_params = args.get("parameters_json") or "{}"
    try:
        params = json.loads(raw_params) if isinstance(raw_params, str) else dict(raw_params)
        if not isinstance(params, dict):
            raise ValueError("must be a JSON object")
    except Exception as e:
        return f"Error: parameters_json is not valid JSON schema: {e}", []
    params.setdefault("type", "object")
    params.setdefault("properties", {})
    meta = {"description": args.get("description", ""), "parameters": params}
    code = args.get("code", "")
    # validate both files before writing either one
    for rel, content in ((f"apps/_core/tools/{name}.py", code), (f"apps/_core/tools/{name}.json", json.dumps(meta, indent=2))):
        err = validate_content(rel, content)
        if err:
            return f"Error: {err}", []
    msg1, a1 = do_write(f"apps/_core/tools/{name}.py", code, require_approval)
    msg2, a2 = do_write(f"apps/_core/tools/{name}.json", json.dumps(meta, indent=2), require_approval)
    suffix = "" if require_approval else f" Tool '{name}' is live now: agents can call it on their very next step."
    return f"{msg1} {msg2}{suffix}", a1 + a2


def tool_create_app(args: dict, require_approval: bool):
    name = str(args.get("name", "")).strip().lower()
    if not SLUG_RE.match(name):
        return "Error: app name must be lowercase letters, digits, '-' or '_'.", []
    files = args.get("files") or []
    if not files:
        return "Error: provide at least one file in 'files'.", []
    planned = []
    try:
        for f in files:
            parts = clean_parts(f.get("path", ""))
            if not parts:
                return "Error: every file needs a path.", []
            planned.append(("apps/" + name + "/" + "/".join(parts), f.get("content", "")))
    except ValueError as e:
        return f"Error: {e}", []
    paths = [p for p, _ in planned]
    entry = next((p.split("/", 2)[2] for p in paths if p.endswith("/main.py") and p.count("/") == 2), None) \
        or next((p.split("/", 2)[2] for p in paths if p.endswith("/index.html") and p.count("/") == 2), paths[0].split("/", 2)[2])
    manifest = json.dumps({"name": name, "description": args.get("description", ""), "entry": entry}, indent=2)
    planned.append((f"apps/{name}/app.json", manifest))
    for rel, content in planned:
        err = validate_content(rel, content)
        if err:
            return f"Error: {err}", []
    msgs, approvals = [], []
    for rel, content in planned:
        m, a = do_write(rel, content, require_approval)
        msgs.append(m)
        approvals += a
    kind = "server (main.py, listens on $PORT)" if entry == "main.py" else "static page"
    tail = "" if require_approval else f" Start it with manage_app(action='run', name='{name}')."
    return f"Created app '{name}' ({kind}) with {len(planned)} file(s).{tail}", approvals


# ---------------------------------------------------------------------------
# RUNNING CODE: dynamic tools, scripts, apps
# ---------------------------------------------------------------------------
TOOL_RUNNER = (
    "import sys, json, importlib.util\n"
    "path, args = sys.argv[1], json.loads(sys.argv[2])\n"
    "spec = importlib.util.spec_from_file_location('dyn_tool', path)\n"
    "mod = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(mod)\n"
    "out = mod.run(**args)\n"
    "print(out if isinstance(out, str) else json.dumps(out, default=str))\n"
)


def load_dynamic_tools() -> dict:
    """Re-read project tool meta on every call (apps/_core/tools/ for
    shared/custom tools, manifest tools per project), live immediately."""
    tools = {}
    for jp in sorted(glob.glob(os.path.join(TOOLS_DIR, "*.json"))) + \
            sorted(glob.glob(os.path.join(APPS_DIR, "_core", "tools",
                                          "*.json"))):
        name = os.path.basename(jp)[:-5]
        if name in BUILTIN_TOOL_NAMES or not TOOL_NAME_RE.match(name):
            continue
        # Pruned media tools remain as tombstone files (snapshot route
        # cannot delete); never offer them to the model -- their .py has
        # no run(), so calling one crashed with
        # "AttributeError: module 'dyn_tool' has no attribute 'run'".
        try:
            from thirteenth_video import REMOVED_TOOL_NAMES as _RTN
        except Exception:
            _RTN = set()
        if name in _RTN:
            continue
        if not os.path.exists(os.path.join(os.path.dirname(jp),
                                           name + ".py")):
            continue
        try:
            with open(jp, "r", encoding="utf-8") as f:
                meta = json.load(f)
            if meta.get("removed"):
                continue
            params = meta.get("parameters") or {"type": "object", "properties": {}}
            params.setdefault("type", "object")
            params.setdefault("properties", {})
            tools[name] = {"description": meta.get("description", name), "parameters": params}
        except Exception as e:
            log_console("TOOLS", f"Skipped invalid tool {name}: {e}")
    # Package tools win over legacy tools/<name>.json + .py.
    for pkg in load_capability_packages():
        for t in pkg["tools"]:
            if t["name"] in BUILTIN_TOOL_NAMES or not t["meta"] or not t["code"]:
                continue
            if not (os.path.isfile(os.path.join(pkg["dir"], t["meta"]))
                    and os.path.isfile(os.path.join(pkg["dir"], t["code"]))):
                continue
            try:
                with open(os.path.join(pkg["dir"], t["meta"]),
                          encoding="utf-8") as f:
                    meta = json.load(f)
                if meta.get("removed"):
                    continue
                params = meta.get("parameters") or {"type": "object", "properties": {}}
                params.setdefault("type", "object")
                params.setdefault("properties", {})
                tools[t["name"]] = {
                    "description": meta.get("description", t["name"]),
                    "parameters": params, "package": pkg["id"]}
            except Exception as e:
                log_console("PACKAGES",
                            f"Skipped package tool {t['name']}: {e}")
    # Project tools folders scan: a tool dropped under
    # apps/<project>/tools/ registers even when a populated
    # localhost manifest predates it (mp4_converter, Hoang Dec 31).
    for jp in sorted(glob.glob(os.path.join(
            APPS_DIR, "*", "tools", "*.json"))):
        name = os.path.basename(jp)[:-5]
        if name in tools or name in BUILTIN_TOOL_NAMES or \
                not TOOL_NAME_RE.match(name):
            continue
        if not os.path.isfile(os.path.join(os.path.dirname(jp),
                                           name + ".py")):
            continue
        try:
            with open(jp, "r", encoding="utf-8") as f:
                meta = json.load(f)
            if meta.get("removed"):
                continue
            params = meta.get("parameters") or {
                "type": "object", "properties": {}}
            params.setdefault("type", "object")
            params.setdefault("properties", {})
            tools[name] = {
                "description": meta.get("description", name),
                "parameters": params,
                "package": os.path.basename(
                    os.path.dirname(os.path.dirname(jp)))}
        except Exception as e:
            log_console("TOOLS", f"Skipped invalid tool {name}: {e}")
    return tools


def run_dynamic_tool(name: str, args: dict) -> str:
    try:
        from thirteenth_video import REMOVED_TOOL_NAMES as _RTN
    except Exception:
        _RTN = set()
    if name in _RTN:
        return (f"Error: tool '{name}' was removed -- Media Studio "
                "handles image/video/audio/story creation directly.")
    path = package_tool_path(name) or os.path.join(
        APPS_DIR, "_core", "tools", name + ".py")
    log_console("TOOLS", f"Running custom tool {name}({args})")
    try:
        r = subprocess.run(
            [sys.executable, "-c", TOOL_RUNNER, path, json.dumps(args)],
            cwd=IMAGES_DIR, env=sandbox_env(), capture_output=True, text=True, timeout=TOOL_TIMEOUT
        )
    except subprocess.TimeoutExpired:
        return f"Error: tool '{name}' timed out after {TOOL_TIMEOUT}s (set TOOL_TIMEOUT to allow longer)."
    if r.returncode != 0:
        return f"Error: tool '{name}' failed (exit {r.returncode}):\n{r.stderr[-2500:]}"
    return (r.stdout or "(no output)")[:8000]


def tool_run_python(path: str, args: str = "", timeout=60) -> str:
    full = resolve_existing(path)
    if not full or not full.endswith(".py") or not os.path.isfile(full):
        return f"Error: {path} is not an existing .py file in the workspace."
    try:
        t = max(1, min(int(timeout or 60), 120))
    except Exception:
        t = 60
    log_console("RUN", f"python {rel_of(full)} {args}")
    try:
        r = subprocess.run(
            [sys.executable, full] + shlex.split(args or ""),
            cwd=os.path.dirname(full), env=sandbox_env(), capture_output=True, text=True, timeout=t
        )
    except subprocess.TimeoutExpired:
        return f"Error: timed out after {t}s."
    out = f"exit code: {r.returncode}\n--- stdout ---\n{r.stdout[-4000:]}\n--- stderr ---\n{r.stderr[-2500:]}"
    return out


APP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


def _app_dir(name: str) -> str:
    if not APP_NAME_RE.match(name or ""):
        raise ValueError("Invalid app name.")
    return safe_path(f"apps/{name}")


def _app_log(name: str) -> str:
    return os.path.join(LOG_DIR, f"{name}.log")


def _tail(path: str, n: int = 3000) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - n))
            return f.read().decode("utf-8", errors="replace")
    except Exception:
        return ""


def _is_running(name: str) -> bool:
    info = RUNNING_APPS.get(name)
    return bool(info and info["proc"].poll() is None)


def _port_free(p: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", p)) != 0


def app_start(name: str) -> str:
    d = _app_dir(name)
    if not os.path.isdir(d):
        return f"Error: apps/{name}/ does not exist."
    if _is_running(name):
        return f"'{name}' is already running at http://localhost:{RUNNING_APPS[name]['port']}"
    if os.path.exists(os.path.join(d, "main.py")):
        used = {i["port"] for n, i in RUNNING_APPS.items() if _is_running(n)}
        port = next((p for p in APP_PORTS if p not in used and _port_free(p)), None)
        if port is None:
            return f"Error: no free port in {APP_PORTS[0]}-{APP_PORTS[-1]}. Stop another app first."
        logf = open(_app_log(name), "ab")
        proc = subprocess.Popen(
            [sys.executable, "main.py"], cwd=d, env=sandbox_env(PORT=port),
            stdout=logf, stderr=subprocess.STDOUT
        )
        RUNNING_APPS[name] = {"proc": proc, "port": port, "started": time.time()}
        BACKEND_STATES[name] = {"phase": "running", "port": port, "exit_code": None, "proc": proc}
        time.sleep(1.5)
        if proc.poll() is not None:
            RUNNING_APPS.pop(name, None)
            return f"Error: '{name}' exited immediately (code {proc.returncode}). Log:\n{_tail(_app_log(name))}"
        log_console("APPS", f"Started {name} on port {port}")
        return f"'{name}' is running at http://localhost:{port} (host port {port})."
    if os.path.exists(os.path.join(d, "index.html")):
        return f"'{name}' is a static app, served at /apps/{name}/ - nothing to start."
    return f"Error: apps/{name}/ has neither main.py nor index.html."


def app_stop(name: str) -> str:
    _app_dir(name)
    info = RUNNING_APPS.pop(name, None)
    if not info or info["proc"].poll() is not None:
        BACKEND_STATES[name] = {"phase": "stopped", "exit_code": None}
        return f"'{name}' is not running."
    BACKEND_STATES[name] = {"phase": "stopping", "exit_code": None, "proc": info["proc"]}
    info["proc"].terminate()
    try:
        info["proc"].wait(timeout=5)
    except subprocess.TimeoutExpired:
        info["proc"].kill()
    BACKEND_STATES[name] = {"phase": "stopped", "exit_code": None}
    log_console("APPS", f"Stopped {name}")
    return f"Stopped '{name}'."


def tool_manage_app(action: str, name: str = "") -> str:
    action = (action or "").lower()
    if action == "status":
        apps = list_apps_info()
        return json.dumps(apps) if apps else "No apps yet."
    if action == "run":
        return app_start(name)
    if action == "stop":
        return app_stop(name)
    if action == "restart":
        app_stop(name)
        return app_start(name)
    if action == "logs":
        _app_dir(name)
        return _tail(_app_log(name)) or "(no logs yet)"
    return "Error: action must be run, stop, restart, status or logs."



MARK_LVIII_CLONE_URL = "https://github.com/FatihMakes/Mark-LVIII"
_MARK_LVIII_PLACEHOLDER_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>Mark-LVIII — not cloned yet</title>
<style>body{font-family:system-ui,sans-serif;background:#0d1117;color:#e6edf3;
margin:0;padding:32px;line-height:1.55}code{background:#161b22;padding:2px 6px;
border-radius:4px}a{color:#58a6ff}</style></head><body>
<h2>Mark-LVIII is not cloned on this machine yet</h2>
<p>This is a placeholder card. The Mark-LVIII code was never vendored into
the Agent Bench repo (its preview copy held a live config key), and the
Docker bind mount shadows the image seed, so localhost had no
<code>apps/Mark-LVIII/</code> folder to list.</p>
<p>Click <b>⬇ Clone Mark-LVIII</b> on its row in the Workspace Apps list
(left) to clone <a href="https://github.com/FatihMakes/Mark-LVIII">
github.com/FatihMakes/Mark-LVIII</a> into <code>apps/Mark-LVIII/</code>,
replacing this placeholder. Then Run starts its real <code>main.py</code>
GUI bridge. Owner token required, same as Import.</p>
</body></html>
"""


# Empty template only -- NO real key ever goes in the repo. The
# tracked copy lives at workspace/apps/Mark-LVIII/config/
# api_keys.json (empty template only -- never commit a real key;
# .dockerignore keeps any real filled-in copy out of the image, and
# startup recreates the empty template missing-only in the live
# workspace, then Mark's GUI / Engine key-pull writes it).
MARK_LVIII_CONFIG_TEMPLATE = {
    "os_system": "linux",
    "gemini_api_key": "",
    "local_only": False,
}


def seed_mark_lviii_config_template():
    """Seed apps/Mark-LVIII/config/api_keys.json missing-only.

    Hoang asked for the file in the repo; only the empty template
    structure is pushed (no real keys/secrets -- the runtime file is
    gitignored). If the runtime file is missing (fresh clone, config
    dir not in upstream git), create it from the template so Mark's
    GUI initialize field has a writable file to save into. An
    existing file -- empty, invalid, or holding a real key -- is
    NEVER overwritten here (empty/invalid repair is
    initialize_gemini_from_env's job, preserving manual keys)."""
    try:
        os.makedirs(APPS_DIR, exist_ok=True)
        # Exact live path workspace/apps/Mark-LVIII/config/api_keys.json
        # must exist for Mark to initialise; create the folder chain
        # missing-only even before the placeholder/clone lands. An
        # existing case-variant folder wins (never a duplicate tree).
        folder = os.path.join(APPS_DIR, "Mark-LVIII")
        for entry in os.listdir(APPS_DIR):
            if entry.lower() == "mark-lviii" and os.path.isdir(
                    os.path.join(APPS_DIR, entry)):
                folder = os.path.join(APPS_DIR, entry)
                break
        config_dir = os.path.join(folder, "config")
        config_path = os.path.join(config_dir, "api_keys.json")
        # Nested-duplicate adoption (Hoang, Dec 26): a save through
        # the apps/workspace/apps/... spelling used to land in a
        # second tree Mark never reads. If that duplicate holds a
        # configured config and the one live copy does not, adopt it
        # into the live path (atomic, 0600, values never logged);
        # the duplicate file is left untouched, and a configured
        # live copy always wins.
        def _configured(path):
            try:
                data = json.loads(open(path, encoding="utf-8-sig").read())
            except Exception:
                return False
            if not isinstance(data, dict):
                return False
            key = str(data.get("gemini_api_key") or "").strip()
            local = data.get("local_only")
            local = local if isinstance(local, bool) else \
                str(local or "").strip().lower() in ("true", "yes", "on", "1")
            providers = data.get("providers") \
                if isinstance(data.get("providers"), dict) else {}
            return bool((key and "your" not in key.lower()
                         and "placeholder" not in key.lower())
                        or local
                        or str(providers.get("mode") or "").lower() == "pipeline")
        if not _configured(config_path):
            app_base = os.path.basename(folder)
            for dup in (
                    os.path.join(APPS_DIR, "workspace", "apps", app_base,
                                 "config", "api_keys.json"),
                    os.path.join(WORKSPACE_DIR, "workspace", "apps",
                                 app_base, "config", "api_keys.json"),
                    os.path.join(folder, "workspace", "apps", app_base,
                                 "config", "api_keys.json")):
                if os.path.isfile(dup) and _configured(dup):
                    os.makedirs(config_dir, exist_ok=True)
                    payload = open(dup, encoding="utf-8-sig").read()
                    tmp = config_path + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        f.write(payload)
                    try:
                        os.chmod(tmp, 0o600)
                    except OSError:
                        pass
                    os.replace(tmp, config_path)
                    log_console(
                        "APPS",
                        "Adopted Mark-LVIII config from the nested "
                        "duplicate path into the one live "
                        "workspace/apps/Mark-LVIII/config/api_keys.json "
                        "(duplicate left untouched; value not logged).")
                    break
        if os.path.exists(config_path):
            try:  # tighten only; content/manual key never touched
                os.chmod(config_path, 0o600)
            except OSError:
                pass
            return  # missing-only: never overwrite a runtime config
        os.makedirs(config_dir, exist_ok=True)
        # Owner-writable app+config dirs, or the seeded file
        # lands in a read-only dir and Mark's GUI save fails.
        for _d in (folder, config_dir):
            try:
                os.chmod(_d, (os.stat(_d).st_mode & 0o777) | 0o700)
            except OSError:
                pass
        tmp = config_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(MARK_LVIII_CONFIG_TEMPLATE, f, indent=2)
            f.write("\n")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, config_path)
        log_console("APPS", "Seeded Mark-LVIII config template "
                            "(empty api_keys.json, missing-only; "
                            "enter the key in the GUI or Engine).")
        return
    except Exception as e:  # never block the apps list on seeding
        log_console("APPS", f"Mark-LVIII config template seed failed: {e}")


def seed_mark_lviii_placeholder():
    """Show Mark-LVIII in Apps on localhost even before it is cloned.

    Root cause of "not show up on my localhost": Mark-LVIII exists only
    in the hosted preview workspace; the repo export inventoried it by
    path/size and never vendored it (config/api_keys.json held a live
    key), and compose bind-mounts the host ./workspace over the image
    seed, so no apps/Mark-LVIII folder ever reached localhost and the
    folder scan had nothing to auto-register.

    Seed a clearly-labelled placeholder (app.json + index.html +
    README) into the live workspace apps/ when no Mark-LVIII folder
    with files exists, so the card always shows with a one-click Clone
    (Import, replace=true). Never overwrites a real clone (any
    case-variant folder with files wins) and never resurrects an app
    the user deleted (registry tombstone)."""
    try:
        reg_path = os.path.join(WORKSPACE_DIR, ".twelfth",
                                "apps_registry.json")
        try:
            with open(reg_path, encoding="utf-8") as f:
                tomb = {str(t).lower()
                        for t in json.load(f).get("tombstones", [])}
        except Exception:
            tomb = set()
        if "mark-lviii" in tomb:
            return
        os.makedirs(APPS_DIR, exist_ok=True)
        for entry in os.listdir(APPS_DIR):
            full = os.path.join(APPS_DIR, entry)
            if entry.lower() == "mark-lviii" and os.path.isdir(full) and \
                    any(fns for _, _, fns in os.walk(full)):
                return  # real clone (or placeholder) already present
        dest = os.path.join(APPS_DIR, "Mark-LVIII")
        os.makedirs(dest, exist_ok=True)
        with open(os.path.join(dest, "app.json"), "w",
                  encoding="utf-8") as f:
            json.dump({
                "name": "Mark-LVIII",
                "description": "Not cloned yet — click ⬇ Clone Mark-LVIII "
                               "to fetch it from GitHub, then Run.",
                "placeholder": True,
                "clone_url": MARK_LVIII_CLONE_URL,
            }, f, indent=2)
        with open(os.path.join(dest, "index.html"), "w",
                  encoding="utf-8") as f:
            f.write(_MARK_LVIII_PLACEHOLDER_HTML)
        with open(os.path.join(dest, "README.md"), "w",
                  encoding="utf-8") as f:
            f.write("# Mark-LVIII (placeholder)\n\nNot cloned yet. Use "
                    "the ⬇ Clone Mark-LVIII button in Apps, or Import "
                    f"{MARK_LVIII_CLONE_URL} with name Mark-LVIII and "
                    "replace ticked.\n")
        log_console("APPS", "Seeded Mark-LVIII placeholder card "
                            "(not cloned yet; Clone button in Apps).")
    except Exception as e:  # never block the apps list on seeding
        log_console("APPS", f"Mark-LVIII placeholder seed failed: {e}")


BUILTIN_APPS = ("_core", "ancestry_tree", "media_studio", "voice_studio",
                "git_deployer")
# Removed Dec 31 at Hoang's direction ("delete the youtube_ai_console
# apps (not needed there)"): never listed/seeded again; a leftover
# folder on a populated localhost is migrated (Google auth files to
# .agentbench/youtube/) and deleted by
# _youtube_migrate_auth_and_remove_console().
REMOVED_APPS = {"youtube_ai_console"}


def seed_builtin_apps():
    """Seed preview builtin apps into the LIVE workspace apps/.

    Root cause of "localhost apps missing lots of features": compose
    bind-mounts host ./workspace over the image seed, so apps that only
    exist in the image/preview (ancestry_tree, ...)
    never reach localhost. The tracked workspace/ tree is the live
    /app/workspace root itself, so there is no second source to copy
    from; this only runs when a repo checkout workspace differs from
    the live root. Never overwrite, never resurrect tombstones."""
    try:
        import shutil as _sh
        seed_dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "workspace", "apps")
        if os.path.realpath(os.path.dirname(seed_dir)) == \
                os.path.realpath(WORKSPACE_DIR):
            return  # live root is the tracked tree; nothing to copy
        if not os.path.isdir(seed_dir):
            return
        try:
            with open(os.path.join(WORKSPACE_DIR, ".twelfth",
                                   "apps_registry.json"), encoding="utf-8") as f:
                tomb = {str(t).lower() for t in json.load(f).get("tombstones", [])}
        except Exception:
            tomb = set()
        os.makedirs(APPS_DIR, exist_ok=True)
        existing = {e.lower(): e for e in os.listdir(APPS_DIR)}
        for name in BUILTIN_APPS:
            if name.lower() in tomb:
                continue
            src = os.path.join(seed_dir, name)
            if not os.path.isdir(src):
                continue
            dest = os.path.join(APPS_DIR, existing.get(name.lower(), name))
            copied = []
            for root, dirs, names in os.walk(src):
                dirs[:] = [d for d in dirs
                           if d not in ("__pycache__", ".venv")]
                rel_root = os.path.relpath(root, src)
                dest_root = dest if rel_root == "." else os.path.join(
                    dest, rel_root)
                os.makedirs(dest_root, exist_ok=True)
                for fn in names:
                    if fn in ("api_keys.json", "engine_config.json",
                              "token.json", "client_secrets.json") or \
                            fn.startswith(".env"):
                        continue
                    target = os.path.join(dest_root, fn)
                    if os.path.exists(target):
                        continue  # missing-only, never overwrite
                    _sh.copy2(os.path.join(root, fn), target)
                    copied.append(fn)
            if copied:
                log_console("APPS", f"Seeded builtin app {name} missing "
                                    f"file(s) into workspace/apps/{name}/: "
                                    + ", ".join(sorted(copied)))
    except Exception as e:
        log_console("APPS", f"Builtin apps seed failed: {e}")


_LEGACY_MIGRATED = False


def migrate_legacy_project_files():
    """Move legacy project files into their proper app, delete legacy.

    Hoang, 2026-12-30: "git deployer stuff in data /agent move to its
    proper app (same for other files)", then confirmed go-ahead
    including deletions. Runs once per process (seed_workspace_
    structure calls it before its early return, so the Docker bind
    mount is covered too):

    - agents/<id>.json -> its project agent file (core -> _core);
      pruned-agent tombstones are deleted, not moved.
    - tools/<name>.py/.json -> apps/git_deployer/tools/ for
      git_deployer, apps/media_studio/tools/ for voice runners,
      else apps/_core/tools/; pruned-tool tombstones deleted.
    - models/<name>.json -> apps/_core/models/.
    - packages/<id>/... -> apps/<id>/... (known ids; an unknown
      package with no apps/<id>/ is left and logged, never guessed).
    - data/<known-app>/... -> apps/<app>/data/...;
      data/sample_family.json -> ancestry_tree data,
      data/internet_access_agent.md -> _core data,
      data/media_agents_registry.json -> media_studio data.
    A legacy file newer than the project copy wins (copied over
    first); an identical/older legacy copy is simply removed.
    Shared data/ (sessions, media, voice profiles) is untouched.
    Empty legacy folders are removed. Failures are logged per file
    and never block startup."""
    global _LEGACY_MIGRATED
    if _LEGACY_MIGRATED:
        return
    _LEGACY_MIGRATED = True
    moved, removed = [], []

    def _is_tombstone(path):
        try:
            with open(path, encoding="utf-8") as fh:
                return bool(json.load(fh).get("removed"))
        except Exception:
            return False

    def _move(src, dest_rel):
        dest = os.path.join(WORKSPACE_DIR, dest_rel)
        try:
            if os.path.realpath(src) == os.path.realpath(dest):
                return
            if os.path.isfile(dest):
                if os.path.getmtime(src) > os.path.getmtime(dest):
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    shutil.copy2(src, dest)
                    moved.append(dest_rel + " (newer legacy adopted)")
                os.unlink(src)
                removed.append(os.path.relpath(src, WORKSPACE_DIR)
                               .replace(os.sep, "/"))
            else:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.move(src, dest)
                moved.append(dest_rel)
        except OSError as e:
            log_console("FILES", f"Legacy move skipped for {src}: {e}")

    try:
        for src in sorted(glob.glob(os.path.join(AGENTS_DIR, "*.json"))):
            aid = os.path.basename(src)[:-5]
            if _is_tombstone(src):
                os.unlink(src)
                removed.append(f"agents/{aid}.json (tombstone)")
            else:
                _move(src, agent_project_rel(aid))
        for src in sorted(glob.glob(os.path.join(TOOLS_DIR, "*"))):
            if not os.path.isfile(src):
                continue
            fn = os.path.basename(src)
            stem = fn.rsplit(".", 1)[0]
            meta = os.path.join(TOOLS_DIR, stem + ".json")
            if os.path.isfile(meta) and _is_tombstone(meta):
                os.unlink(src)
                removed.append(f"tools/{fn} (tombstone)")
            elif fn.startswith("git_deployer."):
                _move(src, f"apps/git_deployer/tools/{fn}")
            elif fn in ("zipvoice_runner.py", "maya1_runner.py"):
                _move(src, f"apps/media_studio/tools/{fn}")
            else:
                _move(src, f"apps/_core/tools/{fn}")
        for src in sorted(glob.glob(os.path.join(MODELS_DIR, "*"))):
            if os.path.isfile(src) and os.path.basename(src) != ".gitkeep":
                _move(src, "apps/_core/models/" + os.path.basename(src))
        for pkg_dir in sorted(glob.glob(os.path.join(PACKAGES_DIR, "*"))):
            if not os.path.isdir(pkg_dir):
                continue
            pid = os.path.basename(pkg_dir)
            # packages/mark-lviii manifest belongs to apps/Mark-LVIII.
            app = "Mark-LVIII" if pid.lower() == "mark-lviii" else pid
            if not os.path.isdir(os.path.join(APPS_DIR, app)):
                log_console("FILES", f"Legacy packages/{pid}/ left in "
                                     f"place: no apps/{app}/ project.")
                continue
            for root, dirs, names in os.walk(pkg_dir):
                dirs[:] = [d for d in dirs if d != "__pycache__"]
                for fn in names:
                    src = os.path.join(root, fn)
                    rel = os.path.relpath(src, pkg_dir).replace(os.sep, "/")
                    if rel == "manifest.json" and os.path.isfile(
                            os.path.join(APPS_DIR, app, "manifest.json")):
                        # Superseded by the project manifest (which
                        # points at apps/<app>/data|models); never
                        # adopt the older packages/ copy over it.
                        os.unlink(src)
                        removed.append(f"packages/{pid}/manifest.json "
                                       "(superseded)")
                    elif rel in ("tool.json", "tool.py"):
                        _move(src, f"apps/{app}/tools/{app}."
                                   + rel.rsplit(".", 1)[1])
                    else:
                        _move(src, f"apps/{app}/{rel}")
        for app in ("git_deployer", "ancestry_tree", "media_studio",
                    "voice_studio"):
            base = os.path.join(WORKSPACE_DIR, "data", app)
            for root, dirs, names in os.walk(base):
                dirs[:] = [d for d in dirs if d != "__pycache__"]
                for fn in names:
                    src = os.path.join(root, fn)
                    rel = os.path.relpath(src, base).replace(os.sep, "/")
                    _move(src, f"apps/{app}/data/{rel}")
        for src_rel, dest_rel in (
                ("data/sample_family.json",
                 "apps/ancestry_tree/data/sample_family.json"),
                ("data/internet_access_agent.md",
                 "apps/_core/data/internet_access_agent.md"),
                ("data/media_agents_registry.json",
                 "apps/media_studio/data/media_agents_registry.json")):
            src = os.path.join(WORKSPACE_DIR, src_rel)
            if os.path.isfile(src):
                _move(src, dest_rel)
        # Remove now-empty legacy folders (deepest first).
        for base in (AGENTS_DIR, TOOLS_DIR, MODELS_DIR, PACKAGES_DIR,
                     os.path.join(WORKSPACE_DIR, "data", "git_deployer"),
                     os.path.join(WORKSPACE_DIR, "data", "ancestry_tree"),
                     os.path.join(WORKSPACE_DIR, "data", "media_studio"),
                     os.path.join(WORKSPACE_DIR, "data", "voice_studio")):
            for root, dirs, names in os.walk(base, topdown=False):
                if "__pycache__" in dirs:
                    shutil.rmtree(os.path.join(root, "__pycache__"),
                                  ignore_errors=True)
                try:
                    os.rmdir(root)
                except OSError:
                    pass
        if moved or removed:
            log_console("FILES", "Legacy project files moved to their "
                        "proper app: " + (", ".join(sorted(moved)) or "-")
                        + "; legacy copies removed: "
                        + (", ".join(sorted(removed)) or "-"))
    except Exception as e:
        log_console("FILES", f"Legacy project migration skipped: {e}")


def seed_workspace_structure():
    """Parity structure for a populated localhost workspace.

    Preview and localhost share apps/<project>/ + shared data/
    structure/features; media/sessions stay in preview. Copy only
    missing seed structure files into the live bind-mounted
    workspace -- never overwrite, never copy secrets or
    session/media metadata. Legacy project files are moved into
    their proper app first (migrate_legacy_project_files)."""
    migrate_legacy_project_files()
    try:
        seed_dir = os.path.join(BASE_DIR, "workspace")
        if not os.path.isdir(seed_dir) or \
                os.path.realpath(seed_dir) == os.path.realpath(WORKSPACE_DIR):
            return  # live root is the tracked tree; nothing to copy
        skip_rels = {"data/chat_sessions.json",
                     "data/chat_project_folders.json",
                     "data/media_project_folders.json",
                     "data/movies.json", "data/character_sheets.json",
                     "data/voice_profiles.json",
                     "data/preview_export.json"}
        copied = []
        # Project folders first: manifest + agent(s) + tools/ + data/ +
        # models/ for every seeded apps/<project>/, missing-only. Where
        # a legacy counterpart holds the user's real content
        # (agents/<id>.json, tools/<name>.*, data/<app>/app-data.json,
        # models/<name>.json) that content is adopted into the project
        # folder instead of the seed copy shadowing it.
        for mp in sorted(glob.glob(os.path.join(
                seed_dir, "apps", "*", "manifest.json"))):
            proj = os.path.basename(os.path.dirname(mp))
            try:
                with open(mp, encoding="utf-8") as fh:
                    man = json.load(fh)
            except Exception:
                continue
            rels = [f"apps/{proj}/manifest.json"]
            for a in _manifest_agents(man):
                rels.append(f"apps/{proj}/{a['file']}")
            for t in (man.get("tools") or []):
                if isinstance(t, dict):
                    for k in ("meta", "code"):
                        if t.get(k):
                            rels.append(f"apps/{proj}/{t[k]}")
            for sub in ("data", "models"):
                base = os.path.join(seed_dir, "apps", proj, sub)
                for root, dirs, names in os.walk(base):
                    dirs[:] = [d for d in dirs if d not in
                               ("__pycache__", ".venv")]
                    for fn in names:
                        rels.append(os.path.relpath(
                            os.path.join(root, fn), seed_dir).replace(os.sep, "/"))
            for rel in rels:
                if is_secret_workspace_rel(rel):
                    continue
                dest = os.path.join(WORKSPACE_DIR, rel)
                if os.path.exists(dest):
                    continue
                src = os.path.join(seed_dir, rel)
                # Adopt legacy user content where it exists.
                legacy = None
                parts = rel.split("/")
                if len(parts) == 3 and parts[2] == "agent.json":
                    aid = man.get("agent_id") or ""
                    legacy = os.path.join(WORKSPACE_DIR, "agents",
                                          f"{aid}.json") if aid else None
                elif len(parts) == 4 and parts[2] == "agents":
                    legacy = os.path.join(WORKSPACE_DIR, "agents", parts[3])
                elif len(parts) == 4 and parts[2] == "tools":
                    legacy = os.path.join(WORKSPACE_DIR, "tools", parts[3])
                elif len(parts) == 4 and parts[2] == "models":
                    legacy = os.path.join(WORKSPACE_DIR, "models", parts[3])
                elif rel.endswith("/data/app-data.json"):
                    legacy = os.path.join(WORKSPACE_DIR, "data", proj,
                                          "app-data.json")
                if legacy and os.path.isfile(legacy):
                    src = legacy
                if not os.path.isfile(src) or os.path.islink(src):
                    continue
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.copy2(src, dest)
                copied.append(rel)
        for cat in ("data",):
            src_cat = os.path.join(seed_dir, cat)
            if not os.path.isdir(src_cat):
                continue
            for root, dirs, names in os.walk(src_cat):
                dirs[:] = [d for d in dirs
                           if d not in ("__pycache__", ".venv", ".logs",
                                        ".twelfth")]
                rel_root = os.path.relpath(root, seed_dir).replace(os.sep, "/")
                dest_root = os.path.join(WORKSPACE_DIR, rel_root)
                os.makedirs(dest_root, exist_ok=True)
                for fn in names:
                    rel = rel_root + "/" + fn
                    if rel in skip_rels or is_secret_workspace_rel(rel):
                        continue
                    src = os.path.join(root, fn)
                    # Skip pruned tombstones: preview does not show them.
                    if cat in ("agents", "tools") and fn.endswith(".json"):
                        try:
                            with open(src, encoding="utf-8") as fh:
                                if json.load(fh).get("removed"):
                                    continue
                        except Exception:
                            pass
                    if cat == "tools" and fn.endswith(".py"):
                        meta = src[:-3] + ".json"
                        try:
                            with open(meta, encoding="utf-8") as fh:
                                if json.load(fh).get("removed"):
                                    continue
                        except Exception:
                            pass
                    dest = os.path.join(dest_root, fn)
                    if os.path.exists(dest) or os.path.islink(src):
                        continue
                    shutil.copy2(src, dest)
                    copied.append(rel)
        if copied:
            log_console("FILES", "Seeded missing workspace structure "
                                 "file(s): " + ", ".join(sorted(copied)))
    except Exception as e:
        log_console("FILES", f"Workspace structure seed failed: {e}")


def list_apps_info() -> list:
    seed_workspace_structure()
    seed_mark_lviii_placeholder()
    seed_mark_lviii_config_template()
    seed_builtin_apps()
    _youtube_migrate_auth_and_remove_console()
    out = []
    for d in sorted(glob.glob(os.path.join(APPS_DIR, "*"))):
        if not os.path.isdir(d):
            continue
        name = os.path.basename(d)
        if name.startswith("_") or name in REMOVED_APPS:
            continue  # _core is a project folder; removed apps never list
        manifest = {}
        try:
            with open(os.path.join(d, "app.json"), "r", encoding="utf-8") as f:
                manifest = json.load(f)
        except Exception:
            pass
        kind = "server" if os.path.exists(os.path.join(d, "main.py")) else (
            "static" if os.path.exists(os.path.join(d, "index.html")) else "empty")
        running = _is_running(name)
        _state = BACKEND_STATES.get(name) or {}
        _phase = _state.get("phase")
        # GUI apps (Mark-LVIII Qt window) never listen on a port, so a
        # live process stuck at phase "waiting" with a ready marker in
        # this run's log is running, not initializing forever.
        _gui_ready = False
        if running and _phase in ("starting", "waiting"):
            try:
                _log = _tail(os.path.join(
                    WORKSPACE_DIR, ".twelfth", "logs", f"{name}.log"), 12000).lower()
                _gui_ready = any(m in _log for m in (
                    "initialised", "initialized", "sys: awake", "listening",
                    "gemini live session", "connected to gemini",
                    "session connected", "online."))
            except Exception:
                _gui_ready = False
        if kind != "server":
            backend_status = "static"
        elif _gui_ready:
            backend_status = "running"
        elif _phase in ("starting", "installing", "waiting", "stopping"):
            backend_status = _phase
        elif running:
            backend_status = "running"
        elif _phase == "failed" or _state.get("exit_code") is not None:
            backend_status = "failed"
        else:
            backend_status = "stopped"
        _pkg = package_for_app(name)
        out.append({
            "name": name,
            "package": ({"id": _pkg["id"], "name": _pkg["name"],
                         "kind": _pkg["kind"],
                         "visibility": _pkg["visibility"],
                         "agent_id": _pkg["agent_id"],
                         "tools": [t["name"] for t in _pkg["tools"]],
                         "data_dir": _pkg["data_dir"],
                         "description": _pkg["description"]}
                        if _pkg else None),
            "description": manifest.get("description", "") or (_pkg["description"] if _pkg else ""),
            "placeholder": bool(manifest.get("placeholder")),
            "clone_url": manifest.get("clone_url", ""),
            "type": kind,
            "running": running,
            "backend_status": backend_status,
            "backend_alive": running,
            "gui": bool(name.lower() == "mark-lviii" or manifest.get("gui")),
            "gui_ready": _gui_ready,
            "port": RUNNING_APPS[name]["port"] if running else None,
            # Front-end the viewer can run live in the browser: a static
            # index.html, or (for server apps) a stored front-end page.
            # Hybrid (index.html + main.py): viewer must go through the
            # backend proxy same-origin, never the standalone static
            # page, or button fetch() calls miss main.py entirely.
            "kind": kind,
            "has_main_py": os.path.exists(os.path.join(d, "main.py")),
            "has_frontend": os.path.exists(os.path.join(d, "index.html")),
            "hybrid": bool(os.path.exists(os.path.join(d, "main.py"))
                           and os.path.exists(os.path.join(d, "index.html"))),
            "frontend_url": f"/apps/{name}/" if os.path.exists(os.path.join(d, "index.html")) else None,
            "pages": sorted(os.path.relpath(os.path.join(r, fn), d).replace(os.sep, "/")
                            for r, dns, fns in os.walk(d)
                            if ".venv" not in r and "__pycache__" not in r
                            for fn in fns if fn.lower().endswith((".html", ".htm")))[:50],
            "file_count": sum(len(fns) for _, _, fns in os.walk(d)),
            "viewer_url": (f"/api/apps/{name}/backend/proxy/" if kind == "server"
                           else f"/apps/{name}/"
                           if os.path.exists(os.path.join(d, "index.html")) else None),
        })
    return out


@atexit.register
def _stop_all_apps():
    for info in list(RUNNING_APPS.values()):
        try:
            info["proc"].terminate()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# DELEGATION (Director -> sub agents)
# ---------------------------------------------------------------------------
def run_agent_blocking(agent_id: str, task: str, require_approval: bool, depth: int):
    refresh_agents()
    with AGENTS_LOCK:
        known = list(AGENTS.keys())
    if agent_id not in known:
        return f"Error: unknown agent '{agent_id}'. Known agents: {known}", []
    log_console("DIRECTOR", f"Delegating to [{agent_id}]: {task[:120]}")
    approvals = []
    text = "".join(stream_agent_turn(
        agent_id, [{"role": "user", "content": task}], save_to_chat=False,
        require_write_approval=require_approval, depth=depth, approvals_out=approvals
    ))
    return (text.strip() or "(sub agent returned no text)")[:6000], approvals


# ---------------------------------------------------------------------------
# TOOL SCHEMAS + DISPATCH
# ---------------------------------------------------------------------------
def _fn(name, description, properties=None, required=None):
    params = {"type": "object", "properties": properties or {}}
    if required:
        params["required"] = required
    return {"type": "function", "function": {"name": name, "description": description, "parameters": params}}


_S = {"type": "string"}
CATEGORY_ENUM = {"type": "string", "enum": list(CATEGORIES.keys()),
                 "description": "Folder category. " + " | ".join(f"{k}: {v}" for k, v in CATEGORIES.items())}

BUILTIN_TOOLS = [
    _fn("list_files", "List files in the workspace (relative paths, e.g. apps/_core/tools/x.py). Optionally filter by category.",
        {"category": CATEGORY_ENUM}),
    _fn("read_file", "Read a workspace file by relative path (e.g. apps/todo/main.py).",
        {"path": _S}, ["path"]),
    _fn("write_file", "Create or overwrite a text file. Files are always placed inside a category folder "
        "(apps, data). For apps use path '<app>/<file>' with category 'apps'; agents/tools/models live under apps/<project>/.",
        {"path": _S, "content": _S, "category": CATEGORY_ENUM}, ["path", "content"]),
    _fn("edit_file", "Modify an existing file by replacing text that occurs exactly once. Prefer this over rewriting whole files.",
        {"path": _S, "old_text": _S, "new_text": _S}, ["path", "old_text", "new_text"]),
    _fn("search_news", "Search for current news headlines and recent events. "
        "Results come back as professional bullets with the source name as a "
        "Markdown link; present them that way and never print a full URL.",
        {"query": _S}, ["query"]),
    _fn("search_web", "Search the general web for current facts, documentation, "
        "how-tos and other non-news information. Results come back as "
        "professional bullets with the source name as a Markdown link; "
        "present them that way and never print a full URL.",
        {"query": _S}, ["query"]),
    _fn("create_agent", "Create or update a sub agent (saved to agents/<id>.json, usable immediately in Chat and via delegate_task).",
        {"id": {"type": "string", "description": "slug: lowercase letters, digits, - or _"},
         "name": _S, "role": {"type": "string", "description": "System instructions for the agent."},
         "tools": {"type": "array", "items": _S, "description": "Optional allow-list of tool names. Empty = all tools."},
         "model_profile": {"type": "string", "description": "Optional name of a profile in models/."}},
        ["id", "name", "role"]),
    _fn("create_model", "Create or update a model profile (saved to models/<name>.json) that agents can reference via model_profile.",
        {"name": _S, "provider": {"type": "string", "enum": list(VALID_PROVIDERS)}, "model": _S,
         "temperature": {"type": ["number", "null"], "description": "Optional; omit or null = unset (provider default, not sent)."}, "base_url": _S, "description": _S},
        ["name", "provider", "model"]),
    _fn("create_tool", "Create or update a custom Python tool (saves tools/<name>.py + tools/<name>.json). "
        "The code must define `def run(**kwargs)` returning a string. It becomes callable by agents immediately.",
        {"name": {"type": "string", "description": "snake_case tool name"},
         "description": _S,
         "parameters_json": {"type": "string", "description": 'JSON-schema string, e.g. {"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}'},
         "code": {"type": "string", "description": "Full Python source of the module."}},
        ["name", "description", "code"]),
    _fn("create_app", "Create an application in apps/<name>/. Include main.py (a server reading the PORT env var, "
        "FastAPI/uvicorn/httpx are installed) or index.html (static). Then launch it with manage_app.",
        {"name": _S, "description": _S,
         "files": {"type": "array", "description": "Files relative to the app folder.",
                   "items": {"type": "object", "properties": {"path": _S, "content": _S}, "required": ["path", "content"]}}},
        ["name", "files"]),
    _fn("run_python", "Run a .py file from the workspace and return its output (60s default timeout). Use it to test tools and scripts.",
        {"path": _S, "args": {"type": "string", "description": "Command-line arguments"}, "timeout": {"type": "integer"}},
        ["path"]),
    _fn("manage_app", "Run, stop, restart, check status of, or read logs from an app in apps/.",
        {"action": {"type": "string", "enum": ["run", "stop", "restart", "status", "logs"]}, "name": _S},
        ["action"]),
    _fn("delegate_task", "Hand a task to a registered sub agent and receive its final answer. The sub agent can use "
        "every tool and every tool/model/app created so far.",
        {"agent_id": _S, "task": {"type": "string", "description": "Complete, self-contained instructions."}},
        ["agent_id", "task"]),
]
CORE_TOOLS = {"list_files", "read_file"}


def build_tool_schemas(agent: dict, depth: int) -> list:
    schemas = [t for t in BUILTIN_TOOLS if not (depth > 0 and t["function"]["name"] == "delegate_task")]
    for name, meta in load_dynamic_tools().items():
        schemas.append(_fn(name, meta["description"], meta["parameters"]["properties"],
                           meta["parameters"].get("required")))
    allow = set(agent.get("tools") or [])
    if allow:
        schemas = [t for t in schemas if t["function"]["name"] in allow or t["function"]["name"] in CORE_TOOLS]
    return schemas


def run_tool_dispatch(fn: str, args: dict, require_write_approval: bool = False, depth: int = 0):
    """Returns (result_text, [approval records])."""
    try:
        if fn == "list_files":
            return tool_list_files(args.get("category", "")), []
        if fn == "read_file":
            return tool_read_file(args.get("path") or args.get("filename", "")), []
        if fn == "search_news":
            return tool_search_news(args.get("query", "")), []
        if fn == "search_web":
            return tool_search_web(args.get("query", "")), []
        if fn == "write_file":
            rel = normalize_rel(args.get("path") or args.get("filename", ""), args.get("category", ""))
            return do_write(rel, args.get("content", ""), require_write_approval)
        if fn == "edit_file":
            return do_edit(args.get("path", ""), args.get("old_text", ""), args.get("new_text", ""), require_write_approval)
        if fn == "create_agent":
            return tool_create_agent(args, require_write_approval)
        if fn == "create_model":
            return tool_create_model(args, require_write_approval)
        if fn == "create_tool":
            return tool_create_tool(args, require_write_approval)
        if fn == "create_app":
            return tool_create_app(args, require_write_approval)
        if fn == "run_python":
            return tool_run_python(args.get("path", ""), args.get("args", ""), args.get("timeout", 60)), []
        if fn == "manage_app":
            return tool_manage_app(args.get("action", ""), args.get("name", "")), []
        if fn == "delegate_task" and depth == 0:
            return run_agent_blocking(args.get("agent_id", ""), args.get("task", ""), require_write_approval, depth + 1)
        if fn in load_dynamic_tools():
            return run_dynamic_tool(fn, args), []
        return "Unknown tool.", []
    except Exception as e:
        log_console("ERROR", f"Tool {fn} failed: {e}")
        return f"Tool error: {e}", []


# ---------------------------------------------------------------------------
# ENGINE RESOLUTION (global engine, optionally overridden by an agent's model profile)
# ---------------------------------------------------------------------------
def resolve_engine(agent: dict):
    provider = ENGINE_CONFIG["provider"]
    model = ENGINE_CONFIG["models"].get(provider) or ENGINE_CONFIG["model"]
    temp = _engine_temperature(provider)  # this engine only; None = unset
    base_url = ENGINE_CONFIG["urls"].get(provider, "")
    prof_name = agent.get("model_profile")
    if prof_name:
        try:
            _prof_path = model_profile_paths().get(prof_name, (None, ""))[0]
            if not _prof_path:
                raise FileNotFoundError(f"model profile {prof_name}")
            with open(_prof_path, "r", encoding="utf-8") as f:
                prof = json.load(f)
            provider = str(prof.get("provider", provider)).strip().lower()
            _profile_provider_valid = provider in VALID_PROVIDERS
            if not _profile_provider_valid:
                log_console(
                    "ENGINE",
                    f"Model profile '{prof_name}' names provider "
                    f"'{provider}', which is not an Engine provider "
                    "(removed from Engine); using the "
                    f"global Engine provider {ENGINE_CONFIG['provider']}.")
                provider = ENGINE_CONFIG["provider"]
                model = (ENGINE_CONFIG["models"].get(provider)
                         or ENGINE_CONFIG["model"])
            if _profile_provider_valid:
                # A removed provider's model/base URL must never be
                # carried onto the fallback slot.
                _prof_model = str(prof.get("model", model) or "")
                _repl = deprecated_model_replacement(provider, _prof_model)
                if _repl:
                    log_console(
                        "ENGINE",
                        f"Model profile '{prof_name}' named deprecated "
                        f"model {_prof_model}; removed and replaced "
                        f"with {_repl}.")
                model = _repl or _prof_model
                base_url = prof.get("base_url") or ENGINE_CONFIG["urls"].get(provider, "")
                if "temperature" not in prof:
                    temp = _engine_temperature(provider)
            if "temperature" in prof:
                _pt = prof.get("temperature")
                temp = None if _pt is None else float(_pt)
        except Exception as e:
            log_console("ENGINE", f"Model profile '{prof_name}' unavailable ({e}); using global engine")
    return (provider, current_model(provider, model), temp, base_url,
            ENGINE_CONFIG["keys"].get(provider, ""))


WORKSPACE_GUIDE = (
    "You work inside a shared workspace organised by project: "
    "apps/<project>/ holds each project's manifest.json, agent(s), tools/, data/, models/ and app entry; "
    "core Chat/Director agents, shared tools and model profiles live in apps/_core/; "
    "data/ is shared data only (sessions, generated media, uploads, notes). "
    "Legacy agents/ tools/ models/ packages/ paths fold to the proper apps/<project>/ folder. "
    "Use list_files/read_file to inspect, edit_file for small changes, run_python and manage_app to test and run things. "
    "Project agents/tools/models are picked up live - no restart needed. "
    "When code produces images or drawings, save them under $WORKSPACE_DIR/data/images/ (custom tools start with that as their working directory); "
    "the UI then shows a preview with a download button automatically."
)


def approval_marker(ap: dict) -> str:
    payload = {"id": ap["id"], "filename": ap["path"], "kind": ap["kind"], "preview": ap["preview"][:600]}
    b64 = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    return f"\n[[APPROVAL:{b64}]]"


# ---------------------------------------------------------------------------
# STREAMING GENERATOR ACROSS ALL 5 ENGINES
# ---------------------------------------------------------------------------
def stream_agent_turn(agent_id: str, history: list, save_to_chat: bool = True,
                      require_write_approval: bool = False, extra_system: str = "",
                      depth: int = 0, approvals_out=None, media_attachments: list = None,
                      allow_tools: bool = True,
                      chat_default_on_exhaustion: bool = False):
    # media_attachments: [{path, mime_type, data_b64}] — attached images shown
    # to the model (vision) alongside the latest user message.
    # chat_default_on_exhaustion: Chat surfaces only (main Chat text mode
    # and Director plain chat). When every candidate in the failover
    # chain fails with quota/rate-limit/temporary-unavailable and no
    # partial answer was streamed, the exact default response above is
    # yielded as the final assistant answer (and saved like one).
    # Delegation, Director objective/loop, clip refine and media/audio
    # surfaces leave it off and keep their existing failure handling.
    refresh_agents()
    agent = get_agent(agent_id)
    provider, model, temp, base_url, api_key = resolve_engine(agent)
    openai_tools = build_tool_schemas(agent, depth) if allow_tools else []
    claude_tools = [
        {"name": t["function"]["name"], "description": t["function"]["description"],
         "input_schema": t["function"]["parameters"]}
        for t in openai_tools
    ]

    sys_prompt = (f"You are {agent['name']}. {agent['role']}\n\n{WORKSPACE_GUIDE}"
                  "\n\nFor current facts, news or recent events, use the "
                  "search_news/search_web tools first and cite what they "
                  "return. Never claim a live fetch returned nothing "
                  "unless a tool actually ran and returned empty.")
    if extra_system:
        sys_prompt += "\n\n" + extra_system
    indent = "  " * depth
    log_console("ENGINE", f"{indent}Streaming via [{provider}] model={model} as [{agent['name']}]")

    full_reply = ""
    staged = []
    hit_limit = True
    fail_counts = {}

    def run_one(fn, args):
        """Run a tool; return (result, short status suffix shown in the stream)."""
        before_images = image_snapshot() if depth == 0 else None
        before_videos = video_snapshot() if depth == 0 else None
        res, aps = run_tool_dispatch(fn, args, require_write_approval, depth)
        staged.extend(aps)
        if before_images is not None:
            media = image_markers(before_images, image_snapshot())
            media += video_markers(before_videos, video_snapshot())
        else:
            media = ""
        head = res[:80]
        bad = res.startswith(("Error", "Tool error")) or "timed out" in head or "failed (exit" in head
        if bad:
            log_console("ERROR", _redact_secrets(
                f"Tool {fn} failed: {res[:500]}"))
            key = fn + json.dumps(args, sort_keys=True, default=str)
            fail_counts[key] = fail_counts.get(key, 0) + 1
            if fail_counts[key] >= 3:
                res += ("\n[System note: this exact call has now failed 3 times. Do not retry it. "
                        "Change your approach or report the problem to the user.]")
            return res, " ✗ " + res[:160].replace("\n", " ") + media
        return res, " ✓" + media

    def attempt(provider, model, base_url, api_key, attempt_temp,
                has_failover_alternative=False):
        nonlocal full_reply, hit_limit
        # 1. GOOGLE GENAI SDK
        if provider == "genai":
            client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta", "timeout": MODEL_TIMEOUT * 1000})
            contents = []
            for i, m in enumerate(history):
                role = "user" if m["role"] == "user" else "model"
                parts = [types.Part.from_text(text=m["content"])]
                # Attached images go with the latest user message (vision).
                if role == "user" and i == len(history) - 1 and media_attachments:
                    for att in media_attachments:
                        try:
                            parts.append(types.Part.from_bytes(
                                data=base64.b64decode(att["data_b64"]), mime_type=att["mime_type"]))
                        except Exception:
                            pass
                contents.append(types.Content(role=role, parts=parts))

            genai_tools = [
                types.Tool(function_declarations=[
                    types.FunctionDeclaration(
                        name=t["function"]["name"],
                        description=t["function"]["description"],
                        parameters=t["function"]["parameters"] if t["function"]["parameters"].get("properties") else None
                    ) for t in openai_tools
                ])
            ]
            config_kwargs = {"system_instruction": sys_prompt}
            if genai_tools and genai_tools[0].function_declarations:
                config_kwargs["tools"] = genai_tools
            if attempt_temp is not None and "3.8" not in model:
                config_kwargs["temperature"] = attempt_temp

            for _round in range(MAX_TOOL_ROUNDS):
                for attempt in range(3):
                    try:
                        stream = client.models.generate_content_stream(
                            model=model,
                            contents=contents,
                            config=types.GenerateContentConfig(**config_kwargs)
                        )
                        break
                    except Exception as e:
                        # Retry only a transient rate limit; quota/context
                        # errors will fail identically, so record them in
                        # Console instead of retrying pointlessly. Retry
                        # notices go to Console only, never chat/avatar.
                        if classify_provider_error(e) == "rate_limit" and attempt < 2 \
                                and not has_failover_alternative:
                            wait_s = 5 * (attempt + 1)
                            log_console("ENGINE", _redact_secrets(
                                f"Rate limited on {provider} ({model}): {e} "
                                f"Retrying in {wait_s}s."))
                            time.sleep(wait_s)
                        else:
                            raise

                fn_calls = []
                model_parts = []
                for chunk in stream:
                    if not chunk.candidates:
                        continue
                    cand = chunk.candidates[0]
                    if cand.content and cand.content.parts:
                        for part in cand.content.parts:
                            model_parts.append(part)
                            if part.text:
                                full_reply += part.text
                                yield part.text
                            if part.function_call:
                                fn_calls.append(part.function_call)

                if not fn_calls:
                    hit_limit = False
                    break
                contents.append(types.Content(role="model", parts=model_parts))
                resp_parts = []
                for fc in fn_calls:
                    fn = fc.name
                    args = dict(fc.args) if fc.args else {}
                    log_console("AGENT", f"{indent}Tool call -> {fn}({str(args)[:300]})")
                    yield f"\n*[Running {fn}...]*"
                    res, suffix = run_one(fn, args)
                    yield suffix
                    resp_parts.append(types.Part.from_function_response(name=fn, response={"result": res}))
                yield "\n\n"
                contents.append(types.Content(role="user", parts=resp_parts))

        # 2. OPENROUTER / CUSTOM / OLLAMA (OpenAI-compatible)
        elif provider in OPENAI_COMPAT_PROVIDERS:
            client = _openai_compat_client(provider, api_key, base_url)
            msgs = [{"role": "system", "content": sys_prompt}] + [{"role": m["role"], "content": m["content"]} for m in history]
            if media_attachments and msgs:
                last = msgs[-1]
                if last["role"] == "user":
                    content = [{"type": "text", "text": last["content"]}]
                    for att in media_attachments:
                        content.append({"type": "image_url", "image_url": {
                            "url": f"data:{att['mime_type']};base64,{att['data_b64']}"}})
                    last["content"] = content

            for _round in range(MAX_TOOL_ROUNDS):
                kwargs = {"model": model, "messages": msgs, "stream": True}
                if openai_tools:
                    kwargs["tools"] = openai_tools
                if attempt_temp is not None and not model.startswith(("o1", "o3", "gpt-5")):
                    kwargs["temperature"] = attempt_temp

                stream = client.chat.completions.create(**kwargs)
                tool_chunks = {}
                turn_text = ""

                for chunk in stream:
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta
                    if delta.content:
                        turn_text += delta.content
                        full_reply += delta.content
                        yield delta.content
                    if delta.tool_calls:
                        for tc in delta.tool_calls:
                            idx = tc.index
                            if idx not in tool_chunks:
                                tool_chunks[idx] = {"id": tc.id or f"call_{idx}", "name": "", "arguments": ""}
                            if tc.id:
                                tool_chunks[idx]["id"] = tc.id
                            if tc.function:
                                if tc.function.name:
                                    tool_chunks[idx]["name"] += tc.function.name
                                if tc.function.arguments:
                                    tool_chunks[idx]["arguments"] += tc.function.arguments

                if not tool_chunks:
                    hit_limit = False
                    break
                ordered = [tool_chunks[k] for k in sorted(tool_chunks.keys())]
                msgs.append({
                    "role": "assistant",
                    "content": turn_text or None,
                    "tool_calls": [
                        {"id": t["id"], "type": "function", "function": {"name": t["name"], "arguments": t["arguments"] or "{}"}}
                        for t in ordered
                    ]
                })
                for t in ordered:
                    fn = t["name"]
                    try:
                        args = json.loads(t["arguments"] or "{}")
                    except Exception:
                        args = {}
                    log_console("AGENT", f"{indent}Tool call -> {fn}({str(args)[:300]})")
                    yield f"\n*[Running {fn}...]*"
                    res, suffix = run_one(fn, args)
                    yield suffix
                    msgs.append({"role": "tool", "tool_call_id": t["id"], "content": res})
                yield "\n\n"

        # 3. ANTHROPIC CLAUDE (native SDK, streaming + tool use + vision)
        elif provider == "claude":
            client = anthropic.Anthropic(api_key=api_key, base_url=base_url, timeout=MODEL_TIMEOUT)
            msgs = [{"role": m["role"], "content": m["content"]} for m in history]
            if media_attachments and msgs:
                last = msgs[-1]
                if last["role"] == "user":
                    content = [{"type": "text", "text": last["content"]}]
                    for att in media_attachments:
                        content.append({"type": "image", "source": {
                            "type": "base64", "media_type": att["mime_type"], "data": att["data_b64"]}})
                    last["content"] = content
            for _round in range(MAX_TOOL_ROUNDS):
                # No temperature: anthropic SDK 2.x removed the
                # parameter from Messages.stream() — passing it raises
                # "unexpected keyword argument 'temperature'".
                with client.messages.stream(
                    model=model, max_tokens=8192, system=sys_prompt,
                    messages=msgs, tools=claude_tools or None,
                ) as stream:
                    for text in stream.text_stream:
                        full_reply += text
                        yield text
                    final_msg = stream.get_final_message()
                tool_uses = [b for b in final_msg.content if b.type == "tool_use"]
                if not tool_uses:
                    hit_limit = False
                    break
                msgs.append({"role": "assistant", "content": final_msg.content})
                tool_results = []
                for tu in tool_uses:
                    fn = tu.name
                    args = tu.input or {}
                    log_console("AGENT", f"{indent}Tool call -> {fn}({str(args)[:300]})")
                    yield f"\n*[Running {fn}...]*"
                    res, suffix = run_one(fn, args)
                    yield suffix
                    tool_results.append({"type": "tool_result", "tool_use_id": tu.id, "content": res})
                yield "\n\n"
                msgs.append({"role": "user", "content": tool_results})

    candidates = _failover_candidates(provider, model, temp, base_url, api_key)
    tried = []
    last_error = None
    # True only when the LAST candidate also failed with a quota/
    # rate-limit/temporary-unavailable error before any real answer or
    # staged approval — i.e. the whole chain was tried (every earlier
    # failure that switched was the same class) and none succeeded.
    # A partial answer stays as the answer; an auth/invalid/context
    # failure anywhere stops the chain and never sets this.
    providers_exhausted = False
    for idx, cand in enumerate(candidates):
        c_provider, c_model = cand["provider"], cand["model"]
        if idx == 0 and c_provider != provider:
            # Active provider is cooling down after its usage limit:
            # start on the next available provider. The switch is
            # recorded in Console only — never posted in chat, so the
            # avatar reads only the final answer.
            _record_provider_switch(provider, model, c_provider, c_model, "cooldown")
        elif idx > 0:
            log_console("ENGINE", f"{indent}Retrying via [{c_provider}] model={c_model} as [{agent['name']}]")
        tried.append(f"{PROVIDER_LABELS.get(c_provider, c_provider)} ({c_model})")
        try:
            yield from attempt(c_provider, c_model, cand["base_url"], cand["api_key"],
                               cand["temperature"],
                               has_failover_alternative=idx < len(candidates) - 1)
            if idx > 0 or c_provider != provider:
                _keep_switched_provider_active(c_provider, c_model)
            provider, model = c_provider, c_model
            last_error = None
            break
        except Exception as e:
            last_error = e
            provider, model = c_provider, c_model
            kind = classify_provider_error(e)
            # Auto-switch only on usage/quota/rate limit, only when the
            # next provider exists, and only before any reply/tool side
            # effect — retrying after partial output would duplicate it.
            _real_output = full_reply.strip()
            if kind in FAILOVER_KINDS and idx < len(candidates) - 1 \
                    and not _real_output and not staged:
                _mark_provider_cooldown(c_provider, kind)
                nxt = candidates[idx + 1]
                # Console only; chat keeps only the final answer.
                _record_provider_switch(c_provider, c_model,
                                        nxt["provider"], nxt["model"], kind)
                continue
            providers_exhausted = (
                kind in FAILOVER_KINDS
                and idx == len(candidates) - 1
                and not _real_output and not staged)
            if providers_exhausted:
                _mark_provider_cooldown(c_provider, kind)
            break

    if last_error is not None:
        # Provider error detail (quota/token/rate-limit/unavailable/
        # auth/…, providers tried, switch notices) is recorded in the
        # Console log section only — never posted in chat and never
        # read aloud by the avatar. Chat carries only the final answer:
        # any partial answer already streamed stays; on a Chat surface
        # whose whole chain limited out / was temporarily unavailable
        # the exact default response below is that final answer;
        # otherwise (auth/invalid/context/…) the turn ends with no
        # chat post and Console shows why. Key never echoed.
        _kind, _msg = format_provider_error(last_error, provider, model)
        if len(tried) > 1 and _kind in FAILOVER_KINDS:
            _msg += (" Auto-switch tried, in order: " + " → ".join(tried) +
                     ". All configured providers are at their limit or unavailable; "
                     "wait for a quota reset or add another provider in Engine.")
        log_console("ERROR", _redact_secrets(_msg))
        if chat_default_on_exhaustion and providers_exhausted:
            # The default IS the assistant reply: yielded once (the
            # empty thinking bubble is replaced by it) and assigned to
            # full_reply so save_to_chat / the caller's session persist
            # exactly this text — no duplicate, nothing else appended.
            full_reply = CHAT_ALL_PROVIDERS_UNAVAILABLE_RESPONSE
            yield full_reply
    elif hit_limit:
        log_console("ENGINE",
                    f"Stopped after {MAX_TOOL_ROUNDS} tool rounds.")

    if save_to_chat and full_reply.strip():
        CHAT_HISTORY.append({"role": "assistant", "content": full_reply})
    if approvals_out is not None:
        approvals_out.extend(staged)
    else:
        for ap in staged:
            yield approval_marker(ap)


# ---------------------------------------------------------------------------
# REQUEST SCHEMAS
# ---------------------------------------------------------------------------
class ChatAttachment(BaseModel):
    # One file previously uploaded with POST /api/chat/attachments.
    path: str  # workspace-relative path, e.g. data/uploads/note.txt
    name: str = ""
    size: int = 0
    content_type: str = ""


def _clean_youtube_draft(raw) -> dict:
    """Whitelisted, length-capped YouTube draft metadata."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, cap in (("title", 200), ("description", 5000),
                     ("keyword", 80), ("hook", 300),
                     ("topic", 500), ("source", 200),
                     ("script", 2000)):
        val = str(raw.get(key) or "").strip()[:cap]
        if val:
            out[key] = val
    return out


class ChatReq(BaseModel):
    agent_id: str
    message: str = ""
    attachments: list[ChatAttachment] = []
    media_mode: str = "auto"  # auto | image | video | audio
    video_length: str = "short"
    video_quality: str = "standard"
    video_view: str = "landscape"
    video_camera_angle: str = "auto"
    video_camera_view: str = "auto"
    video_camera_range: str = "auto"
    video_camera_zoom: str = "none"
    video_camera_zoom_framing: float = 1
    image_camera_angle: str = "auto"
    image_camera_view: str = "auto"
    image_camera_range: str = "auto"
    image_camera_zoom: str = "1"
    session_id: str | None = ""  # null/empty = fresh: auto-assign a new session
    fresh_session: bool = False  # first submitted prompt of a fresh chat: create its session now
    folder_id: str = ""  # folder chosen via New chat, applied when that first prompt creates the session
    profile_sheet: bool = False
    profile_audio_profile_id: str = ""  # sheet voice mapping; "" = None
    profile_attrs: dict = {}  # outer_wrap, tattoos, scars, other
    # Thirteenth batch: Video Image Profiles / Character Sheets (up to 6).
    # Each sheet's mapped voice profile is auto-included and wins
    # server-side; no Character voice selection when a sheet voice exists.
    video_profile_sheet_ids: list = []
    video_profile_sheet_id: str = ""  # singular legacy alias
    character_voice: str = ""
    # Country language / associated voice profile for Video dialogue
    # (Audio uses Speak with): profile id or server country voice.
    video_voice_id: str = ""
    lip_sync: bool = True  # Better lip sync, word-timed to cloned voice
    director_target: str = "workspace"  # Director turn in the combined chat
    director_auto_approve: bool = False
    # General-chat language translation: reply in the selected
    # country's primary language (option below the chat input).
    translate_enabled: bool = False
    translate_country: str = ""       # ISO region, e.g. "VN"
    translate_country_name: str = ""  # display name from the client
    translate_language_name: str = "" # display name from the client
    # Per-headline YouTube prompt popup submit: a script-generation
    # turn that must bypass Director/headlines/live-search routing.
    # The structured reply format is supplied internally below (the
    # form/assembled prompt no longer carries a reply-format line);
    # the client parses it and starts the draft video.
    youtube_script: bool = False
    # Internal title for a fresh session created by this send
    # (YouTube draft: headline titles the Video session without
    # being reposted at the top of the draft post).
    session_title: str = ""
    # YouTube Shorts draft metadata (title/description/keyword/
    # hook/topic/source) carried with the Video-chat draft post
    # so the generated clip can prefill the upload form.
    youtube_draft: dict = {}


class MediaRenameReq(BaseModel):
    path: str
    new_name: str


class MediaDeleteReq(BaseModel):
    path: str


class SessionRenameReq(BaseModel):
    title: str


class RefineReq(BaseModel):
    draft: str
    style: str
    mode: str = ""  # current composer; style must belong to its category


class VideoActualReq(BaseModel):
    preview_path: str
    prompt: str = ""
    video_voice_id: str = ""
    length: str = "short"
    quality: str = "standard"
    view: str = "landscape"
    camera_angle: str = "auto"
    camera_view: str = "auto"
    camera_range: str = "auto"
    camera_zoom: str = "none"
    camera_zoom_framing: float = 1
    # Stored-clip fidelity: the clip's own sheets/dialogue/voice travel
    # with View actual / Retry / Regenerate; empty = resolve the stored
    # record server-side from the preview path.
    video_profile_sheet_ids: list = []
    dialogue: list = []
    voice_profile_id: str = ""
    session_id: str = ""
    regenerate: bool = False
    lip_sync: bool = True

class FolderReq(BaseModel):
    path: str


class RenameReq(BaseModel):
    old_path: str
    new_path: str


class MoveReq(BaseModel):
    source_path: str
    target_folder: str = "data"


class DeleteReq(BaseModel):
    path: str
    recursive: bool = False


class SaveFileReq(BaseModel):
    path: str
    content: str = ""


class GitLabRelayReq(BaseModel):
    """One GitLab API call to relay (mirrors the preview's gitlabApi action)."""
    instance: str
    token: str
    method: str = "GET"
    path: str
    body: str | None = None
    response_kind: str = "json"


GITLAB_RELAY_MAX_RESPONSE_BYTES = 16 * 1024 * 1024


def _gitlab_host_is_private(host: str) -> bool:
    """True when a GitLab instance host is a private/local address (SSRF guard).

    Mirrors the preview's isPrivateHost exactly: literal localhost/.local/::1
    and the private IPv4 ranges. It deliberately does NOT resolve hostnames:
    in proxied/sandboxed runtimes a public hostname can resolve to a
    private egress address, which would wrongly refuse gitlab.com itself.
    """
    import ipaddress
    h = (host or "").strip().lower().rstrip(".")
    if h in ("localhost",) or h.endswith(".local") or h in ("::1",):
        return True
    try:
        ip = ipaddress.ip_address(h)
        return bool(ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_reserved or ip.is_multicast or ip.is_unspecified)
    except ValueError:
        return False


class SpeechReq(BaseModel):
    text: str
    profile_id: str = ""
    voice_id: str = "default"
    # Avatar country/language selection. accent_locale is the explicit
    # name; locale is accepted for other callers. Empty = voice/profile
    # intrinsic locale (Aria en-US, Helio en-GB, profile language).
    locale: str = ""
    accent_locale: str = ""
    # Explicit real server voice: "edge:vi-VN-HoaiMyNeural" /
    # "azure:..." (validated against the voice catalog). Also
    # accepted inside voice_id as server:voice:<name> /
    # server:nearest:<locale>:<provider>:<name> /
    # server:locale:<loc>[:female|male] (language-only option).
    server_voice: str = ""
    # Requested gender for locale/persona picks: "female" | "male".
    # Every country offers both; an explicit catalog voice's own
    # gender always wins over this field.
    gender: str = ""
    maya_description: str = ""
    emotion_tags: list = []
    session_id: str = ""   # Audio session this creation persists into
    folder_id: str = ""    # pending folder on first submit
    fresh_session: bool = False


class CloneVoiceReq(BaseModel):
    source_id: str
    name: str
    voice_id: str = ""  # optional override; otherwise inherits the source's voice


class DirectorReq(BaseModel):
    goal: str
    auto_approve: bool = False
    mode: str = "build"  # build | research | troubleshoot | fix
    target: str = "workspace"  # workspace | repo
    verify_command: str = ""
    max_iterations: int = 3

class DirectorChatReq(BaseModel):
    message: str
    session_id: str | None = ""  # null/empty + fresh_session = create on submit
    fresh_session: bool = False
    auto_approve: bool = False
    target: str = "workspace"  # workspace | repo
    verify_command: str = ""


class AgentReq(BaseModel):
    id: str
    name: str
    role: str
    tools: list[str] = []
    model_profile: str = ""
    avatar_icon: str = ""
    avatar_color: str = ""


class AgentAvatarReq(BaseModel):
    avatar_icon: str = ""
    avatar_color: str = ""
    avatar_character: str = ""
    avatar_color_name: str = ""
    avatar_accessory: str = ""
    reset_avatar: bool = False

class EngineReq(BaseModel):
    provider: str
    base_url: str = ""
    model: str = ""
    # Explicit null = unset (provider default, not sent); omitted =
    # leave the current setting unchanged (see model_fields_set).
    temperature: float | None = None
    api_key: str = ""
    clear_key: bool = False
    failover_enabled: bool | None = None
    failover_order: str | None = None  # comma-separated provider ids
    local_fallback_enabled: bool | None = None

class EngineFailoverReq(BaseModel):
    failover_enabled: bool | None = None
    failover_order: str | None = None
    # Per-engine priority assignment {provider: 1..N}; 1 = tried first
    # after the active provider fails. Takes precedence over
    # failover_order when both are sent.
    failover_priorities: dict | None = None
    local_fallback_enabled: bool | None = None

class ModelsReq(BaseModel):
    provider: str
    base_url: str = ""
    api_key: str = ""


DIRECTOR_GUIDE = """You are the Director. You BUILD and ORCHESTRATE: sub agents, model profiles, tools and applications.

Workspace categories (always use the dedicated builder so files land in the right place):
- create_agent  -> agents/<id>.json
- create_model  -> models/<name>.json
- create_tool   -> tools/<name>.py + tools/<name>.json (run(**kwargs) -> str; agents can call it immediately)
- create_app    -> apps/<name>/... (main.py reads PORT and serves HTTP, or index.html for a static page)
- write_file/edit_file with category 'data' for notes, reports and datasets; project files under apps/<project>/.

Method: 1) short plan, 2) build the pieces, 3) give each sub agent the tools it needs, 4) use delegate_task so a sub agent uses/tests what you built, 5) if something fails, read the error, fix with edit_file, and retest, 6) launch apps with manage_app and report the URL.
Existing sub agents:
{agents}
"""


_load_chat_sessions()
_load_chat_folders()
_load_media_folders()
_load_movies()

# ---------------------------------------------------------------------------
# ROUTES
# ---------------------------------------------------------------------------
@app.get("/.well-known/appspecific/com.chrome.devtools.json")
def chrome_devtools_workspace():
    # Chrome DevTools workspace discovery probes this on every origin
    # (localhost Agent Bench and proxied app dashboards alike). It is
    # harmless noise, not an app error: answer 200 {} instead of a
    # 404 in the log beside a blank Mark preview.
    return JSONResponse({})


@app.get("/")
def index(code: str = "", state: str = "", error: str = ""):
    # Desktop-app OAuth clients accept any loopback port, so Google
    # returns sign-in to this origin's root. A code+state here is
    # that redirect (state minted by the owner-gated auth start);
    # hand it to the same finish path as the callback endpoint.
    if code and state:
        from fastapi.responses import HTMLResponse as _HTMLResponse
        result = _youtube_oauth_finish(code, state)
        return _HTMLResponse(_youtube_oauth_callback_page(result),
                             headers={"Cache-Control": "no-store"})
    if error and state:
        from fastapi.responses import HTMLResponse as _HTMLResponse
        result = {"ok": False, "state": "needs_signin",
                  "message": f"Google sign-in was not completed "
                             f"({error}). Press 🔐 Sign in with "
                             "Google in the upload form again."}
        return _HTMLResponse(_youtube_oauth_callback_page(result),
                             headers={"Cache-Control": "no-store"})
    # Never let the browser heuristically cache the single-page UI:
    # after a rebuild the same URL must serve the new sections (Apps
    # split/Import/Web IDE, Engine slots), not a stale cached page.
    return FileResponse(os.path.join(BASE_DIR, "index.html"), headers={
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache", "Expires": "0",
        # Mic is captured by the browser on the Windows host, never
        # inside Docker. Allow it for this origin explicitly; a
        # parent frame still controls embedded use.
        "Permissions-Policy": "microphone=(self), autoplay=(self)"})


YOUTUBE_SCRIPT_SYSTEM = (
    "YouTube draft script turn: reply with ONLY this JSON "
    "object — no prose before or after, no Markdown fences, "
    "no headlines list: {\"keyword\": \"...\", \"hook\": "
    "\"first spoken line\", \"scene_prompt\": \"semi-realistic "
    "background summarizing the debate prompt\", \"turns\": "
    "[{\"speaker\": \"A\", \"text\": \"...\"}, {\"speaker\": "
    "\"B\", \"text\": \"...\"}], \"script\": \"full "
    "narration\", \"title\": \"viral debate question under 75 "
    "characters ending with ? (curiosity gap, no clickbait "
    "fluff)\", \"description\": \"1 to 2 sentences that "
    "plainly say what the video is about, ending with "
    "proper hashtags related to the video\"}. Do not use "
    "tools, live search, or the Director for this turn; "
    "use only the headline/topic given.")


def _usable_youtube_script(text: str) -> bool:
    """True when a script reply parses to scene + dialogue, the
    same bar the client applies. A plain-text/prose reply (the
    preview failure mode: raw-JSON ask through plain inference
    failing every time) is caught here so it can auto-retry once
    instead of leaving the Video-chat status hung."""
    raw = (text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return False
    try:
        draft = json.loads(raw[start:end + 1])
    except Exception:
        return False
    if not isinstance(draft, dict):
        return False
    scene = str(draft.get("scene_prompt") or draft.get("scene")
                or draft.get("visual_summary") or "").strip()
    if not scene:
        return False
    turns = draft.get("turns")
    has_turns = isinstance(turns, list) and any(
        str(t.get("text") if isinstance(t, dict) else t or "").strip()
        for t in turns)
    return bool(has_turns or str(draft.get("script") or "").strip())


def _youtube_script_response(message: str, translate_target):
    """Ephemeral YouTube draft script turn with hard bounds.

    One non-streaming Engine call with failover: each provider gets
    YT_SCRIPT_PROVIDER_TIMEOUT and the whole turn (translation
    included) YT_SCRIPT_OVERALL_TIMEOUT, then a plain error the
    Video chat shows with a Retry button -- never an infinite
    status. Nothing is persisted in any chat session; per-attempt
    detail goes to Console. The client parses the JSON and posts
    the draft in the Video chat, creating that session itself.
    """
    started = time.monotonic()
    deadline = started + YT_SCRIPT_OVERALL_TIMEOUT
    log_console("YOUTUBE", "Draft script turn (ephemeral; nothing "
                           "posted in main Chat, draft posts in "
                           "the Video chat and creates its session); "
                           f"budget {YT_SCRIPT_PROVIDER_TIMEOUT:.0f}s/"
                           f"provider, {YT_SCRIPT_OVERALL_TIMEOUT:.0f}s "
                           "overall.")
    text, err = _engine_text_once(
        YOUTUBE_SCRIPT_SYSTEM, message, agent_id="default",
        max_tokens=2048, call_timeout=YT_SCRIPT_PROVIDER_TIMEOUT,
        deadline=deadline, label="YouTube draft script")
    if err or not (text or "").strip():
        elapsed = time.monotonic() - started
        if err == "no_key":
            plain = ("No Engine provider is configured to write the "
                     "draft script — add a provider key in Engine, "
                     "then press Retry.")
            status = 502
        elif err == "timeout":
            plain = (f"Writing the draft script timed out after "
                     f"{elapsed:.0f}s (budget "
                     f"{YT_SCRIPT_OVERALL_TIMEOUT:.0f}s; providers "
                     "tried are in the Console log). Press Retry, "
                     "or check Engine provider/model/key.")
            status = 504
        else:
            plain = ("The Engine provider could not write the draft "
                     f"script ({err or 'empty reply'}; detail in the "
                     "Console log). Press Retry, or check Engine "
                     "provider/model/key.")
            status = 502
        log_console("YOUTUBE", f"Draft script failed after "
                               f"{elapsed:.1f}s: {err or 'empty'}")
        return JSONResponse({"error": plain, "kind": err or "empty"},
                            status_code=status)
    if not _usable_youtube_script(text):
        # One auto-retry with a lean repair instruction inside the
        # same deadline: a prose/non-JSON reply must not hang or
        # dead-end the draft (preview root cause, Dec 31).
        log_console("YOUTUBE", "Draft script reply was not usable "
                               "JSON (scene_prompt + turns); one "
                               "auto-retry with a lean repair prompt.")
        if deadline - time.monotonic() > min(
                2.0, YT_SCRIPT_OVERALL_TIMEOUT * 0.05):
            retry_text, retry_err = _engine_text_once(
                YOUTUBE_SCRIPT_SYSTEM + " Your previous reply was "
                "not usable JSON. Reply with ONLY the JSON object "
                "now — first character { and last character }.",
                message, agent_id="default", max_tokens=2048,
                call_timeout=YT_SCRIPT_PROVIDER_TIMEOUT,
                deadline=deadline,
                label="YouTube draft script retry")
            if not retry_err and _usable_youtube_script(retry_text):
                text = retry_text
            else:
                log_console("YOUTUBE", "Draft script auto-retry "
                                       f"also unusable ({retry_err or 'bad JSON'}).")
                return JSONResponse(
                    {"error": "The Engine reply was not a usable "
                              "draft script (scene_prompt + turns) "
                              "even after one auto-retry. Press "
                              "Retry, or check Engine provider/model.",
                     "kind": "bad_json"}, status_code=502)
        else:
            return JSONResponse(
                {"error": "The Engine reply was not a usable draft "
                          "script (scene_prompt + turns) and no time "
                          "was left to auto-retry. Press Retry.",
                 "kind": "bad_json"}, status_code=502)
    if translate_target:
        # Bounded by the same overall deadline; on timeout/failure
        # the original JSON is kept (values untranslated) so the
        # draft still generates instead of hanging.
        text, _translated, _note = translate_reply_text(
            text, translate_target, agent_id="default",
            call_timeout=min(20.0, YT_SCRIPT_PROVIDER_TIMEOUT),
            deadline=deadline)
    log_console("YOUTUBE", f"Draft script written in "
                           f"{time.monotonic() - started:.1f}s.")
    return StreamingResponse(
        iter([text]), media_type="text/event-stream",
        headers={"X-Routed-Agent": "default",
                 "X-Routed-Agent-Name": get_agent("default")["name"],
                 "X-Route-Reason": "YouTube draft script turn.",
                 "X-Chat-Session": ""})


@app.post("/api/chat")
def api_chat(req: ChatReq, request: _Request):
    # Attachments travel with the message: text files are inlined for the
    # agent, images are passed to the model as vision input (see
    # stream_agent_turn), and a files-only message (empty text) is allowed.
    # (Validated and read below, after the session is resolved, so a
    # failed reference set refuses the whole send — see ref_images.)
    media_attachments = []
    attachment_context = []
    if req.attachments and len(req.attachments) > MAX_CHAT_ATTACHMENTS:
        return JSONResponse({"error": f"At most {MAX_CHAT_ATTACHMENTS} files per message."}, status_code=400)
    message = (req.message or "").strip()
    if not message and not req.attachments:
        return JSONResponse({"error": "Message or attachment required."}, status_code=400)
    image_opts, image_err = validate_image_options({
        "camera_angle": req.image_camera_angle, "camera_view": req.image_camera_view,
        "camera_range": req.image_camera_range, "camera_zoom": req.image_camera_zoom})
    if req.media_mode == "image" and image_err:
        return JSONResponse({"error": image_err}, status_code=400)
    # Per-mode sessions (fifth batch): the send is resolved server-side to a
    # session of the message's own mode; a session_id from another mode is
    # never written into. Auto-detect is the general mode.
    mode = _mode_for_media_mode(req.media_mode)
    # A fresh chat's first message gets its own new session (reusing an
    # empty one), never appended to the most recent old session.
    if req.youtube_script:
        # Ephemeral YouTube draft script turn: it must NOT post in
        # the main General chat (Hoang, Dec 31) -- no session is
        # resolved or created for it and nothing below persists
        # the prompt or the script reply in any chat session.
        # The draft post in the Video chat creates that Video
        # session itself. Detail goes to Console only.
        sess = {"id": "", "mode": "video", "messages": []}
    else:
        try:
            sess = (create_chat_session(mode, getattr(req, "folder_id", "") or None)
                    if getattr(req, "fresh_session", False) and not req.session_id
                    else resolve_chat_session(mode, req.session_id))
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
    session_id = sess["id"]
    if (getattr(req, "fresh_session", False) and not req.session_id
            and (getattr(req, "session_title", "") or "").strip()):
        _set_internal_session_title(session_id, req.session_title)
    # Thirteenth batch: character sheets (up to 6), sheet voice wins.
    from thirteenth_video import (load_character_sheets,
                                  validate_sheet_selection,
                                  extract_dialogue_lines, sheet_direction,
                                  is_refinement_prompt)
    _sheet_ids = list(req.video_profile_sheet_ids or [])
    if req.video_profile_sheet_id:
        _sheet_ids.append(req.video_profile_sheet_id)
    _sheets, _sheet_err = validate_sheet_selection(
        _sheet_ids, profile_folder_character_sheets(), req.media_mode)
    if _sheet_err:
        return JSONResponse({"error": _sheet_err}, status_code=400)
    _sheet_dialogue = extract_dialogue_lines(message, _sheets) if _sheets else []
    _video_voice, _video_voice_err = (resolve_media_voice(
        req.video_voice_id or req.character_voice)
        if req.media_mode == "video" else (None, None))
    if _video_voice_err:
        return JSONResponse({"error": _video_voice_err}, status_code=400)
    if req.media_mode == "video" and _video_voice and not _sheet_dialogue:
        _sheet_dialogue = extract_dialogue_lines(message, [])
    # Follow-up carry: sheets / voice / dialogue from the previous clip
    # in this session travel into a refinement when the composer picks
    # none (picked sheets/voice and new dialogue in the message win).
    _prev_video_msg = None
    if req.media_mode == "video":
        for _m in reversed(sess.get("messages", [])):
            if (_m.get("role") == "assistant" and _m.get("media_path")
                    and not _m.get("media_deleted")
                    and _m["media_path"].lower().endswith(
                        (".png", ".jpg", ".jpeg", ".gif", ".webp"))
                    and (_m.get("media_mode") == "video"
                         or _m.get("video_options")
                         or "videos/previews/" in _m["media_path"])):
                _prev_video_msg = _m
                break
    if _prev_video_msg is not None:
        if not _sheets and _prev_video_msg.get("character_sheets"):
            _sheets = _refresh_sheet_mappings(
                _prev_video_msg["character_sheets"])
            _sheet_ids = list(_prev_video_msg.get(
                "video_profile_sheet_ids") or
                [sh.get("id") for sh in _sheets if sh.get("id")])
            if message and not _sheet_dialogue:
                _sheet_dialogue = extract_dialogue_lines(message, _sheets)
        if _video_voice is None and _prev_video_msg.get("video_voice"):
            _video_voice = _prev_video_msg["video_voice"]
        if not _sheet_dialogue and \
                _prev_video_msg.get("dialogue_attribution"):
            _sheet_dialogue = list(
                _prev_video_msg["dialogue_attribution"])
    # Multiple reference images (tenth batch): a creation stores ALL
    # attached reference images in attach order (ref_images), and the
    # generator is passed every one of them with its file name + the
    # description. Fail closed on a partial set: if any attached image
    # cannot be read, the whole send is refused instead of generating
    # from only some of the references.
    # "regenerate using all my reference images" restores references that
    # detection left out of the previous creation in this session.
    if not req.attachments and req.media_mode in ("image", "video") and \
            re.search(r"regenerate[^.]*\ball\b[^.]*reference", message, re.I):
        for _m in reversed(sess.get("messages", [])):
            _det = _m.get("ref_detection") or {}
            if _det.get("skipped"):
                restored = (_det.get("used") or []) + (_det.get("skipped") or [])
                req.attachments = [ChatAttachment(path=r["path"], name=r.get("name") or r["path"])
                                   for r in restored if r.get("path")]
                break
    ref_images = [{"path": a.path, "name": a.name or a.path}
                  for a in (req.attachments or [])]
    ref_detection = None
    _img_refs = [r for r in ref_images if r["path"].lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp"))]
    if req.media_mode in ("image", "video") and len(_img_refs) > 1:
        _used, ref_detection = detect_reference_images_vision(message, _img_refs)
        if ref_detection:
            _used_paths = {r["path"] for r in _used}
            ref_images = [r for r in ref_images if r["path"] in _used_paths or r not in _img_refs]
            req.attachments = [a for a in req.attachments if a.path in _used_paths or a.path not in {r["path"] for r in _img_refs}]
    for att in req.attachments or []:
        full = resolve_existing(att.path)
        if not full or not os.path.isfile(full):
            return JSONResponse({"error": f"Attachment not found: {att.path}"}, status_code=400)
        ext = os.path.splitext(full)[1].lower()
        if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
            try:
                with open(full, "rb") as f:
                    data = f.read(MAX_ATTACHMENT_BYTES)
                mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                        ".gif": "image/gif", ".webp": "image/webp"}[ext]
                media_attachments.append({
                    "path": att.path, "name": att.name or att.path,
                    "mime_type": mime,
                    "data_b64": base64.b64encode(data).decode("ascii")})
                attachment_context.append(f"- {att.name or att.path} (image, {os.path.getsize(full)} bytes, attached for vision)")
            except Exception as e:
                return JSONResponse(
                    {"error": f"Could not read reference image '{att.name or att.path}' ({e}) — the creation was not started, so it is not generated from a partial set of references."},
                    status_code=400)
        elif ext in TEXT_ATTACHMENT_EXTS:
            try:
                with open(full, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read(12000)
                attachment_context.append(
                    f"- {att.name or att.path} (text file):\n```\n{text}\n```")
            except Exception as e:
                attachment_context.append(f"- {att.name or att.path} (text file, could not be read: {e})")
        else:
            attachment_context.append(
                f"- {att.name or att.path} ({os.path.getsize(full)} bytes, stored in the workspace)")
    # Live news (fifth batch): headline requests are answered from live RSS
    # feeds at send time. With no engine key configured the answer is the
    # fetched headlines themselves, bulletized with linked source names
    # (full URLs never printed) -- never invented.
    live_news_text = ""
    # Chat Auto-detect / General only: media modes (image/video/audio/
    # story) and director turns never trigger an RSS headline fetch.
    _route_agent = route_message(message, bool(req.attachments),
                                 req.media_mode)[0]
    _news_topic = (None if req.youtube_script or _route_agent == "director"
                   else live_news_request(req.media_mode, message,
                                          sess.get("messages")))
    if _news_topic is None and not req.youtube_script \
            and _route_agent == "reporter" \
            and not _NEWS_DEFINITION_RE.match(message or ""):
        # Every News Reporter-routed ask fetches live results first;
        # it must never reach the model unfetched (the canned
        # "live web fetch didn't return results" reply).
        _news_topic = _news_topic_from_message(message)
    if _news_topic is not None:
        news = fetch_live_news(topic=_news_topic, limit=10)
        _news_agent = ("default" if (req.media_mode or "").strip().lower() == "general"
                       else "reporter")
        if news["items"]:
            # Deterministic professional bullet render for EVERY news
            # ask (not only "breaking news", and not only when no
            # Engine key is configured): bold headline + short linked
            # source name, Published/Summary when the feed carries
            # them. The full article URL stays in the link target
            # only -- never printed. Rendering directly (instead of
            # handing headlines to the model to present) is what
            # guarantees results + per-headline 🎬 buttons.
            _label = _news_topic or "Top Headlines"
            _breaking = bool(re.search(r"\bbreaking\b", message or "", re.I))
            lines = [("**📰 Breaking News — " if _breaking
                      else "**📰 Latest News — ") + _label + "**\n"]
            if news.get("broadened"):
                lines.append(f"No results for the exact topic, so "
                             f"these are for the broadened search "
                             f"“{news['broadened']}”.\n")
            if news.get("fallback"):
                lines.append(f"Topic search for {_news_topic} returned "
                             "nothing from any source, so these are "
                             "general top headlines instead.\n")
            if news.get("stale"):
                lines.append("Live feeds are unreachable right now, so "
                             "these are the last headlines fetched"
                             + (f" at {news['cached_at']}"
                                if news.get("cached_at") else "")
                             + ".\n")
            if news["errors"]:
                log_console("NEWS", "Live news sources that returned "
                            "nothing for "
                            f"{_news_topic or 'top headlines'}: "
                            + "; ".join(news["errors"]))
            for it in news["items"]:
                # One bullet per headline, always: collapse whitespace
                # and strip markdown that would break the bold headline
                # (the client puts a 🎬 button at every headline).
                title = re.sub(r"\s+", " ",
                               str(it.get("title") or "")).replace("**", "").strip()
                src = (it.get("source") or "Source").replace("[", "").replace("]", "")
                # Topic search comes from Google News, whose titles
                # carry a " - Publisher" suffix: name the publisher
                # as the linked source, not the aggregator.
                if src == "Google News" and " - " in title:
                    title, _pub = title.rsplit(" - ", 1)
                    if _pub.strip():
                        src = _pub.strip().replace("[", "").replace("]", "")
                link = (it.get("link") or "").strip()
                cite = f"[{src}]({link})" if link.startswith(("http://", "https://")) and " " not in link and ")" not in link else src
                bullet = f"- **{title}** — {cite}"
                if it.get("published"):
                    bullet += f" · Published: {it['published']}"
                if it.get("summary"):
                    _summ = re.sub(r"\s+", " ",
                                   str(it["summary"])).replace("**", "").strip()
                    if _summ:
                        bullet += f" · Summary: {_summ}"
                lines.append(bullet)
            live_news_text = "\n".join(lines)
        else:
            # Honest failure: no invented headlines, detail in Console.
            _detail = "; ".join(news["errors"]) or "feeds returned no headlines"
            log_console("NEWS", f"Live news fetch failed for "
                                f"{_news_topic or 'top headlines'}: {_detail}")
            live_news_text = (
                "I couldn't fetch live headlines"
                + (f" about {_news_topic}" if _news_topic else "")
                + " just now — Google News, Bing News, BBC/NPR and "
                  "DuckDuckGo all returned nothing (detail in the "
                  "Console log). If this keeps happening, the "
                  "container likely has no outbound internet/DNS; "
                  "please try again in a moment.")
        _news_target = translation_target(req)
        if _news_target:
            live_news_text, _news_translated, _news_note = \
                translate_reply_text(live_news_text, _news_target,
                                     agent_id=_news_agent)
            if _news_translated and news["items"] \
                    and "📰" not in live_news_text:
                # Keep the structural news marker through translation
                # so every translated headline keeps its 🎬 button.
                live_news_text = "📰 " + live_news_text.lstrip()
            if not _news_translated and news["items"]:
                live_news_text += _news_note or (
                    "\n\n🌐 Translation is on, but no Engine "
                    "provider is configured to translate these "
                    "headlines — add a provider key in Engine, "
                    "then ask again.")
        record_route(_news_agent, "Your message points to news and current events, so live RSS headlines handle it.", message, outcome="text")
        append_session_message(session_id, {"role": "user", "content": (message or "Top headlines"), "media_mode": mode})
        append_session_message(session_id, {"role": "assistant", "content": live_news_text, "agent_id": _news_agent, "route_reason": "Live headlines from RSS feeds.", "media_mode": mode, "news_topic": _news_topic})
        return StreamingResponse(iter([live_news_text]), media_type="text/event-stream",
                                 headers={"X-Routed-Agent": _news_agent,
                                          "X-Routed-Agent-Name": get_agent(_news_agent)["name"],
                                          "X-Route-Reason": "Live headlines from RSS feeds.",
                                          "X-Chat-Session": session_id})
    # Pasted URL: fetch and read it, with an honest failure note if it fails.
    url_text = ""
    _urls = [] if req.youtube_script else URL_RE.findall(message or "")
    if _urls:
        fetched = fetch_url_text(_urls[0])
        if "error" in fetched:
            url_text = f"Fetching the pasted URL failed: {fetched['error']}. Say so honestly; do not invent its contents."
        else:
            url_text = (f"The user pasted this URL: {fetched['url']}\nTitle: {fetched.get('title') or '(no title)'}\n"
                        f"Page text (truncated):\n{fetched['text']}")
    # Auto-routing in the ONE combined chat: no General/Director
    # toggle or selector. The agent is chosen server-side from the
    # message (and attachments / mode); Director-type requests and
    # agreeing to a Director plan route to the Director in this same
    # session, general requests to the sub-agents. The decision +
    # reason are recorded for the flow dashboard and the bubble.
    known_agents = list_agents()
    requested = (req.agent_id or "auto").strip().lower()
    if (not req.youtube_script and mode == "general"
            and requested in ("auto", "", "director")
            and director_agreement(message, sess.get("messages", []))):
        routed_agent, route_reason = (
            "director",
            "You agreed to the Director's plan, so the Director "
            "continues in this same chat.")
    elif req.youtube_script:
        # YouTube draft script: never Director, never the news/
        # internet agents, whatever words the template contains
        # (research, headlines, corruption, ...). The General
        # Assistant answers with tools disabled below.
        routed_agent, route_reason = (
            "default",
            "YouTube draft script turn: General Assistant, "
            "structured script reply, no Director/headlines/live search.")
    elif requested in ("auto", "") or requested not in known_agents:
        routed_agent, route_reason = route_message(
            message, bool(req.attachments), req.media_mode)
    else:
        routed_agent, route_reason = requested, "Agent selected for this turn."
    req.agent_id = routed_agent
    _chat_outcome = ("audio" if req.media_mode == "audio" else
                     "video_preview" if req.media_mode == "video" else
                     "image" if req.media_mode == "image" else "text")
    if req.youtube_script:
        log_console("YOUTUBE", "Draft script turn (ephemeral; nothing "
                               "posted in main Chat, draft posts in "
                               "the Video chat and creates its session)")
    else:
        record_route(routed_agent, route_reason, message, outcome=_chat_outcome)
    display_message = message or ("📎 " + ", ".join(a.name or a.path for a in req.attachments))
    if attachment_context:
        message = (message + "\n\n[Attached files]\n" + "\n".join(attachment_context)) if message \
            else "[Attached files]\n" + "\n".join(attachment_context)
    # Video options travel with the turn so the agent generates the preview
    # frame in the requested view/quality, and the UI can badge the reply.
    video_opts, video_err = validate_video_options({
        "length": req.video_length, "quality": req.video_quality, "view": req.video_view,
        "camera_angle": req.video_camera_angle, "camera_view": req.video_camera_view,
        "camera_range": req.video_camera_range, "camera_zoom": req.video_camera_zoom,
        "camera_zoom_framing": req.video_camera_zoom_framing})
    extra_system = ""
    if media_attachments and req.media_mode in ("image", "video"):
        # Reference-image creation: generate from ALL attached references
        # together with the description, in attach order, so the preview
        # matches every one of them. The full set is attached as vision
        # input (media_attachments) and named here with file names.
        ref_names = ", ".join(f"'{r['name']}' ({r['path']})" for r in ref_images
                              if r["path"].lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp")))
        extra_system = (("Reference detection: the prompt pointed to "
                         + ", ".join(r["name"] for r in ref_detection["used"])
                         + "; left out: " + ", ".join(r["name"] for r in ref_detection["skipped"])
                         + ". Verify against the actual image content and generate from the used references only. ")
                        if ref_detection else "")
        extra_system += (f"The user attached {len(media_attachments)} reference image(s) for this creation"
                        + (f": {ref_names}. " if ref_names else ". ")
                        + "Generate the image / video preview from those exact reference "
                          "images together with the user's description, keeping each reference's "
                          "subject, look and composition in the order given. Do not substitute "
                          "a different subject, and do not drop any reference. ")
    # Profile sheet (fifth batch): one sheet image with the same subject from
    # four views (front, left, right, rear) with the attributes applied
    # consistently across the views.
    profile_attrs = dict(req.profile_attrs or {})
    prev_media = None
    for _m in reversed(sess.get("messages", [])):
        if (_m.get("role") == "assistant" and _m.get("media_path")
                and not _m.get("media_deleted")
                and _m["media_path"].lower().endswith(
                    (".png", ".jpg", ".jpeg", ".gif", ".webp"))):
            prev_media = _m
            break
    # Refinement with no new attachment: the generator must actually
    # SEE the previous image (its bytes as the first reference), plus
    # the previous creation's full reference set. Fail closed on a
    # partial set: if the previous image or any of its references
    # cannot be read, refuse instead of generating text-only / from
    # only some references.
    generation_attachments = media_attachments
    if (req.media_mode in ("image", "video") and prev_media
            and not req.attachments):
        _want = [{"path": prev_media["media_path"],
                  "name": prev_media.get("media_name")
                          or os.path.basename(prev_media["media_path"])}]
        # Original references travel through refinement chains via
        # generation_refs (kind=reference); the previous image itself
        # is kind=previous and is replaced by the newest result.
        for _r in ((prev_media.get("generation_refs") or [])
                   + (prev_media.get("ref_images") or [])):
            if isinstance(_r, dict) and _r.get("kind") == "previous":
                continue
            _rp = (_r.get("path") or "") if isinstance(_r, dict) else ""
            if _rp and _rp != prev_media["media_path"] and _rp.lower().endswith(
                    (".png", ".jpg", ".jpeg", ".gif", ".webp")):
                if _rp not in {w["path"] for w in _want}:
                    _want.append({"path": _rp,
                                  "name": _r.get("name") or os.path.basename(_rp)})
        _loaded = []
        for _w in _want:
            _full = resolve_existing(_w["path"])
            _ext = os.path.splitext(_w["path"])[1].lower()
            _mime = {".png": "image/png", ".jpg": "image/jpeg",
                     ".jpeg": "image/jpeg", ".gif": "image/gif",
                     ".webp": "image/webp"}.get(_ext)
            try:
                if not _full or not os.path.isfile(_full) or not _mime:
                    raise OSError("file not found")
                with open(_full, "rb") as _f:
                    _data = _f.read(MAX_ATTACHMENT_BYTES)
                if not _data:
                    raise OSError("file is empty")
            except Exception as _e:
                return JSONResponse(
                    {"error": f"Could not read the previous image/reference "
                              f"'{_w['name']}' ({_e}) — the refinement was not "
                              "started, so it is not generated from a partial "
                              "set of references. Re-attach the image to "
                              "continue."},
                    status_code=400)
            _loaded.append({"path": _w["path"], "name": _w["name"],
                            "mime_type": _mime,
                            "data_b64": base64.b64encode(_data).decode("ascii")})
        generation_attachments = _loaded
        log_console("MEDIA", "Refinement references loaded: "
                    + ", ".join(w["path"] for w in _want))
    if req.media_mode == "video" and _sheets:
        # Identity references: sheet images go into preview-frame
        # generation after the user's own references, so face/headwear
        # are generated from the sheet, not from text alone.
        _have = {a.get("path") for a in generation_attachments}
        for _entry in _sheet_reference_attachments(_sheets):
            if _entry.get("path") not in _have:
                generation_attachments = list(generation_attachments) + [_entry]
                _have.add(_entry.get("path"))
    if prev_media and (req.profile_sheet or req.media_mode in ("image", "video")) and prev_media.get("profile_attrs"):
        for _k, _v in (prev_media.get("profile_attrs") or {}).items():
            profile_attrs.setdefault(_k, _v)
    if req.media_mode in ("image", "video"):
        extra_system += (f"The user is creating {'an image' if req.media_mode == 'image' else 'a video'} "
                         f"in this turn (media mode: {req.media_mode}). ")
        if req.profile_sheet:
            _attr_bits = []
            for _k, _label in (("outer_wrap", "Outer wrap / clothing style"), ("tattoos", "Tattoos"),
                               ("scars", "Scars / marks"), ("other", "Other attributes")):
                if profile_attrs.get(_k):
                    _attr_bits.append(f"{_label}: {profile_attrs[_k]}")
            extra_system += ("Create ONE profile sheet image: the same subject from four views "
                             "in one image -- front, left side, right side, rear -- "
                             + (("with these attributes applied consistently across all four views: " + "; ".join(_attr_bits) + ". ") if _attr_bits else "")
                             + "Save it under data/images/ as a single sheet image. ")
        if prev_media and not req.attachments:
            # Refinement regeneration (fifth batch): a follow-up in the same
            # session regenerates the image / profile sheet from the previous
            # image, with the follow-up applied on top -- not a text-only reply.
            # The previous creation's FULL reference set travels with it, so a
            # retry / follow-up still matches every original reference.
            _prev_refs = ", ".join(f"'{r.get('name') or r.get('path')}' ({r.get('path')})"
                                   for r in (prev_media.get("ref_images") or [])
                                   if r.get("path"))
            extra_system += (f"Refinement: regenerate from the previous image at {prev_media['media_path']}, "
                             "attached as the first reference image for this generation "
                             f"(keep the same subject and composition; apply this follow-up on top of it"
                             + (f"; profile attributes carried forward: {profile_attrs}" if profile_attrs else "")
                             + (f"; the previous creation used these reference images, keep matching all of them: {_prev_refs}" if _prev_refs else "")
                             + "). ")
    if _sheets:
        extra_system += sheet_direction(_sheets, _sheet_dialogue,
                                        lip_sync=req.lip_sync) + " "
        extra_system += ("Included voice profile(s): " + ", ".join(
            str(x.get("voice_name") or x.get("audio_profile_name") or "unmapped")
            for x in _sheets) + ". Sheet voice wins over any character "
            "voice selection; clone each line from that profile's "
            "original sample, never a default voice. ")
    if req.media_mode == "video" and _video_voice:
        extra_system += (
            f"Country language / voice for dialogue and narration: "
            f"{_video_voice['label']}"
            + (f" · locale {_video_voice['locale']}" if _video_voice.get("locale") else "")
            + (f" · {_video_voice['gender']}" if _video_voice.get("gender") else "")
            + f" ({_video_voice['tier']}). Speak dialogue in that "
              "country language/accent with lip sync to the speaker; "
              "a character sheet's mapped voice profile still wins "
              "for that character, and a clone profile is never "
              "replaced by a default voice. ")
    if req.media_mode == "video" and prev_media and is_refinement_prompt(message):
        extra_system += ("Prompt continue refinement: this follow-up "
                         "refines the latest clip in this session, carrying "
                         "its frame, character sheet(s), original references, "
                         "voice and dialogue forward; actual video "
                         "regenerates automatically. ")
    if req.media_mode == "image" and image_opts:
        extra_system += (
            "Image camera options: " + image_options_label(image_opts) + ". "
            + image_camera_direction(image_opts) + " Compose the still image "
            "itself from that camera angle, view, range and zoom/focal framing. ")
        if req.profile_sheet:
            extra_system += (
                "Profile-sheet layout takes precedence for angle/view: keep the "
                "same subject in front, left, right and rear views in one sheet; "
                "apply the selected range and zoom framing consistently to each view. ")
    if req.media_mode == "video" and video_opts:
        extra_system += (
            f"Video options: length {VIDEO_LENGTHS[video_opts['length']]}s, "
            f"quality {VIDEO_QUALITIES[video_opts['quality']]}, "
            f"view {VIDEO_VIEWS[video_opts['view']]} ({video_opts['view']}). "
            + video_camera_direction(video_opts) + " Compose the preview "
            "frame itself from that camera angle, view and range. "
            f"When you create the video preview image, save it under "
            f"data/videos/previews/ in that aspect ratio and quality, and "
            f"say so in your reply. Do not claim the still preview is a playable video.")
    if req.media_mode in ("image", "video"):
        extra_system += ("Save generated images under data/images/ (or data/videos/previews/ "
                         "for video previews); the UI shows a preview with a download button automatically.")
    elif video_err:
        log_console("CHAT", f"Ignoring invalid video options: {video_err}")
    if live_news_text:
        extra_system = (live_news_text + "\n\n") + extra_system
    if url_text:
        extra_system = (url_text + "\n\n") + extra_system
    # youtube_script turns return via _youtube_script_response()
    # below (bounded, failover, plain error) and never reach the
    # streaming turn, so a slow/hanging provider cannot leave the
    # Video-chat status spinning forever.
    # Translation direction goes LAST in the system prompt: buried
    # ahead of the fetched headlines it lost to their "exactly as
    # given" wording and replies stayed English. The deterministic
    # translate_reply_text() pass below still guarantees the text.
    _translate_target = translation_target(req)
    if req.youtube_script:
        return _youtube_script_response(message, _translate_target)
    _translate_dir = translation_direction(req)
    if _translate_dir:
        extra_system = (extra_system + "\n\n" + _translate_dir).strip()
    user_msg = {"role": "user", "content": display_message, "media_mode": mode,
                "profile_sheet": bool(req.profile_sheet), "profile_attrs": profile_attrs,
                "media_path": (media_attachments[0]["path"] if media_attachments else ""),
                # ALL attached reference images, in attach order (tenth batch).
                # media_path above stays the first one for older readers.
                "ref_images": ref_images, "ref_detection": ref_detection,
                "attachments": [{"path": a.path, "name": a.name or a.path} for a in (req.attachments or [])],
                "video_profile_sheet_ids": _sheet_ids,
                "character_sheets": _sheets,
                "dialogue_attribution": _sheet_dialogue,
                "video_voice": _video_voice,
                "video_options": (video_opts or {}) if req.media_mode == "video" else {},
                "image_options": image_opts if req.media_mode == "image" else {},
                "translate_country": (req.translate_country or "").strip().upper()
                    if translation_direction(req) else "",
                "lip_sync": bool(req.lip_sync),
                "youtube_draft": (_clean_youtube_draft(req.youtube_draft)
                                  if req.media_mode == "video" else {})}
    if not req.youtube_script:
        append_session_message(session_id, user_msg)
        CHAT_HISTORY.append({"role": "user", "content": display_message})
    if req.youtube_script:
        # Script turn sees only its own prompt -- no General chat
        # history is read into it and none is written back.
        recent = [{"role": "user", "content": message}]
    else:
        sess_msgs = [m for m in sess.get("messages", []) if m.get("role") in ("user", "assistant")]
        recent = [{"role": m["role"], "content": m["content"]} for m in sess_msgs[-11:]]
        # The enriched message (with attachment contents) is what the agent sees.
        recent = recent[:-1] + [{"role": "user", "content": message}] if recent else [{"role": "user", "content": message}]
    _chat_len_before = len(CHAT_HISTORY)

    _det_caption = ""
    if ref_detection:
        _det_caption = ("🔎 Reference detection (vision): your prompt pointed to "
                        + ", ".join(r["name"] for r in ref_detection["used"])
                        + " — " + ", ".join(r["name"] for r in ref_detection["skipped"])
                        + " was left out. Say 'regenerate using all my reference images' to restore it.\n\n")
    def _stream_with_session():
        if _det_caption:
            yield _det_caption
        if routed_agent == "director" and mode == "general":
            # Director as a chat agent in the main Chat tab too: same
            # multi-turn session, research/troubleshoot/fix via the
            # Director loop (owner-gated tools), plain answers otherwise.
            yield from _director_chat_turn(
                session_id, message, recent,
                owner_ok=owner_token_ok(request),
                auto_approve=bool(req.director_auto_approve),
                target=(req.director_target if req.director_target in
                        ("workspace", "repo") else "workspace"),
                media_mode=mode,
                route_reason=route_reason,
                extra_direction=translation_direction(req),
                translate_target=_translate_target)
            return
        if req.media_mode in ("image", "video"):
            if req.media_mode == "video" and _prev_video_msg is not None \
                    and not req.attachments:
                # Chat follow-up refinement SKIPS preview generation
                # (2026-12-30): reuse the previous clip's preview frame
                # and start the actual-video job directly, refinement
                # applied in video generation; sheets/voices/dialogue
                # carried. Newly attached references (handled below)
                # still get a preview first.
                _preview_path = _prev_video_msg["media_path"]
                _msgs = sess.get("messages", [])
                _idx = _msgs.index(_prev_video_msg) \
                    if _prev_video_msg in _msgs else len(_msgs)
                _orig_user = next((x for x in reversed(_msgs[:_idx])
                                   if x.get("role") == "user"), {})
                _orig_prompt = _orig_user.get("content") or ""
                _job_prompt = ((_orig_prompt + "\n") if _orig_prompt
                               else "") + "Refinement: " + display_message
                _opts = video_opts if video_opts and not video_err else \
                    normalize_legacy_video_options(
                        _prev_video_msg.get("video_options") or {})
                _job_id = _start_actual_video_job(
                    _preview_path, _job_prompt, _opts,
                    voice=_video_voice, sheets=_sheets,
                    sheet_ids=_sheet_ids, dialogue=_sheet_dialogue,
                    voice_profile_id=(_video_voice or {}).get(
                        "profile_id", ""),
                    lip_sync=req.lip_sync)
                log_console("VIDEO", f"Chat follow-up refinement job "
                                     f"{_job_id} started from reused "
                                     f"frame {_preview_path} "
                                     "(preview skipped)")
                _payload = {"path": _preview_path,
                            "name": os.path.basename(_preview_path)}
                _marker = "[[IMAGE:" + base64.urlsafe_b64encode(
                    json.dumps(_payload).encode("utf-8")).decode(
                        "ascii") + "]]"
                _job_payload = {"job_id": _job_id,
                                "preview_path": _preview_path}
                _job_marker = "[[VIDEOJOB:" + base64.urlsafe_b64encode(
                    json.dumps(_job_payload).encode("utf-8")).decode(
                        "ascii") + "]]"
                _text = ("🎬 Refining — actual video generating straight "
                         "from the previous clip's preview frame (no new "
                         "preview generated).\n" + _marker + "\n"
                         + _job_marker)
                append_session_message(session_id, {
                    "role": "assistant", "content": _text,
                    "agent_id": routed_agent,
                    "route_reason": route_reason,
                    "media_mode": mode,
                    "media_path": _preview_path,
                    "media_name": os.path.basename(_preview_path),
                    "ref_images": _prev_video_msg.get("ref_images") or [],
                    "generation_refs":
                        _prev_video_msg.get("generation_refs") or [],
                    "video_profile_sheet_ids": _sheet_ids,
                    "character_sheets": _sheets,
                    "dialogue_attribution": _sheet_dialogue,
                    "video_voice": _video_voice,
                    "video_options": _opts,
                    "video_job_id": _job_id,
                    "lip_sync": bool(req.lip_sync)})
                CHAT_HISTORY.append({"role": "assistant",
                                     "content": _text})
                yield _text
                return
            # Direct generation: save the file first, then stream the
            # marker and persist the assistant message WITH media_path,
            # so the preview stays after reload and lands in Files.
            kind_label = "video preview frame" if req.media_mode == "video" else "image"
            yield f"\U0001f3a8 Generating your {kind_label}...\n"
            prompt = (display_message + "\n\n" + extra_system).strip()
            try:
                data, ext, prov_label, img_model = generate_image_bytes(
                    prompt, generation_attachments or None,
                    media_kind="video" if req.media_mode == "video" else "image")
            except Exception as e:
                # Error recorded in Console only — not posted in chat,
                # not persisted as an assistant message, not read aloud.
                # The prompt stays as the user message in this session.
                log_console("ERROR", _redact_secrets(
                    f"Image generation failed: {e} Prompt kept in "
                    "session; fix the provider/key or try again; "
                    "nothing was saved."))
                return
            if req.media_mode == "video" and _sheets:
                # Pre-save identity check vs each sheet (face/headwear);
                # ONE correction regeneration naming the fault, then
                # save the best. Check failure never blocks saving.
                _ok, _fault = check_preview_identity(data, ext, _sheets)
                if _ok is False:
                    log_console("VIDEO", "Preview identity check failed "
                                         f"({_fault}); one correction "
                                         "regeneration.")
                    try:
                        _data2, _ext2, _prov2, _model2 = \
                            generate_image_bytes(
                                prompt + "\n\nCORRECTION — the previous "
                                f"preview got this wrong: {_fault}. Fix "
                                "exactly that: each character's face and "
                                "signature headwear must match their "
                                "character sheet exactly (design, "
                                "colour, full head coverage, ears/"
                                "features on the headwear, position), "
                                "never shrunk, dropped or swapped.",
                                generation_attachments or None,
                                media_kind="video")
                        _ok2, _fault2 = check_preview_identity(
                            _data2, _ext2, _sheets)
                        if _ok2 is not False:
                            data, ext, prov_label, img_model = \
                                _data2, _ext2, _prov2, _model2
                        else:
                            log_console("VIDEO", "Correction preview "
                                                 "still mismatched "
                                                 f"({_fault2}); saving "
                                                 "the first preview.")
                    except Exception as _ce:
                        log_console("VIDEO", "Correction preview "
                                             f"generation failed ({_ce}); "
                                             "saving the first preview.")
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            if req.media_mode == "video":
                rel_dir, prefix = "data/videos/previews", "preview"
            elif req.profile_sheet:
                rel_dir, prefix = "data/images", "profile-sheet"
            else:
                rel_dir, prefix = "data/images", "image"
            name = f"{prefix}-{stamp}-{uuid.uuid4().hex[:6]}{ext}"
            rel = f"{rel_dir}/{name}"
            dest = safe_path(rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as f:
                f.write(data)
            if req.profile_sheet:
                # Register locally so the sheet is pickable in
                # Video/Story at once, with its audio mapping (None
                # default) saved from the creation form.
                try:
                    register_profile_sheet(
                        rel, profile_attrs,
                        (req.profile_audio_profile_id or "").strip())
                except Exception as _e:
                    log_console("MEDIA", f"Profile sheet register failed: {_e}")
            payload = {"path": rel, "name": name, "v": os.stat(dest).st_mtime_ns}
            marker = "[[IMAGE:" + base64.urlsafe_b64encode(
                json.dumps(payload).encode("utf-8")).decode("ascii") + "]]"
            caption = (f"Here is your {kind_label} (generated with "
                       f"{prov_label} {img_model}, saved to {rel}).")
            if req.media_mode == "video":
                caption += " Use View actual video to render it from this exact preview frame."
            text = caption + "\n" + marker
            append_session_message(session_id, {
                "role": "assistant", "content": _det_caption + text,
                "agent_id": routed_agent, "route_reason": route_reason,
                "media_mode": mode, "profile_sheet": bool(req.profile_sheet),
                "profile_attrs": profile_attrs, "ref_detection": ref_detection,
                "media_path": rel, "media_name": name,
                "ref_images": ref_images,
                "generation_refs": [
                    {"path": a["path"], "name": a.get("name") or a["path"],
                     "kind": ("previous" if prev_media and not req.attachments
                              and a["path"] == prev_media["media_path"]
                              else "character_sheet" if a["path"] in
                              {sh.get("path") for sh in _sheets}
                              else "reference")}
                    for a in generation_attachments],
                "video_profile_sheet_ids": _sheet_ids,
                "character_sheets": _sheets,
                "dialogue_attribution": _sheet_dialogue,
                "video_voice": _video_voice,
                "video_length": req.video_length, "video_quality": req.video_quality,
                "video_view": req.video_view, "video_options": (video_opts or {}) if req.media_mode == "video" else {},
                "image_options": image_opts if req.media_mode == "image" else {},
                "lip_sync": bool(req.lip_sync)})
            CHAT_HISTORY.append({"role": "assistant", "content": text})
            log_console("CHAT", f"Generated {kind_label} saved to {rel} via {prov_label}")
            yield text
            return
        # Main Chat text turn (image/video returned above; audio keeps
        # its local-fallback/failed handling): if every selected
        # provider limits out or is temporarily unavailable, the exact
        # default response is the assistant reply and is persisted in
        # this session below like any final answer.
        _turn = stream_agent_turn(
            req.agent_id, recent, save_to_chat=not req.youtube_script,
            require_write_approval=False, extra_system=extra_system,
            media_attachments=media_attachments or None,
            allow_tools=not req.youtube_script,
            chat_default_on_exhaustion=mode == "general")
        if _translate_target and mode == "general":
            # Translation on: buffer the finished reply and translate
            # the TEXT before anything is shown, persisted below or
            # read aloud — the direction alone left replies English
            # while only the agent voice switched language. Media
            # modes never reach here with a target (translation_target
            # is None for them) and keep streaming as before.
            _raw_reply = "".join(_turn)
            _reply, _translated, _note = translate_reply_text(
                _raw_reply, _translate_target, agent_id=req.agent_id)
            if _note:
                _reply += _note
            if _reply != _raw_reply and not req.youtube_script:
                # CHAT_HISTORY holds the untranslated reply; swap it
                # so the session copy below persists the same
                # translated text the bubble shows and voice reads
                # (tool-status lines and approval markers stay
                # stream-only, as before).
                _persisted = re.sub(
                    r"\n?\*\[Running [A-Za-z0-9_]+\.\.\.\]\*[^\n]*",
                    "", _reply)
                _persisted = re.sub(
                    r"\[\[APPROVAL:[A-Za-z0-9_=+\-/]+\]\]", "",
                    _persisted).strip()
                for _msg in reversed(CHAT_HISTORY):
                    if _msg.get("role") == "assistant":
                        _msg["content"] = _persisted
                        break
            if _reply:
                yield _reply
        else:
            yield from _turn
        # The assistant reply was appended to CHAT_HISTORY by the turn; copy
        # it into this session (with its media mode) so the session stays whole.
        try:
            if not req.youtube_script and len(CHAT_HISTORY) > _chat_len_before:
                last = CHAT_HISTORY[-1]
                if last.get("role") == "assistant":
                    _mp = ""
                    _mm = re.search(r"\[\[IMAGE:([A-Za-z0-9_=-]+)\]\]", last["content"] or "")
                    if _mm:
                        try:
                            _mp = json.loads(base64.urlsafe_b64decode(_mm.group(1))).get("path", "")
                        except Exception:
                            _mp = ""
                    append_session_message(session_id, {"role": "assistant", "content": _det_caption + last["content"], "media_path": _mp, "ref_detection": ref_detection,
                                                        "agent_id": routed_agent, "route_reason": route_reason,
                                                        "media_mode": mode, "profile_sheet": bool(req.profile_sheet),
                                                        "profile_attrs": profile_attrs,
                                                        "image_options": image_opts if req.media_mode == "image" else {}})
        except Exception as e:
            log_console("CHAT", f"Could not record reply in session: {e}")

    return StreamingResponse(
        _stream_with_session(),
        media_type="text/event-stream",
        headers={"X-Routed-Agent": routed_agent,
                 "X-Routed-Agent-Name": get_agent(routed_agent)["name"],
                 "X-Route-Reason": route_reason,
                 "X-Chat-Session": session_id}
    )


@app.post("/api/refine-prompt")
def api_refine_prompt(req: RefineReq):
    draft = (req.draft or "").strip()
    if not draft:
        return JSONResponse({"error": "Draft prompt required."}, status_code=400)
    style_id = LEGACY_REFINE_STYLE_ALIASES.get(req.style, req.style)
    style = REFINE_STYLES.get(style_id)
    if not style:
        return JSONResponse({"error": f"Unknown refine style '{req.style}'."}, status_code=400)
    # Coherent association: a style only refines its own category's
    # composer (General chat / Image / Audio / Video).
    wanted = REFINE_CATEGORY_BY_MODE.get((req.mode or "").strip().lower())
    if wanted and style[1] != wanted:
        return JSONResponse(
            {"error": f"'{style[0]}' is a {style[1]} refinement — "
                      f"choose a {wanted} option for this composer."},
            status_code=400)
    result = refine_prompt_with_engine(draft, style_id)
    if "error" in result:
        return JSONResponse({"error": result["error"]}, status_code=400)
    return result


@app.get("/api/refine-styles")
def api_refine_styles():
    # Short key list only: exactly four associated options per
    # category (preview parity); older ids resolve via aliases.
    styles = []
    per_category = {}
    for style_id, (label, category, mode, hint, _template) in REFINE_STYLES.items():
        per_category[category] = per_category.get(category, 0) + 1
        if per_category[category] > 4:
            continue
        styles.append({"id": style_id, "label": label, "category": category,
                       "mode": mode, "hint": hint})
    return {"styles": styles,
            "categories": ["general", "image", "audio", "video"]}


@app.post("/api/chat/attachments")
async def api_chat_attachments(files: list[UploadFile] = File(...)):
    """Upload up to 5 files (6 MB each) for a Chat message.

    Files are saved under data/uploads/ and also appear in Files. Returns
    metadata the client sends back with POST /api/chat.
    """
    if len(files) > MAX_CHAT_ATTACHMENTS:
        return JSONResponse({"error": f"At most {MAX_CHAT_ATTACHMENTS} files per message."}, status_code=400)
    out = []
    for file in files:
        data = await file.read()
        if len(data) > MAX_ATTACHMENT_BYTES:
            return JSONResponse(
                {"error": f"'{file.filename}' is larger than 6 MB."}, status_code=400)
        name = os.path.basename(file.filename or "upload")
        rel = "data/uploads/" + name
        dest = safe_path(rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(data)
        ext = os.path.splitext(name)[1].lower()
        kind = "image" if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp") else (
            "video" if ext in VIDEO_EXTS else ("text" if ext in TEXT_ATTACHMENT_EXTS else "file"))
        out.append({"path": rel, "name": name, "size": len(data),
                    "content_type": file.content_type or "", "kind": kind})
        log_console("CHAT", f"Chat attachment uploaded: {rel} ({len(data)} bytes)")
    return {"attachments": out}


def _refresh_sheet_mappings(sheets):
    """Stored sheet dicts with current audio mapping/name refreshed
    from the merged sheet list (mapping may have changed since the
    clip was created; the sheet identity itself is the clip's own)."""
    try:
        current = {}
        for sh in merged_character_sheets():
            for k in (sh.get("id"), sh.get("path")):
                if k is not None:
                    current[str(k)] = sh
    except Exception:
        current = {}
    out = []
    for sh in sheets or []:
        if not isinstance(sh, dict):
            continue
        fresh = current.get(str(sh.get("id"))) or \
            current.get(str(sh.get("path")))
        out.append({**sh, **fresh} if fresh else dict(sh))
    return out


def _start_actual_video_job(preview_path, prompt, opts, voice=None,
                            sheets=None, sheet_ids=None, dialogue=None,
                            voice_profile_id="", lip_sync=True,
                            youtube_draft=None):
    """Create + start an actual-video job carrying sheets/dialogue/
    voice picks. Returns job_id."""
    job_id = uuid.uuid4().hex[:12]
    job = {"id": job_id, "status": "pending",
           "preview_path": preview_path,
           "prompt": prompt or "", "options": opts,
           "video_path": None, "error": None,
           "video_voice": voice,
           "voice_profile_id": voice_profile_id or "",
           "character_sheets": sheets or [],
           "video_profile_sheet_ids": list(sheet_ids or []),
           "dialogue": dialogue or [],
           "lip_sync": bool(lip_sync),
           "youtube_draft": _clean_youtube_draft(youtube_draft),
           "created_at": datetime.now().strftime("%H:%M:%S")}
    with VIDEO_JOBS_LOCK:
        VIDEO_JOBS[job_id] = job
    log_console("VIDEO", f"Actual-video job {job_id} started from "
                         f"{preview_path} ({video_options_label(opts)})")
    threading.Thread(target=_run_actual_video_job, args=(job_id,),
                     daemon=True).start()
    return job_id


@app.post("/api/video/actual")
def api_video_actual(req: VideoActualReq):
    """Start generating the actual video from a preview frame only.

    The preview starting image (preview_path) is the ONLY source: the
    background job retrieves that exact file first and fails closed if it
    cannot. Text-to-video, a new starting image and any other source are
    not used. Stored-clip fidelity: when the preview belongs to a stored
    clip, that clip's own options/prompt/sheets/dialogue/voice are used
    (older clips keep their options), never the current UI picks. A
    finished MP4 path resolves to its stored preview frame. Poll
    GET /api/video/jobs/{job_id} for the result.
    """
    preview_path = _resolve_preview_frame_path(req.preview_path)
    if not preview_path:
        return JSONResponse(
            {"error": "The preview starting image could not be found, so no actual video was generated. "
                      "Ask the agent to create the video preview again."}, status_code=400)
    stored = _stored_clip_record(preview_path)
    if not stored and req.preview_path != preview_path:
        meta = _video_meta_record(req.preview_path)
        if meta:
            stored = {"prompt": meta.get("prompt") or "",
                      "options": meta.get("options") or {},
                      "character_sheets": meta.get("character_sheets") or [],
                      "video_profile_sheet_ids":
                          meta.get("video_profile_sheet_ids") or [],
                      "dialogue": meta.get("dialogue") or [],
                      "video_voice": meta.get("video_voice"),
                      "youtube_draft": meta.get("youtube_draft") or {}}
    if stored.get("options"):
        opts = normalize_legacy_video_options(stored["options"])
        err = None
    else:
        opts, err = validate_video_options(
            {"length": req.length, "quality": req.quality, "view": req.view,
             "camera_angle": req.camera_angle, "camera_view": req.camera_view,
             "camera_range": req.camera_range, "camera_zoom": req.camera_zoom,
             "camera_zoom_framing": req.camera_zoom_framing})
    if err:
        return JSONResponse({"error": err}, status_code=400)
    prompt = stored.get("prompt") or req.prompt or ""
    from thirteenth_video import validate_sheet_selection, \
        extract_dialogue_lines
    sheet_ids = list(req.video_profile_sheet_ids or [])
    sheets = []
    if sheet_ids:
        sheets, sheet_err = validate_sheet_selection(
            sheet_ids, profile_folder_character_sheets(), "video")
        if sheet_err:
            return JSONResponse({"error": sheet_err}, status_code=400)
    elif stored.get("character_sheets"):
        sheets = _refresh_sheet_mappings(stored["character_sheets"])
        sheet_ids = list(stored.get("video_profile_sheet_ids") or
                         [sh.get("id") for sh in sheets if sh.get("id")])
    dialogue = [d for d in (req.dialogue or []) if isinstance(d, dict)] \
        or list(stored.get("dialogue") or [])
    if not dialogue and prompt:
        dialogue = extract_dialogue_lines(prompt, sheets)
    voice, voice_err = resolve_media_voice(req.video_voice_id)
    if voice_err:
        return JSONResponse({"error": voice_err}, status_code=400)
    if voice is None:
        voice = stored.get("video_voice")
    voice_profile_id = req.voice_profile_id or \
        ((voice or {}).get("profile_id") or "")
    job_id = _start_actual_video_job(
        preview_path, prompt, opts, voice=voice, sheets=sheets,
        sheet_ids=sheet_ids, dialogue=dialogue,
        voice_profile_id=voice_profile_id, lip_sync=req.lip_sync,
        youtube_draft=stored.get("youtube_draft") or {})
    return {"job_id": job_id, "status": "pending", "options": opts,
            "label": video_options_label(opts),
            "preview_path": preview_path}


@app.get("/api/video/jobs/{job_id}")
def api_video_job(job_id: str):
    with VIDEO_JOBS_LOCK:
        job = VIDEO_JOBS.get(job_id)
    if not job:
        return JSONResponse({"error": "Video job not found."}, status_code=404)
    out = dict(job)
    if job.get("video_path"):
        out["video_url"] = f"/api/preview/{job['video_path']}"
        out["download_url"] = f"/api/download/{job['video_path']}"
    return out


@app.get("/api/video/provider")
def api_video_provider():
    return video_provider_status()


class LastFrameReq(BaseModel):
    session_id: str = ""
    preview_path: str = ""
    video_path: str
    image_base64: str
    content_type: str = "image/png"


def _message_preview_paths(msg: dict) -> set:
    """Preview image paths a chat message references: its media_path plus
    any [[IMAGE:...]] markers decoded from its content."""
    paths = set()
    if msg.get("media_path"):
        paths.add(msg["media_path"])
    for m in re.finditer(r"\[\[IMAGE:([A-Za-z0-9_=\-]+)\]\]", msg.get("content") or ""):
        try:
            raw = base64.urlsafe_b64decode(m.group(1) + "=" * (-len(m.group(1)) % 4))
            payload = json.loads(raw.decode("utf-8"))
            if payload.get("path"):
                paths.add(payload["path"])
        except Exception:
            pass
    return paths


@app.post("/api/videos/last-frame")
def api_save_last_frame(req: LastFrameReq):
    """Save the last frame of a chat video's actual (playable) video —
    captured in the browser from the real video file — as a reference
    image. The frame is stored as its own image message in the same chat
    session (so it shows in chat and in Files → Images with rename/delete
    like any created image) and is linked back onto the video message as
    its last-frame reference, ready to be attached as the reference image
    for the next image/video creation. (Tenth batch, ported from the
    hosted preview.)"""
    sess = get_chat_session(req.session_id) if req.session_id else None
    video_full = resolve_existing(req.video_path)
    if not video_full or not os.path.isfile(video_full):
        return JSONResponse({"error": "Generate the actual video first — the last frame can only be saved once the playable video exists. Tap 'View actual video' on the video, then save its last frame."}, status_code=400)
    video_msg = None
    if sess:
        for m in sess.get("messages", []):
            if m.get("role") == "assistant" and req.preview_path in _message_preview_paths(m):
                video_msg = m
                break
    try:
        raw = base64.b64decode(req.image_base64, validate=False)
    except Exception:
        return JSONResponse({"error": "The captured last frame could not be decoded — try saving it again."}, status_code=400)
    if not raw:
        return JSONResponse({"error": "The captured last frame was empty — try saving it again."}, status_code=400)
    if len(raw) > 12_000_000:
        return JSONResponse({"error": "The captured last frame is too large to save."}, status_code=400)
    ct = (req.content_type or "image/png").lower()
    ext = "jpg" if ("jpeg" in ct or "jpg" in ct) else ("webp" if "webp" in ct else "png")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    short = ((video_msg or {}).get("id") or "video").replace("msg-", "")[:8]
    name = f"last-frame-{short}-{stamp}.{ext}"
    rel = f"data/images/{name}"
    full = safe_path(rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "wb") as f:
        f.write(raw)
    frame_msg = {"role": "assistant", "content": "✓ Last frame saved.",
                 "agent_id": (video_msg or {}).get("agent_id", ""),
                 "media_mode": "image",
                 "media_path": rel, "media_name": name,
                 "last_frame_of": (video_msg or {}).get("id") or req.preview_path}
    if sess:
        append_session_message(req.session_id, frame_msg)
        # Link the saved frame back onto the video message.
        if video_msg:
            with CHAT_SESSIONS_LOCK:
                s = CHAT_SESSIONS.get(req.session_id)
                if s:
                    for m in s.get("messages", []):
                        if m.get("id") == video_msg.get("id"):
                            m["last_frame_path"] = rel
                            m["last_frame_name"] = name
                            m["last_frame_message_id"] = frame_msg.get("id")
                    _save_chat_sessions_locked()
    log_console("MEDIA", f"Last frame of video {req.preview_path} saved as reference image {rel} ({len(raw)} bytes).")
    return {"status": "saved", "image_path": rel, "image_name": name,
            "image_message_id": frame_msg.get("id"), "last_frame_path": rel}




# --- Prompt templates (Dec 31, Hoang) ------------------------------------
# The "Generate YouTube prompt" form is saved as Prompt Template #1
# under workspace/data/prompt_template/ (seeded missing-only, never
# overwriting Hoang's edits). Its last two inputs -- Title suffix and
# Hashtags rule -- were removed from the template; hashtags are still
# requested internally in the structured description above and
# auto-filled by the upload form. The Topic (and Source) items are
# placeholders: clicking a headline's button builds the actual prompt
# from the selected template with Topic = that headline. Templates
# can be selected (remembered), modified, updated, saved as new and
# deleted (owner-gated writes). Deleting the last template does not
# reseed silently -- the form offers Restore Prompt Template #1.
PROMPT_TEMPLATE_DIR = os.path.join(WORKSPACE_DIR, "data", "prompt_template")
_PROMPT_TEMPLATE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_PROMPT_TEMPLATE_DEFAULT = {
    "id": "prompt-template-1",
    "name": "Prompt Template #1",
    "fields": [
        {"key": "intro", "label": "Intro", "rows": 2,
         "value": "You write high-retention YouTube Shorts and TikTok videos that people watch to the end."},
        {"key": "target_format", "label": "Target format", "rows": 1,
         "value": "Target format: vertical short-form video (YouTube Shorts)."},
        {"key": "topic", "label": "Topic (headline passed through)", "rows": 2,
         "value": ""},
        {"key": "source", "label": "Source (named for \u201caccording to <outlet>\u201d)", "rows": 1,
         "value": ""},
        {"key": "angle", "label": "Angle", "rows": 2,
         "value": "Angle: Frame it as a bold challenge with a clear obstacle and a clear outcome."},
        {"key": "length", "label": "Length", "rows": 2,
         "value": "Length: about 24\u201330 words of spoken narration, breathing room (10 seconds). Use short, punchy clauses written for the ear."},
        {"key": "stakes", "label": "Stakes rule", "rows": 2,
         "value": "Every sentence must raise the stakes or move toward the reveal. Cut tangents, filler, and pleasantries."},
        {"key": "format", "label": "Format \u2014 debate avatars", "rows": 3,
         "value": "Format as a fast back-and-forth debate between two editorial political-cartoon avatars: Speaker A (skeptical pragmatist) and Speaker B (bold optimist). Alternate short turns."},
        {"key": "scene_prompt", "label": "Scene prompt rule", "rows": 3,
         "value": "Also write a concise 8-to-14 word visual summary of the prompt in `scene_prompt` describing a semi-realistic background scene that illustrates what they are debating."},
        {"key": "title_rule", "label": "Title rule", "rows": 3,
         "value": "Phrase `title` as a punchy, viral question that sparks disagreement (for example: 'Is <topic> actually helping, or making things worse?')."},
        {"key": "hook", "label": "Hook rule", "rows": 3,
         "value": "The first line is the hook: state the promise, contrast, or tension in under 9 words. No greetings, no intro, no 'hey guys', no channel name."},
        {"key": "ending", "label": "Ending / loop rule", "rows": 2,
         "value": "End on the payoff and make the final clause flow grammatically back into the opening hook."},
        {"key": "who_benefits", "label": "Who benefits / who bears the cost", "rows": 3,
         "value": "Include one short beat on who benefits from this and who bears the cost. Name only parties the headline names or that follow directly from the facts, and mark inference with 'appears to' or 'critics say'."},
        {"key": "accountability", "label": "Accountability check", "rows": 5,
         "value": "Accountability check: say plainly whether the reported conduct, if true, would fit the definition of corruption (abusing public office or entrusted power for private gain, such as bribery or embezzlement). Give the definition in everyday words and name which element the reporting does or does not establish. If the story does not involve any of these, say nothing about them and write normally; never stretch a story to fit. Name who would investigate (for example prosecutors, regulators or the International Criminal Court) when relevant."},
        {"key": "wording", "label": "Wording rules", "rows": 4,
         "value": "Wording rules for that check: say 'alleged', 'reportedly' or 'according to <outlet>' for anything not established. Never state or imply that a named person or organisation committed a crime unless a court or tribunal has convicted them or found them liable. Use only facts in the headline given; when unsure, hedge instead of guessing."},
        {"key": "keyword", "label": "Keyword rule", "rows": 2,
         "value": "Pick the main searchable topic keyword (1 to 3 words). Use it in the first sentence of the script, and in the title."},
    ],
}

def _prompt_template_path(tid):
    if not _PROMPT_TEMPLATE_ID_RE.match(tid or ""):
        return None
    return os.path.join(PROMPT_TEMPLATE_DIR, tid + ".json")

def _prompt_template_write(path, data):
    os.makedirs(PROMPT_TEMPLATE_DIR, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)

def _prompt_templates_ensure_seed():
    """Seed Prompt Template #1 missing-only. A .seeded marker stops
    a deleted template from silently coming back."""
    try:
        os.makedirs(PROMPT_TEMPLATE_DIR, exist_ok=True)
        marker = os.path.join(PROMPT_TEMPLATE_DIR, ".seeded")
        seed = _prompt_template_path(_PROMPT_TEMPLATE_DEFAULT["id"])
        if not os.path.exists(marker):
            if not os.path.exists(seed):
                _prompt_template_write(seed, _PROMPT_TEMPLATE_DEFAULT)
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write("Prompt Template #1 seeded; delete the template "
                         "in the form, it will not be reseeded.\n")
    except OSError as exc:
        log_console("PROMPT-TEMPLATE", f"seed skipped: {exc}")

def _clean_prompt_template(raw, tid=None):
    """Validate/normalise a template payload; raise ValueError."""
    if not isinstance(raw, dict):
        raise ValueError("template must be an object")
    name = str(raw.get("name") or "").strip()
    if not name or len(name) > 80:
        raise ValueError("template name is required (max 80 characters)")
    fields_in = raw.get("fields")
    if not isinstance(fields_in, list) or not (1 <= len(fields_in) <= 40):
        raise ValueError("template needs 1-40 instruction fields")
    fields, seen = [], set()
    for f in fields_in:
        if not isinstance(f, dict):
            raise ValueError("each field must be an object")
        key = str(f.get("key") or "").strip().lower()
        if not re.match(r"^[a-z][a-z0-9_]{0,39}$", key) or key in seen:
            raise ValueError(f"invalid or duplicate field key: {key!r}")
        seen.add(key)
        label = str(f.get("label") or key).strip()[:120]
        value = str(f.get("value") or "")[:4000]
        try:
            rows = max(1, min(10, int(f.get("rows") or 2)))
        except (TypeError, ValueError):
            rows = 2
        fields.append({"key": key, "label": label, "rows": rows,
                       "value": value})
    out = {"name": name, "fields": fields}
    if tid:
        out = {"id": tid, **out}
    return out

def _prompt_templates_list():
    _prompt_templates_ensure_seed()
    templates = []
    try:
        names = sorted(os.listdir(PROMPT_TEMPLATE_DIR))
    except OSError:
        names = []
    for fn in names:
        if not fn.endswith(".json") or fn == "selected.json":
            continue
        tid = fn[:-5]
        if not _PROMPT_TEMPLATE_ID_RE.match(tid):
            continue
        try:
            with open(os.path.join(PROMPT_TEMPLATE_DIR, fn),
                      encoding="utf-8") as fh:
                data = json.load(fh)
            templates.append(_clean_prompt_template(data, tid))
        except Exception as exc:
            log_console("PROMPT-TEMPLATE",
                        f"skipping unreadable {fn}: {exc}")
    templates.sort(key=lambda t: (t["id"] != "prompt-template-1",
                                  t["name"].lower()))
    selected = ""
    try:
        with open(os.path.join(PROMPT_TEMPLATE_DIR, "selected.json"),
                  encoding="utf-8") as fh:
            selected = str(json.load(fh).get("selected_id") or "")
    except Exception:
        selected = ""
    if selected not in {t["id"] for t in templates}:
        selected = templates[0]["id"] if templates else ""
    return templates, selected

def _prompt_template_select(tid):
    _prompt_template_write(
        os.path.join(PROMPT_TEMPLATE_DIR, "selected.json"),
        {"selected_id": tid})

class PromptTemplateReq(BaseModel):
    name: str = ""
    fields: list = []

class PromptTemplateSelectReq(BaseModel):
    id: str = ""

@app.get("/api/prompt-templates")
def api_prompt_templates():
    templates, selected = _prompt_templates_list()
    return {"templates": templates, "selected_id": selected,
            "dir": "data/prompt_template"}

@app.post("/api/prompt-templates/select")
def api_prompt_template_select(req: PromptTemplateSelectReq):
    templates, _sel = _prompt_templates_list()
    if req.id not in {t["id"] for t in templates}:
        return JSONResponse(status_code=404, content={
            "error": "That prompt template no longer exists."})
    _prompt_template_select(req.id)
    return {"ok": True, "selected_id": req.id}

@app.post("/api/prompt-templates/restore-default")
def api_prompt_template_restore():
    seed = _prompt_template_path(_PROMPT_TEMPLATE_DEFAULT["id"])
    if not os.path.exists(seed):
        _prompt_template_write(seed, _PROMPT_TEMPLATE_DEFAULT)
    _prompt_template_select(_PROMPT_TEMPLATE_DEFAULT["id"])
    templates, selected = _prompt_templates_list()
    return {"ok": True, "templates": templates,
            "selected_id": selected}

@app.post("/api/prompt-templates")
def api_prompt_template_create(req: PromptTemplateReq):
    try:
        clean = _clean_prompt_template(
            {"name": req.name, "fields": req.fields})
    except ValueError as exc:
        return JSONResponse(status_code=400,
                            content={"error": str(exc)})
    base = re.sub(r"[^a-z0-9]+", "-",
                  clean["name"].lower()).strip("-")[:48] or "template"
    if base[0].isdigit():
        base = "template-" + base
    tid, n = base, 2
    while os.path.exists(_prompt_template_path(tid)):
        tid = f"{base}-{n}"; n += 1
    template = {"id": tid, **clean}
    _prompt_template_write(_prompt_template_path(tid), template)
    _prompt_template_select(tid)
    log_console("PROMPT-TEMPLATE",
                f"created {tid} ({clean['name']}) in data/prompt_template")
    return {"ok": True, "template": template, "selected_id": tid}

@app.put("/api/prompt-templates/{tid}")
def api_prompt_template_update(tid: str, req: PromptTemplateReq):
    path = _prompt_template_path(tid)
    if not path or not os.path.exists(path):
        return JSONResponse(status_code=404, content={
            "error": "That prompt template no longer exists."})
    try:
        template = _clean_prompt_template(
            {"name": req.name, "fields": req.fields}, tid)
    except ValueError as exc:
        return JSONResponse(status_code=400,
                            content={"error": str(exc)})
    _prompt_template_write(path, template)
    log_console("PROMPT-TEMPLATE",
                f"updated {tid} ({template['name']})")
    return {"ok": True, "template": template}

@app.delete("/api/prompt-templates/{tid}")
def api_prompt_template_delete(tid: str):
    path = _prompt_template_path(tid)
    if not path or not os.path.exists(path):
        return JSONResponse(status_code=404, content={
            "error": "That prompt template no longer exists."})
    os.unlink(path)
    templates, selected = _prompt_templates_list()
    if selected:
        _prompt_template_select(selected)
    log_console("PROMPT-TEMPLATE", f"deleted {tid}")
    return {"ok": True, "templates": templates,
            "selected_id": selected}

# --- YouTube Shorts draft upload (Dec 31, Hoang) -------------------------
# After a draft actual video is generated, its bubble offers
# "Upload to YouTube": a form prefilled with the script title and
# description + hashtags, uploaded to Hoang's channel only on
# explicit submit. Scoped to the draft flow -- the Files -> Videos
# upload/rotation section removed Dec 22 stays removed.
#
# Google authentication happens IN the upload form (Dec 31: "when
# upload to Youtube, need to do google authentication first"): the
# form checks sign-in status on open, and if the token is missing /
# expired / revoked it shows a "Sign in with Google" button there --
# Hoang is never sent to another app to sign in (the
# youtube_ai_console app was deleted the same day). Auth files live
# server-side in .agentbench/youtube/ beside the Engine config
# (Docker volume, gitignored, 0600, never shown/logged/committed);
# a leftover youtube_ai_console folder on a populated localhost has
# its real client_secrets.json/token.json migrated there first, then
# the folder is deleted. Nothing uploads before sign-in + channel
# verification + explicit Submit.
YOUTUBE_CHANNEL_ID = "UC31NPJPYJQ4_X7FtQB9aVog"
_YT_SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
              "https://www.googleapis.com/auth/youtube.readonly"]
_YT_UPLOAD_LOCKS = {}
_YT_UPLOAD_LOCKS_GUARD = threading.Lock()
_YT_AUTH_PENDING = {}   # state nonce -> pending OAuth flow (10 min)
_YT_AUTH_LOCK = threading.Lock()
_YT_AUTH_VERIFIED = {"at": 0.0, "channel_id": ""}
# Test seams: callables stubbed in verification (real sign-in/upload
# never run there). _youtube_client_factory returns a YouTube API
# client; _youtube_token_exchange(code, pending, client) returns the
# token endpoint JSON dict.
_youtube_client_factory = None
_youtube_token_exchange = None


class _YoutubeAuthError(RuntimeError):
    """Sign-in missing/expired/revoked: the form must re-auth."""


def _youtube_auth_dir():
    override = (os.environ.get("AGENTBENCH_YOUTUBE_AUTH_DIR") or "").strip()
    if override:
        return override
    return os.path.join(
        os.path.dirname(os.path.abspath(ENGINE_CONFIG_PATH)), "youtube")


def _youtube_legacy_console_dir():
    return os.path.join(APPS_DIR, "youtube_ai_console")


def _youtube_read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _youtube_client_config(data):
    """(kind, config) from a client_secrets.json dict, or (None, {})
    for the seeded placeholder / anything unusable."""
    for kind in ("installed", "web"):
        cfg = (data or {}).get(kind)
        if isinstance(cfg, dict) and str(cfg.get("client_id") or "").strip() \
                and str(cfg.get("client_secret") or "").strip():
            return kind, cfg
    return None, {}


def _youtube_token_is_real(data):
    return bool(str((data or {}).get("refresh_token") or "").strip()
                or str((data or {}).get("token") or "").strip())


def _youtube_write_secret(path, text):
    """Atomic 0600 write for auth files."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _youtube_migrate_auth_and_remove_console():
    """One-way migration + app removal (Dec 31).

    Copies Hoang's real client_secrets.json / token.json out of a
    leftover apps/youtube_ai_console/ into .agentbench/youtube/
    (never overwriting a real file already there), then deletes the
    app folder. If the auth copy fails, the folder is left in place
    and the failure logged -- auth is never destroyed to delete an
    app. Idempotent; cheap when the folder is already gone."""
    legacy = _youtube_legacy_console_dir()
    if not os.path.isdir(legacy):
        return
    with _YT_AUTH_LOCK:
        if not os.path.isdir(legacy):
            return
        try:
            auth_dir = _youtube_auth_dir()
            migrated = []
            for name, is_real in (
                    ("client_secrets.json",
                     lambda d: _youtube_client_config(d)[0] is not None),
                    ("token.json", _youtube_token_is_real)):
                src = os.path.join(legacy, name)
                dst = os.path.join(auth_dir, name)
                if not os.path.isfile(src):
                    continue
                if is_real(_youtube_read_json(dst)):
                    continue  # newer auth already migrated/signed in
                if not is_real(_youtube_read_json(src)):
                    continue  # seeded placeholder: nothing to keep
                with open(src, encoding="utf-8") as f:
                    _youtube_write_secret(dst, f.read())
                migrated.append(name)
            try:
                app_stop("youtube_ai_console")
            except Exception:
                pass
            shutil.rmtree(legacy)
            _YT_AUTH_VERIFIED.update(at=0.0, channel_id="")
            log_console(
                "YOUTUBE",
                "Removed apps/youtube_ai_console (Hoang, Dec 31); "
                "Google auth migrated to .agentbench/youtube/: "
                + (", ".join(migrated) if migrated
                   else "no real auth files found"))
        except Exception as e:
            log_console(
                "YOUTUBE",
                "youtube_ai_console removal deferred (auth migration "
                f"failed, folder kept): {_redact_secrets(str(e))[:200]}")


def _youtube_hashtags(text):
    seen, out = set(), []
    for tag in re.findall(r"#[\w]+", text or "", flags=re.UNICODE):
        low = tag.lower()
        if low not in seen:
            seen.add(low)
            out.append(tag)
    return out


def _youtube_prefill(video_path):
    """Title/description/hashtags prefill for a generated draft clip,
    from its stored script metadata (falling back to the Title: line
    in the draft prompt for clips generated before metadata rode
    along). Hashtags are auto-filled into the description."""
    meta = _video_meta_record(video_path)
    draft = _clean_youtube_draft(meta.get("youtube_draft"))
    prompt = meta.get("prompt") or ""
    title = draft.get("title") or ""
    if not title:
        m = re.search(r"(?m)^Title:\s*(.+)$", prompt)
        title = m.group(1).strip() if m else ""
    if not title:
        title = os.path.splitext(os.path.basename(video_path or ""))[0]
    description = draft.get("description") or draft.get("hook") or ""
    tags = _youtube_hashtags(description)
    keyword = re.sub(r"[^\w]", "", draft.get("keyword") or "",
                     flags=re.UNICODE)
    for extra in (("#" + keyword) if keyword else "",
                  "#AvatarsDebate" if "avatars debate" in title.lower()
                  else "", "#Shorts"):
        if extra and extra.lower() not in {t.lower() for t in tags}:
            tags.append(extra)
    if tags:
        missing = [t for t in tags
                   if t.lower() not in description.lower()]
        if missing:
            description = (description.rstrip() + "\n\n" +
                           " ".join(missing)).strip()
    return {"title": title[:100], "description": description[:5000],
            "hashtags": tags, "keyword": draft.get("keyword") or "",
            "topic": draft.get("topic") or "",
            "source": draft.get("source") or "",
            "youtube_upload": meta.get("youtube_upload") or {}}


def _youtube_creds_state():
    """Setup state only -- never credential values."""
    _youtube_migrate_auth_and_remove_console()
    try:
        import googleapiclient.discovery  # noqa: F401
        import google.oauth2.credentials  # noqa: F401
    except Exception:
        return "libs_missing"
    folder = _youtube_auth_dir()
    kind, _cfg = _youtube_client_config(_youtube_read_json(
        os.path.join(folder, "client_secrets.json")))
    if kind is None:
        return "missing_client_secrets"
    token_path = os.path.join(folder, "token.json")
    if not os.path.isfile(token_path):
        return "missing_token"
    data = _youtube_read_json(token_path)
    if not _youtube_token_is_real(data):
        return "missing_token"
    if not set(_YT_SCOPES) <= set(data.get("scopes") or []):
        return "token_missing_scopes"
    return "ready"


def _youtube_creds_from_token_data(data):
    from google.oauth2.credentials import Credentials
    expiry = None
    raw_expiry = str((data or {}).get("expiry") or "").strip()
    if raw_expiry:
        try:
            expiry = datetime.fromisoformat(
                raw_expiry.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            expiry = None
    return Credentials(
        token=data.get("token"), refresh_token=data.get("refresh_token"),
        token_uri=data.get("token_uri")
        or "https://oauth2.googleapis.com/token",
        client_id=data.get("client_id"),
        client_secret=data.get("client_secret"),
        scopes=list(data.get("scopes") or _YT_SCOPES), expiry=expiry)


def _youtube_client(creds=None):
    if _youtube_client_factory is not None:
        return _youtube_client_factory()
    from google.auth.transport.requests import Request as _GRequest
    from googleapiclient.discovery import build
    if creds is None:
        token_path = os.path.join(_youtube_auth_dir(), "token.json")
        creds = _youtube_creds_from_token_data(
            _youtube_read_json(token_path))
        if not creds.valid:
            if creds.expired and creds.refresh_token:
                try:
                    creds.refresh(_GRequest())
                except Exception as e:
                    raise _YoutubeAuthError(
                        "Google refused to refresh the YouTube "
                        "sign-in (the token may have been revoked or "
                        "expired). Press 🔐 Sign in with Google in "
                        "this form, then submit again. Nothing was "
                        "uploaded.") from e
                _youtube_write_secret(token_path, creds.to_json())
            else:
                raise _YoutubeAuthError(
                    "YouTube sign-in has expired. Press 🔐 Sign in "
                    "with Google in this form, choosing your "
                    "channel. Nothing was uploaded.")
    return build("youtube", "v3", credentials=creds)


def _youtube_my_channel_ids(client):
    return [c.get("id") for c in client.channels().list(
        part="id", mine=True).execute().get("items", [])]


def _youtube_auth_status():
    """Real sign-in check for the form: refresh + channel verify.

    Returns a plain state the form renders; never credential values.
    A verified channel is cached 5 minutes so reopening the form
    does not burn quota; sign-in/upload failure clears the cache."""
    state = _youtube_creds_state()
    base = {"channel_id": YOUTUBE_CHANNEL_ID, "creds_state": state}
    if state == "missing_client_secrets":
        return {**base, "state": "missing_client_secrets",
                "signed_in": False,
                "message": "Google sign-in needs your OAuth client "
                           "file first: upload client_secrets.json "
                           "below (Google Cloud Console → YouTube "
                           "Data API v3 → Credentials → OAuth "
                           "client ID → Desktop app → download "
                           "JSON), then press 🔐 Sign in with "
                           "Google."}
    if state == "libs_missing":
        return {**base, "state": "libs_missing", "signed_in": False,
                "message": "YouTube upload libraries are not in "
                           "this image yet — pull and recreate so "
                           "requirements install."}
    if state != "ready" and _youtube_client_factory is None:
        return {**base, "state": "needs_signin", "signed_in": False,
                "message": "Not signed in to YouTube yet. Press "
                           "🔐 Sign in with Google and choose your "
                           "channel — your filled form stays as-is."}
    if _youtube_client_factory is None and \
            _YT_AUTH_VERIFIED["channel_id"] == YOUTUBE_CHANNEL_ID and \
            time.time() - _YT_AUTH_VERIFIED["at"] < 300:
        return {**base, "state": "signed_in", "signed_in": True,
                "message": f"✅ Signed in — channel "
                           f"{YOUTUBE_CHANNEL_ID} verified."}
    try:
        mine = _youtube_my_channel_ids(_youtube_client())
    except _YoutubeAuthError as e:
        _YT_AUTH_VERIFIED.update(at=0.0, channel_id="")
        return {**base, "state": "needs_signin", "signed_in": False,
                "message": str(e)}
    except Exception as e:
        log_console("YOUTUBE", _redact_secrets(
            f"Sign-in status check failed: {e}"))
        return {**base, "state": "error", "signed_in": False,
                "message": "Could not check the YouTube sign-in: "
                           + _redact_secrets(str(e))[:200]
                           + " — press 🔐 Sign in with Google to "
                             "sign in again."}
    if YOUTUBE_CHANNEL_ID not in mine:
        _YT_AUTH_VERIFIED.update(at=0.0, channel_id="")
        return {**base, "state": "channel_mismatch",
                "signed_in": False,
                "message": "The signed-in Google account is not on "
                           f"channel {YOUTUBE_CHANNEL_ID}. Press "
                           "🔐 Sign in with Google again, choosing "
                           "that channel. Nothing was uploaded."}
    _YT_AUTH_VERIFIED.update(at=time.time(),
                             channel_id=YOUTUBE_CHANNEL_ID)
    return {**base, "state": "signed_in", "signed_in": True,
            "message": f"✅ Signed in — channel "
                       f"{YOUTUBE_CHANNEL_ID} verified."}


def _youtube_oauth_start(request):
    """Begin in-form Google sign-in: state nonce + PKCE, auth URL
    for a new tab so the filled upload form is preserved.

    Redirect: a Desktop-app OAuth client accepts any loopback port,
    so Google returns to this origin's root (/?code&state), which
    the index route hands to the callback. A Web-app client must
    have <origin>/api/youtube/oauth/callback registered as an
    authorized redirect URI. Either way the form also offers a
    paste-back field for the redirect URL/code."""
    import secrets as _secrets
    import hashlib as _hashlib
    from urllib.parse import urlencode as _urlencode
    _youtube_migrate_auth_and_remove_console()
    kind, cfg = _youtube_client_config(_youtube_read_json(
        os.path.join(_youtube_auth_dir(), "client_secrets.json")))
    if kind is None:
        return None, _youtube_auth_status()
    origin = str(request.base_url).rstrip("/")
    # Pin loopback origins to the canonical localhost:8000: if the
    # form was opened through another local port/proxy (Hoang's
    # sign-in landed on localhost:8765, where nothing handled the
    # code), Google must still return to Agent Bench on 8000. A
    # Desktop-app client accepts any loopback port, so this is
    # always valid for it; a Web-app client registers the 8000
    # callback. Non-loopback (hosted) origins keep their own.
    from urllib.parse import urlparse as _urlparse
    if (_urlparse(origin).hostname or "") in (
            "localhost", "127.0.0.1", "::1"):
        origin = "http://localhost:8000"
    redirect_uri = origin + ("/" if kind == "installed"
                             else "/api/youtube/oauth/callback")
    verifier = _secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        _hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()
    state = _secrets.token_urlsafe(32)
    now = time.time()
    with _YT_AUTH_LOCK:
        for old in [s for s, p in _YT_AUTH_PENDING.items()
                    if now - p["created"] > 600]:
            _YT_AUTH_PENDING.pop(old, None)
        _YT_AUTH_PENDING[state] = {
            "verifier": verifier, "redirect_uri": redirect_uri,
            "created": now}
    params = {
        "client_id": cfg["client_id"], "redirect_uri": redirect_uri,
        "response_type": "code", "scope": " ".join(_YT_SCOPES),
        "access_type": "offline", "prompt": "consent",
        "include_granted_scopes": "true", "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256"}
    auth_uri = cfg.get("auth_uri") \
        or "https://accounts.google.com/o/oauth2/auth"
    return {"auth_url": auth_uri + "?" + _urlencode(params),
            "state": state, "redirect_uri": redirect_uri,
            "client_type": kind,
            "message": "Google sign-in opened in a new tab — choose "
                       f"channel {YOUTUBE_CHANNEL_ID}. Google "
                       f"returns to {redirect_uri}. If the tab "
                       "instead lands on another port or a page "
                       "that does not load, copy the full URL "
                       "from its address bar and paste it into "
                       "the paste-back field below right away — "
                       "the code expires within minutes and works "
                       "only once. This form keeps your "
                       "title/description/hashtags and enables "
                       "Upload once sign-in verifies."}, None


def _youtube_exchange_code(code, pending, cfg):
    if _youtube_token_exchange is not None:
        return _youtube_token_exchange(code, pending, cfg)
    import urllib.parse as _up
    import urllib.request as _ur
    body = _up.urlencode({
        "code": code, "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"],
        "redirect_uri": pending["redirect_uri"],
        "grant_type": "authorization_code",
        "code_verifier": pending["verifier"]}).encode()
    req = _ur.Request(
        cfg.get("token_uri") or "https://oauth2.googleapis.com/token",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    with _ur.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _youtube_oauth_finish(code, state):
    """Exchange + channel-verify + only then store token.json.

    A wrong-channel sign-in writes nothing (the previous token is
    untouched) and uploads nothing."""
    with _YT_AUTH_LOCK:
        pending = _YT_AUTH_PENDING.pop(state or "", None)
    if not pending or time.time() - pending["created"] > 600:
        return {"ok": False, "state": "needs_signin",
                "message": "That sign-in link expired or was "
                           "already used. Press 🔐 Sign in with "
                           "Google in the upload form again."}
    if not (code or "").strip():
        return {"ok": False, "state": "needs_signin",
                "message": "Google returned no sign-in code. "
                           "Press 🔐 Sign in with Google again."}
    kind, cfg = _youtube_client_config(_youtube_read_json(
        os.path.join(_youtube_auth_dir(), "client_secrets.json")))
    if kind is None:
        return {"ok": False, "state": "missing_client_secrets",
                "message": "client_secrets.json is missing — "
                           "upload it in the form first."}
    try:
        tok = _youtube_exchange_code(code.strip(), pending, cfg)
    except Exception as e:
        log_console("YOUTUBE", _redact_secrets(
            f"OAuth code exchange failed: {e}"))
        return {"ok": False, "state": "needs_signin",
                "message": "Google sign-in could not be completed "
                           f"({_redact_secrets(str(e))[:160]}). "
                           "Press 🔐 Sign in with Google again."}
    if not tok.get("access_token"):
        return {"ok": False, "state": "needs_signin",
                "message": "Google returned no access token. "
                           "Press 🔐 Sign in with Google again."}
    scopes = str(tok.get("scope") or "").split() or list(_YT_SCOPES)
    expiry = ""
    if tok.get("expires_in"):
        expiry = datetime.utcfromtimestamp(
            time.time() + int(tok["expires_in"])).isoformat() + "Z"
    data = {"token": tok["access_token"],
            "refresh_token": tok.get("refresh_token") or "",
            "token_uri": cfg.get("token_uri")
            or "https://oauth2.googleapis.com/token",
            "client_id": cfg["client_id"],
            "client_secret": cfg["client_secret"],
            "scopes": scopes, "expiry": expiry}
    if not data["refresh_token"]:
        # Re-consent without a new refresh token: keep the old one
        # if it belongs to the same client.
        old = _youtube_read_json(
            os.path.join(_youtube_auth_dir(), "token.json"))
        if old.get("client_id") == cfg["client_id"]:
            data["refresh_token"] = old.get("refresh_token") or ""
    try:
        creds = _youtube_creds_from_token_data(data)
        mine = _youtube_my_channel_ids(_youtube_client(creds))
    except Exception as e:
        log_console("YOUTUBE", _redact_secrets(
            f"Channel verify after sign-in failed: {e}"))
        return {"ok": False, "state": "error",
                "message": "Signed in, but the channel could not "
                           "be verified: "
                           + _redact_secrets(str(e))[:160]
                           + " Nothing was saved or uploaded."}
    if YOUTUBE_CHANNEL_ID not in mine:
        log_console("YOUTUBE",
                    "Sign-in refused: account is not on channel "
                    f"{YOUTUBE_CHANNEL_ID} (mine: {mine}); token "
                    "not saved.")
        return {"ok": False, "state": "channel_mismatch",
                "message": "That Google account is not on channel "
                           f"{YOUTUBE_CHANNEL_ID}, so the sign-in "
                           "was not saved. Press 🔐 Sign in with "
                           "Google again, choosing that channel."}
    _youtube_write_secret(
        os.path.join(_youtube_auth_dir(), "token.json"),
        json.dumps(data))
    _YT_AUTH_VERIFIED.update(at=time.time(),
                             channel_id=YOUTUBE_CHANNEL_ID)
    log_console("YOUTUBE",
                f"Google sign-in completed in upload form; channel "
                f"{YOUTUBE_CHANNEL_ID} verified.")
    return {"ok": True, "state": "signed_in",
            "message": f"✅ Signed in — channel "
                       f"{YOUTUBE_CHANNEL_ID} verified."}


def _youtube_oauth_callback_page(result):
    ok = bool(result.get("ok"))
    title = "✅ Signed in to YouTube" if ok else "⚠️ YouTube sign-in"
    msg = html.escape(str(result.get("message") or ""))
    return ("<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>{title}</title></head>"
            "<body style='font-family:system-ui;padding:2rem'>"
            f"<h2>{title}</h2><p>{msg}</p>"
            "<p>Close this tab and return to the upload form — "
            "your filled title/description/hashtags are still "
            "there.</p>"
            "<script>setTimeout(function(){try{window.close()}"
            "catch(e){}},4000)</script></body></html>")


def _youtube_resolve_actual_video(path):
    """Resolve an upload target to the ACTUAL generated video file.

    Hoang's screenshot showed the form trying to upload
    video-preview-255.webp -- the preview still, not the clip.
    A preview image path resolves through clip meta sidecars
    (meta.preview_path) to that clip's video file; a video file
    under data/videos passes through. Returns (rel, full) or
    (None, plain_error)."""
    raw = (path or "").strip().replace("\\", "/")
    full = resolve_existing(raw)
    if full and os.path.isfile(full):
        rel = rel_of(full).replace("\\", "/")
        if rel.startswith("data/videos/") and \
                rel.lower().endswith((".mp4", ".webm", ".mov", ".m4v")):
            return rel, full
    # Preview still (or any non-video path): find the clip whose
    # meta names this preview, newest first.
    videos_dir = safe_path("data/videos")
    candidates = []
    if os.path.isdir(videos_dir):
        for root, _dirs, files in os.walk(videos_dir):
            for name in files:
                if not name.endswith(".meta.json"):
                    continue
                meta_path = os.path.join(root, name)
                meta = _youtube_read_json(meta_path)
                if str(meta.get("preview_path") or "").replace(
                        "\\", "/") != raw:
                    continue
                video_rel = str(meta.get("video_path") or "").replace(
                    "\\", "/")
                video_full = resolve_existing(video_rel) \
                    if video_rel else None
                if not video_full or not os.path.isfile(video_full):
                    video_full = meta_path[:-len(".meta.json")]
                    video_rel = rel_of(video_full).replace("\\", "/")
                if os.path.isfile(video_full) and \
                        video_rel.startswith("data/videos/"):
                    candidates.append(
                        (os.path.getmtime(video_full),
                         video_rel, video_full))
    if candidates:
        candidates.sort(reverse=True)
        return candidates[0][1], candidates[0][2]
    return None, ("That is the preview image, not the generated "
                  "video, and no finished clip was found for it. "
                  "Generate the actual video first (View actual "
                  "video), then upload from its player. Nothing "
                  "was uploaded.")


def _youtube_ensure_mp4(rel, full):
    """Explicit actual-MP4 conversion step before upload (Hoang),
    via the registered mp4_converter tool
    (apps/media_studio/tools/mp4_converter.py).

    Every draft source (webp-resolved clip/webm/mov/mp4, H.264 or
    not) converts beside the original -- original unchanged -- to
    <stem>-youtube.mp4: H.264 + yuv420p + AAC + faststart,
    ffprobe/container verified so a renamed file cannot pass.
    Only that converted MP4 uploads. Returns (rel, full) or
    (None, plain_error); conversion failure = no upload attempt.
    A source that is already a compliant MP4 is shown as the
    converted/verified file itself (no needless re-encode)."""
    if _mp4_is_compliant(full):
        return rel, full
    tool_path = package_tool_path("mp4_converter")
    if not tool_path:
        return None, ("mp4_converter tool is missing "
                      "(apps/media_studio/tools/mp4_converter.py), "
                      "so the draft cannot be converted to an "
                      "actual MP4. Nothing was uploaded.")
    # cwd must exist or subprocess dies with a generic
    # FileNotFoundError that hides the real conversion cause.
    run_cwd = IMAGES_DIR if os.path.isdir(IMAGES_DIR) \
        else WORKSPACE_DIR
    try:
        r = subprocess.run(
            [sys.executable, "-c", TOOL_RUNNER, tool_path,
             json.dumps({"path": rel})],
            cwd=run_cwd, env=sandbox_env(), capture_output=True,
            text=True, timeout=660)
    except subprocess.TimeoutExpired:
        detail = ("mp4_converter tool timed out after 660s "
                  f"converting {rel}; no converted file was "
                  "saved. Check Console, then press Convert "
                  "again.")
        log_console("YOUTUBE", detail)
        return None, detail + " Nothing was uploaded."
    except Exception as e:
        detail = _redact_secrets(
            f"mp4_converter tool could not start for {rel}: "
            f"{type(e).__name__}: {e}")
        log_console("YOUTUBE", detail)
        return None, detail + " Nothing was uploaded."
    try:
        out = json.loads((r.stdout or "").strip().splitlines()[-1]) \
            if (r.stdout or "").strip() else {}
        if not isinstance(out, dict):
            out = {}
    except Exception:
        out = {}
    if r.returncode != 0 or not out.get("ok"):
        # Exact cause, never generic: tool error + ffmpeg exit
        # code + stderr tail + source facts, form and Console.
        detail = _redact_secrets(str(out.get("error") or "").strip())
        if not detail:
            detail = _redact_secrets(
                "mp4_converter returned no result "
                f"(tool exit {r.returncode}) for {rel}: "
                + ((r.stderr or "").strip()[-1200:]
                   or (r.stdout or "").strip()[-600:]
                   or "no output"))
        extras = []
        if out.get("exit_code") is not None:
            extras.append(f"ffmpeg exit {out['exit_code']}")
        src_facts = out.get("source") or {}
        if isinstance(src_facts, dict) and src_facts.get("name"):
            extras.append(
                "source {name} {w}x{h} {v}/{a}".format(
                    name=src_facts.get("name"),
                    w=src_facts.get("width"),
                    h=src_facts.get("height"),
                    v=src_facts.get("video_codec"),
                    a=src_facts.get("audio_codec")))
        stderr_tail = _redact_secrets(
            str(out.get("stderr_tail") or "").strip())
        log_console("YOUTUBE",
                    f"mp4_converter failed for {rel}: {detail}"
                    + (f" [{'; '.join(extras)}]" if extras else "")
                    + (f"\nffmpeg stderr tail:\n{stderr_tail}"
                       if stderr_tail else ""))
        message = ("Could not convert the draft to an actual "
                   f"MP4. Cause: {detail}")
        if extras:
            message += " (" + "; ".join(extras) + ")"
        if stderr_tail and stderr_tail not in detail:
            message += f"\nffmpeg: {stderr_tail[-600:]}"
        return None, message + "\nNothing was uploaded."
    dest_rel = str(out.get("path") or "").replace("\\", "/")
    dest = resolve_existing(dest_rel)
    if not dest or not _mp4_is_compliant(dest):
        codecs = _ffprobe_codecs(dest) if dest else {}
        detail = (f"Converted file {dest_rel or '(no path)'} did "
                  "not pass actual-MP4 verification "
                  "(H.264/yuv420p/AAC/faststart): probed "
                  f"video={codecs.get('video')!r} "
                  f"pix_fmt={codecs.get('pix_fmt')!r} "
                  f"audio={codecs.get('audio')!r}, "
                  f"exists={bool(dest and os.path.isfile(dest))}.")
        log_console("YOUTUBE", detail)
        return None, detail + " Nothing was uploaded."
    log_console("YOUTUBE",
                f"mp4_converter: {rel} -> {dest_rel} "
                f"({out.get('size')} bytes) for upload")
    return dest_rel, dest


def _youtube_api_error(e):
    """Real YouTube API error reason (HttpError content JSON:
    error.message + errors[].reason), redacted, for form+Console
    instead of a generic refusal."""
    detail = ""
    content = getattr(e, "content", None)
    if content:
        try:
            if isinstance(content, bytes):
                content = content.decode("utf-8", "replace")
            err = (json.loads(content) or {}).get("error") or {}
            reasons = [str(x.get("reason") or "")
                       for x in err.get("errors") or []
                       if isinstance(x, dict) and x.get("reason")]
            detail = str(err.get("message") or "")
            if reasons:
                detail = (detail + " (" + ", ".join(reasons) + ")"
                          ).strip()
            if err.get("code"):
                detail = f"HTTP {err['code']}: {detail}".strip()
        except Exception:
            detail = ""
    if not detail:
        detail = str(e)
    return _redact_secrets(detail)[:400]


def _youtube_insert(client, full_path, body):
    """Resumable upload; returns the inserted video resource.
    Stub clients in verification expose videos().insert().execute()
    and receive media_body as the file path string."""
    if _youtube_client_factory is not None:
        return client.videos().insert(
            part="snippet,status", body=body,
            media_body=full_path).execute()
    from googleapiclient.http import MediaFileUpload
    media = MediaFileUpload(full_path, mimetype="video/mp4",
                            chunksize=8 * 1024 * 1024, resumable=True)
    request = client.videos().insert(part="snippet,status", body=body,
                                     media_body=media)
    response = None
    while response is None:
        _status, response = request.next_chunk()
    return response


def _youtube_converted_info(rel, full, source_rel=""):
    """Converted-file facts the form shows BEFORE upload (Hoang:
    show converter file before upload): player/download paths,
    filename, size, duration, resolution and codecs, all probed
    from the exact file that will upload."""
    dims = _ffprobe_dimensions(full) or {}
    codecs = _ffprobe_codecs(full)
    return {"status": "converted",
            "source_path": source_rel or rel,
            "video_path": rel,
            "converted_path": rel,
            "video_name": os.path.basename(rel),
            "size": os.path.getsize(full),
            "duration": _ffprobe_duration(full),
            "width": dims.get("width"),
            "height": dims.get("height"),
            "video_codec": codecs.get("video"),
            "audio_codec": codecs.get("audio"),
            "pix_fmt": codecs.get("pix_fmt"),
            "verified_mp4": _mp4_is_compliant(full),
            "already_compliant": rel == (source_rel or rel),
            "preview_url": "/api/preview/" + rel,
            "download_url": "/api/download/" + rel,
            "message": "✅ Converted MP4 ready — check it below, "
                       "then press ⬆ Upload to YouTube. "
                       "Nothing has uploaded yet."}


class YoutubeUploadReq(BaseModel):
    video_path: str
    # Two-step flow: the exact converted file shown in the form.
    converted_path: str = ""
    source_path: str = ""
    title: str = ""
    description: str = ""
    privacy: str = "private"  # private | unlisted | public
    category_id: str = "28"
    tags: list = []
    made_for_kids: bool = False
    confirm_duplicate: bool = False


@app.get("/api/youtube/upload-info")
def api_youtube_upload_info(video_path: str = ""):
    # Resolve preview still -> actual clip; the form always shows
    # and uploads the generated video file, never the preview.
    rel, full_or_err = _youtube_resolve_actual_video(video_path)
    if rel is None:
        return JSONResponse({"error": full_or_err}, status_code=400)
    full = full_or_err
    prefill = _youtube_prefill(rel)
    # Show an already-converted verified MP4 immediately on
    # form open (Hoang: conversion started, no file shown --
    # reopening must surface the finished file).
    converted = None
    if _mp4_is_compliant(full):
        converted = _youtube_converted_info(rel, full, rel)
    else:
        cand_rel = os.path.splitext(rel)[0] + "-youtube.mp4"
        cand = resolve_existing(cand_rel)
        if cand and os.path.isfile(cand) and \
                os.path.getmtime(cand) >= os.path.getmtime(full) and \
                _mp4_is_compliant(cand):
            converted = _youtube_converted_info(cand_rel, cand, rel)
    return {"channel_id": YOUTUBE_CHANNEL_ID,
            "converted": converted,
            "video_path": rel,
            "video_name": os.path.basename(rel),
            "creds_state": _youtube_creds_state(),
            **prefill}


class YoutubeConvertReq(BaseModel):
    video_path: str = ""


@app.post("/api/youtube/convert")
def api_youtube_convert(req: YoutubeConvertReq):
    """Step 1 of the two-step upload (owner-gated): resolves
    preview still -> actual clip, runs the mp4_converter tool
    (or verifies an already-compliant MP4), and returns the
    converted file's player/download/info so the form SHOWS it
    before upload. Nothing uploads here."""
    rel, full_or_err = _youtube_resolve_actual_video(req.video_path)
    if rel is None:
        return JSONResponse({"error": full_or_err}, status_code=400)
    conv_rel, conv_or_err = _youtube_ensure_mp4(rel, full_or_err)
    if conv_rel is None:
        return JSONResponse({"error": conv_or_err}, status_code=400)
    return _youtube_converted_info(conv_rel, conv_or_err, rel)


@app.get("/api/youtube/auth-status")
def api_youtube_auth_status():
    """In-form Google sign-in status (owner-gated): real refresh +
    channel verification, plain state for the upload form."""
    return _youtube_auth_status()


@app.post("/api/youtube/auth/start")
def api_youtube_auth_start(request: _Request):
    """Begin in-form Google sign-in (owner-gated). Returns the auth
    URL to open in a new tab; the filled form is preserved."""
    started, status = _youtube_oauth_start(request)
    if started is None:
        return JSONResponse(
            {"error": status["message"], **status}, status_code=409)
    return started


class YoutubeAuthCompleteReq(BaseModel):
    code_or_url: str = ""
    state: str = ""


@app.post("/api/youtube/auth/complete")
def api_youtube_auth_complete(req: YoutubeAuthCompleteReq):
    """Paste-back completion (owner-gated): Hoang pastes the full
    redirect URL (or just the code) when Google's redirect cannot
    reach this server. State nonce still required and single-use."""
    from urllib.parse import urlparse as _urlparse, parse_qs as _parse_qs
    raw = (req.code_or_url or "").strip()
    code, state = raw, (req.state or "").strip()
    if "://" in raw or "code=" in raw:
        qs = _parse_qs(_urlparse(raw).query or raw.split("?", 1)[-1])
        code = (qs.get("code") or [""])[0]
        state = state or (qs.get("state") or [""])[0]
    result = _youtube_oauth_finish(code, state)
    return JSONResponse(result, status_code=200 if result["ok"] else 409)


@app.get("/api/youtube/oauth/callback")
def api_youtube_oauth_callback(code: str = "", state: str = "",
                               error: str = ""):
    """Google redirect target for a Web-app OAuth client (register
    <origin>/api/youtube/oauth/callback). Not owner-header gated --
    the browser arrives from Google -- but the single-use state
    nonce was minted by the owner-gated start endpoint."""
    from fastapi.responses import HTMLResponse as _HTMLResponse
    if error:
        result = {"ok": False, "state": "needs_signin",
                  "message": f"Google sign-in was not completed "
                             f"({error}). Press 🔐 Sign in with "
                             "Google in the upload form again."}
    else:
        result = _youtube_oauth_finish(code, state)
    return _HTMLResponse(_youtube_oauth_callback_page(result),
                         headers={"Cache-Control": "no-store"})


class YoutubeClientSecretsReq(BaseModel):
    content: str = ""


@app.post("/api/youtube/client-secrets")
def api_youtube_client_secrets(req: YoutubeClientSecretsReq):
    """Save Hoang's OAuth client file from the upload form
    (owner-gated, 0600, never echoed/logged)."""
    _youtube_migrate_auth_and_remove_console()
    try:
        data = json.loads(req.content or "")
    except Exception:
        return JSONResponse(
            {"error": "That file is not valid JSON. Download the "
                      "OAuth client JSON from Google Cloud Console "
                      "and upload it unchanged."}, status_code=400)
    kind, _cfg = _youtube_client_config(data)
    if kind is None:
        return JSONResponse(
            {"error": "That JSON has no OAuth client_id/"
                      "client_secret. In Google Cloud Console: "
                      "enable YouTube Data API v3 → Credentials → "
                      "Create OAuth client ID → Desktop app → "
                      "download JSON, then upload that file."},
            status_code=400)
    _youtube_write_secret(
        os.path.join(_youtube_auth_dir(), "client_secrets.json"),
        json.dumps(data))
    _YT_AUTH_VERIFIED.update(at=0.0, channel_id="")
    log_console("YOUTUBE",
                f"OAuth client file saved from upload form "
                f"({kind} client).")
    return {"status": "saved", "client_type": kind,
            "message": "✅ client_secrets.json saved. Now press "
                       "🔐 Sign in with Google."}


@app.post("/api/youtube/upload")
def api_youtube_upload(req: YoutubeUploadReq):
    """Upload ONE generated draft MP4 to Hoang's channel, only on
    explicit form submit. Owner-gated (middleware). Verifies the
    signed-in account is on the target channel before uploading."""
    # Step 2 only: upload exactly the converted MP4 the form
    # showed in step 1. No converted file shown -> convert first;
    # never silently convert-and-upload in one press, and never
    # upload the preview image or a non-MP4.
    shown = (req.converted_path or "").strip().replace("\\", "/")
    if not shown:
        return JSONResponse(
            {"error": "Convert to MP4 first (step 1) and check "
                      "the converted file shown, then press "
                      "⬆ Upload to YouTube. Nothing was uploaded.",
             "needs_convert": True}, status_code=409)
    rel, full_or_err = _youtube_resolve_actual_video(shown)
    if rel is None:
        return JSONResponse({"error": full_or_err}, status_code=400)
    full = full_or_err
    if rel != shown or not _mp4_is_compliant(full):
        return JSONResponse(
            {"error": "The shown converted file is not a verified "
                      "actual MP4 (H.264/yuv420p/AAC/faststart). "
                      "Press Convert to MP4 again. Nothing was "
                      "uploaded.", "needs_convert": True},
            status_code=409)
    # Source clip carries the upload record / duplicate guard.
    orig_rel, orig_full = rel, full
    if (req.source_path or "").strip():
        s_rel, s_full = _youtube_resolve_actual_video(
            req.source_path)
        if s_rel is not None:
            orig_rel, orig_full = s_rel, s_full
    size = os.path.getsize(full)
    if size <= 0:
        return JSONResponse({"error": "Draft video file is empty."},
                            status_code=400)
    title = (req.title or "").strip()
    description = (req.description or "").strip()
    if not title or len(title) > 100:
        return JSONResponse(
            {"error": "Title is required (max 100 characters)."},
            status_code=400)
    if len(description) > 5000:
        return JSONResponse(
            {"error": "Description is too long (max 5000 characters)."},
            status_code=400)
    if "<" in title or ">" in title:
        return JSONResponse(
            {"error": "Title cannot contain < or > (YouTube rule)."},
            status_code=400)
    privacy = (req.privacy or "private").strip().lower()
    if privacy not in ("private", "unlisted", "public"):
        return JSONResponse({"error": "Privacy must be private, "
                                      "unlisted or public."},
                            status_code=400)
    category_id = str(req.category_id or "28").strip()
    if not category_id.isdigit():
        return JSONResponse({"error": "Category must be a YouTube "
                                      "category id."}, status_code=400)
    tags = [str(t).strip().lstrip("#")[:100] for t in (req.tags or [])
            if str(t).strip()][:30]
    state = _youtube_creds_state()
    if state != "ready" and _youtube_client_factory is None:
        msgs = {
            "libs_missing": "YouTube upload libraries are not in this "
                            "image yet -- pull and recreate so "
                            "requirements install.",
            "missing_client_secrets": "Google sign-in needs your "
                "OAuth client file first: upload "
                "client_secrets.json in this form, then press "
                "🔐 Sign in with Google. Nothing was uploaded.",
            "missing_token": "Not signed in to YouTube yet. Press "
                "🔐 Sign in with Google in this form, choosing "
                "your channel. Nothing was uploaded.",
            "token_missing_scopes": "The saved YouTube sign-in "
                "lacks upload permission. Press 🔐 Sign in with "
                "Google in this form, approving upload access. "
                "Nothing was uploaded.",
        }
        return JSONResponse({"error": msgs.get(state, state),
                             "creds_state": state,
                             "needs_signin": True}, status_code=409)
    with _YT_UPLOAD_LOCKS_GUARD:
        lock = _YT_UPLOAD_LOCKS.setdefault(orig_rel, threading.Lock())
    if not lock.acquire(blocking=False):
        return JSONResponse(
            {"error": "An upload of this draft is already running."},
            status_code=409)
    try:
        meta = _video_meta_record(orig_rel) or _video_meta_record(rel)
        existing = meta.get("youtube_upload") or {}
        if existing.get("video_id") and not req.confirm_duplicate:
            return JSONResponse(
                {"error": "This draft was already uploaded: " +
                          str(existing.get("url") or
                              existing.get("video_id")),
                 "youtube_upload": existing,
                 "already_uploaded": True}, status_code=409)
        try:
            client = _youtube_client()
            mine = _youtube_my_channel_ids(client)
        except _YoutubeAuthError as e:
            _YT_AUTH_VERIFIED.update(at=0.0, channel_id="")
            return JSONResponse(
                {"error": str(e), "needs_signin": True},
                status_code=401)
        except Exception as e:
            detail = _youtube_api_error(e)
            log_console("YOUTUBE",
                        f"Upload sign-in/channel check failed: {detail}")
            return JSONResponse(
                {"error": "YouTube sign-in/channel check failed: " +
                          detail},
                status_code=502)
        if YOUTUBE_CHANNEL_ID not in mine:
            log_console("YOUTUBE",
                        "Upload refused: signed-in account is not on "
                        f"channel {YOUTUBE_CHANNEL_ID} "
                        f"(mine: {mine}).")
            return JSONResponse(
                {"error": "The signed-in Google account is not on "
                          f"channel {YOUTUBE_CHANNEL_ID}. Press "
                          "🔐 Sign in with Google in this form "
                          "again, choosing that channel. Nothing "
                          "was uploaded.",
                 "channel_mismatch": True,
                 "needs_signin": True}, status_code=403)
        body = {"snippet": {"title": title,
                            "description": description,
                            "categoryId": category_id,
                            "tags": tags},
                "status": {"privacyStatus": privacy,
                           "selfDeclaredMadeForKids":
                               bool(req.made_for_kids)}}
        try:
            res = _youtube_insert(client, full, body)
        except Exception as e:
            # Real API reason in form + Console, never a generic
            # "refused to start the upload".
            detail = _youtube_api_error(e)
            log_console("YOUTUBE",
                        f"Upload failed for {rel}: {detail}")
            return JSONResponse(
                {"error": "YouTube upload failed: " + detail +
                          " Nothing was uploaded."},
                status_code=502)
        video_id = str((res or {}).get("id") or "")
        if not video_id:
            return JSONResponse(
                {"error": "YouTube returned no video id; check the "
                          "channel before retrying (avoid a "
                          "duplicate)."}, status_code=502)
        record = {"video_id": video_id,
                  "url": f"https://youtube.com/shorts/{video_id}",
                  "channel_id": YOUTUBE_CHANNEL_ID,
                  "privacy": privacy, "title": title,
                  "uploaded_at": datetime.now().isoformat(
                      timespec="seconds")}
        meta["youtube_upload"] = record
        try:
            with open(orig_full + ".meta.json", "w",
                      encoding="utf-8") as f:
                json.dump(meta, f, indent=2)
        except Exception as e:
            log_console("YOUTUBE",
                        f"Uploaded {video_id} but meta save failed: {e}")
        log_console("YOUTUBE",
                    f"Uploaded draft {rel} -> {record['url']} "
                    f"({privacy})")
        return {"status": "uploaded", **record}
    finally:
        lock.release()


@app.get("/api/videos")
def api_videos():
    """List workspace video files, with length/quality/view metadata when a
    matching .meta.json sidecar (written by an actual-video job) exists."""
    items = []
    for p, info in video_snapshot().items():
        rel = rel_of(p)
        meta = {}
        try:
            with open(p + ".meta.json", "r", encoding="utf-8") as f:
                meta = json.load(f)
        except Exception:
            pass
        ts = file_timestamp_info(p)
        dims = _ffprobe_dimensions(p) or {}
        items.append({"path": rel, "width": dims.get("width"), "height": dims.get("height"),
                      "orientation": dims.get("orientation"), "name": os.path.basename(p), "size": info[1],
                      "mtime": info[0] // 1_000_000_000, "v": info[0],
                      "timestamp": ts["timestamp"], "timestamp_display": ts["timestamp_display"],
                      "created_at": ts["created_at"],
                      "folder_id": _media_folder_id_for("video", "workspace", rel),
                      "duration": meta.get("duration") or _ffprobe_duration(p),
                      "imported": bool(meta.get("imported")),
                      "thumbnail_url": ("/api/videos/thumbnail?path=" + rel
                                        if os.path.isfile(p + ".thumb") else None),
                      "options": meta.get("options") or {}, "label": meta.get("length_label") or "",
                      "prompt": meta.get("prompt") or "",
                      "video_voice": meta.get("video_voice"),
                      "voice_profile_id": meta.get("voice_profile_id") or "",
                      "video_profile_sheet_ids": meta.get("video_profile_sheet_ids") or [],
                      "dialogue": meta.get("dialogue") or [],
                      "clone_note": meta.get("clone_note") or "",
                      "preview_path": meta.get("preview_path") or "",
                      "youtube_draft": meta.get("youtube_draft") or {},
                      "youtube_upload": meta.get("youtube_upload") or {}})
    items.sort(key=lambda i: i["v"], reverse=True)
    with MEDIA_FOLDERS_LOCK:
        folders = [dict(f) for f in MEDIA_FOLDERS if f.get("kind") == "video"]
    for f in folders:
        f["item_count"] = sum(1 for it in items if (it.get("folder_id") or None) == f["id"])
    return {"videos": items, "folders": folders}


@app.get("/api/flow")
def api_flow():
    """Flow dashboard data: nodes (bar + name + status + count only, no
    descriptions), links with real routed counts, and the latest routing
    decision. The UI renders this as a vertical Sankey diagram."""
    return flow_snapshot()


@app.post("/api/files/folders")
def api_create_folder(req: FolderReq):
    """Create a folder (nested paths like data/projects/ideas are allowed)."""
    try:
        rel = "/".join(clean_parts(req.path))
        if not rel:
            return JSONResponse({"error": "A folder path is required."}, status_code=400)
        full = safe_path(rel)
        if os.path.exists(full) and not os.path.isdir(full):
            return JSONResponse({"error": f"'{rel}' already exists as a file."}, status_code=400)
        try:
            os.makedirs(full, exist_ok=True)
            repair_workspace_permissions(full)
        except OSError as exc:
            raise workspace_os_error(rel, "create folder", exc)
        log_console("FILES", f"Created folder: {rel}")
        return {"status": "created", "path": rel}
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.post("/api/files/rename")
def api_rename_path(req: RenameReq):
    """Rename a file or folder (changing the folder part also moves it)."""
    try:
        return {"status": "renamed",
                "path": rename_workspace_path(req.old_path, req.new_path)}
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.post("/api/files/move")
def api_move_path(req: MoveReq):
    """Move a file or folder into another folder."""
    try:
        return {"status": "moved",
                "path": move_workspace_path(req.source_path, req.target_folder)}
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.post("/api/files/delete")
def api_delete_path(req: DeleteReq):
    """Delete a file, or a folder (recursive only when requested)."""
    try:
        return {"status": "deleted",
                "path": delete_workspace_path(req.path, recursive=req.recursive)}
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.get("/api/voice-profiles")
def api_voice_profiles():
    profiles = load_voice_profiles()
    # Older unfiled profiles/styles gather into the pinned Voice
    # Profile folder; user-filed items elsewhere stay put.
    gather_unfiled_voice_profiles(profiles)
    # A style already saved as a voice profile is marked in the list
    # (proven by the profile's converted_from_style_id link only), so
    # it can be deleted from the style list without touching the
    # profile or its sample.
    saved_from = {}
    for p in profiles:
        src = p.get("converted_from_style_id")
        if src:
            saved_from[src] = p
    out = []
    for p in profiles:
        d = dict(p)
        if p.get("recording_path"):
            d["recording_url"] = f"/api/preview/{p['recording_path']}"
        d["folder_id"] = _media_folder_id_for("audio", "voice_profile", p.get("id", ""))
        conv = saved_from.get(p.get("id"))
        d["saved_as_voice_profile_id"] = conv.get("id") if conv else None
        d["saved_as_voice_profile_name"] = conv.get("name", "") if conv else ""
        clip = p.get("last_clip_path") or p.get("sample_clip_path") or ""
        d["last_clip_path"] = clip or None
        d["has_existing_clip"] = bool(clip)
        out.append(d)
    return {"profiles": out,
            "voice_profile_folder_id": ensure_voice_profile_folder()}


@app.post("/api/voice-profiles")
async def api_create_voice_profile(name: str = Form(""), voice_id: str = Form("default"),
                                   duration_ms: int = Form(0),
                                   recording: UploadFile = File(...)):
    """Create a voice profile from a browser recording (MediaRecorder).

    The recording is the user's own voice sample; it is stored under
    data/audio/voice-profiles/ and only its path is kept in
    data/voice_profiles.json. The recording is the profile's original
    sample: creations clone this exact audio (ZipVoice), never a
    default/preset substitute. Filed in the pinned Voice Profile folder.
    """
    name = (name or "").strip()
    if not name:
        return JSONResponse({"error": "A profile name is required."}, status_code=400)
    voice_id = (voice_id or "default").lower()
    if voice_id not in SPEECH_VOICES:
        return JSONResponse({"error": f"Unknown voice '{voice_id}'."}, status_code=400)
    data = await recording.read()
    if not data:
        return JSONResponse({"error": "The recording was empty."}, status_code=400)
    if len(data) > 6 * 1024 * 1024:
        return JSONResponse({"error": "The recording is larger than 6 MB."}, status_code=400)
    ext = os.path.splitext(recording.filename or "")[1].lower() or ".webm"
    if ext not in (".webm", ".wav", ".mp3", ".ogg", ".m4a"):
        ext = ".webm"
    profile_id = uuid.uuid4().hex[:10]
    rel = f"data/audio/voice-profiles/{profile_id}{ext}"
    dest = safe_path(rel)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "wb") as f:
        f.write(data)
    # Clone semantics: the recording IS the profile's original sample;
    # creations clone this exact audio, never a preset/default voice.
    profile = {"id": profile_id, "name": name, "kind": "clone",
               "source": "recording", "recording_path": rel,
               "sample_path": rel,
               "duration_ms": int(duration_ms or 0), "size": len(data),
               "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    profiles = load_voice_profiles()
    profiles.append(profile)
    save_voice_profiles(profiles)
    folder_id = assign_voice_profile_folder(profile_id)
    log_console("AUDIO", f"Voice profile created: {name} ({profile_id})")
    return {"profile": {**profile, "folder_id": folder_id,
                        "recording_url": f"/api/preview/{rel}"},
            "auto_selected": True}


class VoiceStyleReq(BaseModel):
    name: str
    description: str
    language: str = "en-US"
    emotion_tags: list = []
    id: str = ""        # set when editing an existing style (update, no duplicate)
    style_id: str = ""  # alias of id


@app.post("/api/voice-profiles/style")
def api_create_voice_style(req: VoiceStyleReq):
    """Create a NEW voice style from a text description (Maya1 design).

    Saved alongside clone profiles so it is selectable in Speak with,
    Story, sheet mapping and agent voice, but kind="style": synthesis
    designs it from the description via Maya1 and never clones a sample
    or substitutes a default voice."""
    name = (req.name or "").strip()
    description = (req.description or "").strip()
    if not name:
        return JSONResponse({"error": "Give the voice style a name first."},
                            status_code=400)
    if len(description) < 8:
        return JSONResponse(
            {"error": "Describe the voice style in a few words, e.g. "
                      "'warm middle-aged male narrator, calm and clear'."},
            status_code=400)
    allowed = {"happy", "sad", "angry", "excited", "calm", "whispering",
               "laughing", "serious", "cheerful", "gentle", "dramatic"}
    tags = [str(t).strip().lower() for t in (req.emotion_tags or [])
            if str(t).strip().lower() in allowed][:8]
    profiles = load_voice_profiles()
    edit_id = (req.id or req.style_id or "").strip()
    if edit_id:
        # Edit-description Save updates the SAME style in place (id,
        # mappings and selections follow) instead of creating a duplicate.
        existing = next((p for p in profiles if p.get("id") == edit_id), None)
        if not existing:
            return JSONResponse({"error": "Voice style not found."},
                                status_code=404)
        if existing.get("kind") != "style":
            return JSONResponse(
                {"error": "That is a clone voice profile, not a voice style."},
                status_code=400)
        existing.update({
            "name": name[:120], "description": description[:500],
            "emotion_tags": tags,
            "language": (req.language or "en-US").strip()[:16] or "en-US"})
        profile = _normalize_voice_profile(existing)
        profiles = [profile if p.get("id") == edit_id else p
                    for p in profiles]
        save_voice_profiles(profiles)
        folder_id = assign_voice_profile_folder(edit_id, only_if_unfiled=True)
        log_console("AUDIO", f"Voice style updated: {name} ({edit_id})")
        return {"profile": {**profile, "folder_id": folder_id},
                "updated": True, "auto_selected": True}
    profile = _normalize_voice_profile({
        "id": uuid.uuid4().hex[:10], "name": name[:120], "kind": "style",
        "source": "maya1-design", "description": description[:500],
        "emotion_tags": tags,
        "language": (req.language or "en-US").strip()[:16] or "en-US",
        "recording_path": None, "sample_path": None,
        "duration_ms": 0, "size": 0,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
    profiles.append(profile)
    save_voice_profiles(profiles)
    folder_id = assign_voice_profile_folder(profile["id"])
    log_console("AUDIO", f"Voice style created from description: {name} "
                         f"({profile['id']})")
    return {"profile": {**profile, "folder_id": folder_id},
            "auto_selected": True}


@app.post("/api/voice-profiles/clone")
def api_clone_voice_profile(req: CloneVoiceReq):
    """Clone an existing voice profile under a new name.

    The clone reuses the source profile's recording (the same file — no
    re-recording needed) and, unless overridden, the speech voice it speaks
    with. This duplicates the profile; it does NOT clone a voice: synthesis
    still speaks with the profile's selected speech voice.
    """
    name = (req.name or "").strip()
    if not name:
        return JSONResponse({"error": "A profile name is required."}, status_code=400)
    profiles = load_voice_profiles()
    source = next((p for p in profiles if p.get("id") == req.source_id), None)
    if not source:
        return JSONResponse({"error": "That voice profile no longer exists — pick another one to clone."}, status_code=404)
    if source.get("kind") == "style":
        profile = _normalize_voice_profile(
            {**source, "id": uuid.uuid4().hex[:10], "name": name,
             "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
        # A cloned style is a new style, not the saved-as profile.
        profile.pop("converted_from_style_id", None)
        profile.pop("converted_from_style_name", None)
        profiles.append(profile)
        save_voice_profiles(profiles)
        folder_id = assign_voice_profile_folder(profile["id"])
        log_console("AUDIO", f"Voice style cloned: {name} (from {source.get('name')})")
        return {"profile": {**profile, "folder_id": folder_id},
                "auto_selected": True}
    voice_id = (req.voice_id or "").lower() or source.get("voice_id", "default")
    if voice_id not in SPEECH_VOICES and voice_id != "clone":
        return JSONResponse({"error": f"Unknown voice '{voice_id}'."}, status_code=400)
    profile = {**source, "id": uuid.uuid4().hex[:10], "name": name,
               "cloned_from": source.get("id"),
               "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    profiles.append(profile)
    save_voice_profiles(profiles)
    folder_id = assign_voice_profile_folder(profile["id"])
    log_console("AUDIO", f"Voice profile cloned: {name} (from {source.get('name')})")
    out = dict(profile)
    out["folder_id"] = folder_id
    if profile.get("recording_path"):
        out["recording_url"] = f"/api/preview/{profile['recording_path']}"
    return {"profile": out, "auto_selected": True}


class CloneVoiceByIdReq(BaseModel):
    name: str = ""
    voice_id: str = ""


@app.post("/api/voice-profiles/{profile_id}/clone")
def api_clone_voice_profile_by_id(profile_id: str, req: CloneVoiceByIdReq):
    """Alias the Audio UI calls: POST /api/voice-profiles/{id}/clone
    {name}. Same clone logic as POST /api/voice-profiles/clone
    {source_id, name} (exact sample reused, pinned folder)."""
    profiles = load_voice_profiles()
    source = next((p for p in profiles if p.get("id") == profile_id), None)
    name = (req.name or "").strip() or (
        f"{source.get('name', 'Voice')} copy" if source else "")
    return api_clone_voice_profile(CloneVoiceReq(
        source_id=profile_id, name=name, voice_id=req.voice_id or ""))


@app.delete("/api/voice-profiles/{profile_id}")
def api_delete_voice_profile(profile_id: str):
    profiles = load_voice_profiles()
    kept = [p for p in profiles if p.get("id") != profile_id]
    if len(kept) == len(profiles):
        return JSONResponse({"error": "Voice profile not found."}, status_code=404)
    removed = [p for p in profiles if p.get("id") == profile_id][0]
    if removed.get("recording_path"):
        # Only delete the recording file if no remaining profile uses it —
        # clones share the source profile's recording.
        still_used = any(p.get("recording_path") == removed["recording_path"] for p in kept)
        if not still_used:
            try:
                full = safe_path(removed["recording_path"])
                if os.path.isfile(full):
                    os.remove(full)
            except Exception:
                pass
    save_voice_profiles(kept)
    # Deleting unmaps every profile sheet mapped to it (back to None)
    # and drops its folder assignment; a converted profile from a
    # deleted style (or vice versa) is untouched.
    unmapped = unmap_voice_profile_from_sheets(profile_id)
    with MEDIA_FOLDERS_LOCK:
        MEDIA_ASSIGNMENTS.pop(
            _media_folder_key("audio", "voice_profile", profile_id), None)
        _save_media_folders_locked()
    log_console("AUDIO", f"Voice profile deleted: {removed.get('name')}")
    return {"status": "deleted", "unmapped_profile_sheets": unmapped}


class VoiceRenameReq(BaseModel):
    name: str


@app.post("/api/voice-profiles/{profile_id}/rename")
@app.put("/api/voice-profiles/{profile_id}")
def api_rename_voice_profile(profile_id: str, req: VoiceRenameReq):
    """Rename a voice profile's display name (eleventh batch; preview
    renameVoiceProfile). Recording and speech voice are unchanged."""
    name = (req.name or "").strip()
    if not name:
        return JSONResponse({"error": "A profile name is required."}, status_code=400)
    profiles = load_voice_profiles()
    prof = next((p for p in profiles if p.get("id") == profile_id), None)
    if not prof:
        return JSONResponse({"error": "Voice profile not found."}, status_code=404)
    prof["name"] = name[:120]
    save_voice_profiles(profiles)
    out = dict(prof)
    if prof.get("recording_path"):
        out["recording_url"] = f"/api/preview/{prof['recording_path']}"
    log_console("AUDIO", f"Voice profile renamed: {name} ({profile_id})")
    return {"profile": out}


class RefineClipReq(BaseModel):
    session_id: str = ""
    preview_path: str
    voice_id: str = ""
    voice_profile_id: str = ""
    dialogue: str = ""
    look: str = ""
    action: str = ""
    scene: str = ""
    style: str = ""
    camera: str = ""
    notes: str = ""
    length: str = ""    # empty = keep (legacy-mapped)
    quality: str = ""
    view: str = ""
    camera_angle: str = ""   # empty = keep
    camera_view: str = ""
    camera_range: str = ""
    camera_zoom: str = ""
    camera_zoom_framing: float = 0  # 0 = keep
    lip_sync: bool = True  # Better lip sync (word-timed)
    video_profile_sheet_ids: list = []


@app.post("/api/videos/refine-clip")
def api_refine_video_clip(req: RefineClipReq):
    """Refine ONE created video clip (eleventh batch): a NEW clip in the
    same session, generated from the original clip's preview frame, with
    character voice / dialogue / look / action / scene / style / camera /
    notes and optional Veo length/quality/view. Original never changed.
    Generated movies and empty refinements are refused."""
    preview_path = (req.preview_path or "").strip()
    if preview_path.startswith("data/videos/movies/") or any(
            m.get("video_path") == preview_path for m in MOVIES):
        return JSONResponse({"error": "Generated movies can't be refined — refine one of its source clips instead, then generate the movie again."}, status_code=400)
    fields = {k: (getattr(req, k) or "").strip() for k in
              ("voice_id", "voice_profile_id", "dialogue", "look", "action", "scene", "style", "camera", "notes", "length", "quality", "view", "camera_angle", "camera_view", "camera_range", "camera_zoom")}
    if not any(fields.values()) and not req.lip_sync:
        return JSONResponse({"error": "Nothing to refine — change at least one thing (character voice, dialogue, look, action, scene, style, camera, notes, length/quality/view, or camera angle/view/range/zoom)."}, status_code=400)
    # Files → Videos refine passes the finished MP4: resolve it to the
    # clip's stored preview frame (meta sidecar), or an extracted
    # first-frame sidecar, instead of rejecting it as a non-image.
    _clip_meta = _video_meta_record(preview_path)
    _resolved_preview = _resolve_preview_frame_path(preview_path)
    if not _resolved_preview:
        return JSONResponse({"error": "That clip's preview frame could not be found, so it can't be refined from it."}, status_code=404)
    preview_path = _resolved_preview
    voice_label = ""
    if fields["voice_profile_id"]:
        prof = next((p for p in load_voice_profiles() if p.get("id") == fields["voice_profile_id"]), None)
        if not prof:
            return JSONResponse({"error": f"Voice profile '{fields['voice_profile_id']}' no longer exists — pick another voice profile."}, status_code=400)
        voice_label = prof.get("name", "")
        fields["voice_id"] = prof.get("voice_id", "default")
    elif fields["voice_id"]:
        _rv, _rv_err = resolve_media_voice(fields["voice_id"])
        if _rv_err or not _rv:
            return JSONResponse({"error": _rv_err or "Unknown voice — choose a country language voice or a voice profile."}, status_code=400)
        if _rv.get("profile_id"):
            fields["voice_profile_id"] = _rv["profile_id"]
        voice_label = _rv["label"] + (f" · {_rv['locale']}" if _rv.get("locale") else "")
    sess = resolve_media_session("video", req.session_id)
    session_id = sess["id"]
    # Sheets + references carry into the refinement (picked sheets win;
    # otherwise the original clip's sheets/references are kept).
    from thirteenth_video import validate_sheet_selection, sheet_direction, \
        extract_dialogue_lines
    _orig_for_sheets = next((m for m in reversed(sess.get("messages", []))
                             if m.get("media_path") == preview_path
                             or preview_path in (m.get("content") or "")), None)
    _stored = _stored_clip_record(preview_path)
    _sheet_ids = list(req.video_profile_sheet_ids or []) or \
        list((_orig_for_sheets or {}).get("video_profile_sheet_ids") or []) or \
        list(_clip_meta.get("video_profile_sheet_ids") or []) or \
        list(_stored.get("video_profile_sheet_ids") or [])
    if req.video_profile_sheet_ids:
        _sheets, _sheet_err = validate_sheet_selection(
            _sheet_ids, profile_folder_character_sheets(), "video")
        if _sheet_err:
            return JSONResponse({"error": _sheet_err}, status_code=400)
    elif (_orig_for_sheets or {}).get("character_sheets") or \
            _clip_meta.get("character_sheets") or \
            _stored.get("character_sheets"):
        # The clip's own sheets carry over even if since moved out of
        # the profile folder; mappings refresh from the current list.
        _sheets = _refresh_sheet_mappings(
            (_orig_for_sheets or {}).get("character_sheets")
            or _clip_meta.get("character_sheets")
            or _stored.get("character_sheets"))
        _sheet_ids = _sheet_ids or [sh.get("id") for sh in _sheets
                                    if sh.get("id")]
    else:
        _sheets, _sheet_err = validate_sheet_selection(
            _sheet_ids, profile_folder_character_sheets(), "video")
        if _sheet_err:
            return JSONResponse({"error": _sheet_err}, status_code=400)
    _ref_images = list((_orig_for_sheets or {}).get("ref_images") or [])
    if not any(r.get("path") == preview_path for r in _ref_images
               if isinstance(r, dict)):
        _ref_images = [{"path": preview_path,
                        "name": os.path.basename(preview_path)}] + _ref_images
    # Original clip's stored options/description, legacy-mapped for the new clip.
    orig_msg = next((m for m in reversed(sess.get("messages", []))
                     if m.get("media_path") == preview_path or preview_path in (m.get("content") or "")), None)
    orig_opts = (orig_msg or {}).get("video_options") or \
        _clip_meta.get("options") or _stored.get("options") or {}
    kept = normalize_legacy_video_options(orig_opts)
    new_opts_in = {"length": fields["length"] or kept["length"],
                   "quality": fields["quality"] or kept["quality"],
                   "view": fields["view"] or kept["view"],
                   "camera_angle": fields["camera_angle"] or kept["camera_angle"],
                   "camera_view": fields["camera_view"] or kept["camera_view"],
                   "camera_range": fields["camera_range"] or kept["camera_range"],
                   "camera_zoom": fields["camera_zoom"] or kept["camera_zoom"],
                   "camera_zoom_framing": req.camera_zoom_framing or kept.get("camera_zoom_framing", 1)}
    opts, err = validate_video_options(new_opts_in)
    if err:
        return JSONResponse({"error": err}, status_code=400)
    clauses = []
    if voice_label: clauses.append(f"character voice → {voice_label}")
    for k, lab in (("dialogue", "dialogue"), ("look", "look"), ("action", "action"),
                   ("scene", "scene"), ("style", "style"), ("camera", "camera"), ("notes", "notes")):
        if fields[k]: clauses.append(f"{lab}: {fields[k]}")
    if any(fields[k] for k in ("length", "quality", "view", "camera_angle",
                               "camera_view", "camera_range", "camera_zoom")):
        clauses.append("options: " + video_options_label(opts))
    summary = "; ".join(clauses)
    refinement = {**fields, "voice_label": voice_label, "summary": summary,
                  "refined_from": preview_path, "options": opts}
    # Refinement SKIPS preview generation (2026-12-30): the original
    # preview frame is reused and the actual video is generated
    # straight from it, refinement applied in video generation.
    prompt = ("Refine this video clip: " + summary +
              ". Reuse the original clip's preview frame at "
              f"{preview_path} as the exact starting frame — do NOT "
              "generate a new preview frame; apply the changes above "
              "in the actual video generation. "
              f"Video options (Veo 3.1): {VIDEO_LENGTHS[opts['length']]}s, "
              f"{VIDEO_QUALITIES[opts['quality']]}, {VIDEO_VIEWS[opts['view']]}. "
              + video_camera_direction(opts))
    # Dialogue: the refine field (quoted or unquoted, attributed per
    # character) wins; otherwise the original clip's dialogue carries.
    _dialogue = extract_dialogue_lines(fields["dialogue"], _sheets) \
        if fields["dialogue"] else []
    if fields["dialogue"] and not _dialogue:
        _dialogue = [{"speaker_index": 0 if _sheets else None,
                      "line": fields["dialogue"].strip(" \"")}]
    if not _dialogue:
        _dialogue = list((_orig_for_sheets or {}).get(
            "dialogue_attribution") or _clip_meta.get("dialogue")
            or _stored.get("dialogue") or [])
    if fields["dialogue"]:
        prompt += f' Dialogue: {fields["dialogue"]}' + (f" (voice: {voice_label})." if voice_label else ".")
    if _sheets:
        prompt += " " + sheet_direction(_sheets, _dialogue,
                                        lip_sync=req.lip_sync)
    _ref_names = ", ".join(r.get("name") or r.get("path", "")
                           for r in _ref_images if isinstance(r, dict))
    if _ref_names:
        prompt += (f" Keep matching the original reference image(s): "
                   f"{_ref_names}.")
    append_session_message(session_id, {"role": "user", "content": prompt, "media_mode": "video",
                                        "media_path": preview_path,
                                        "ref_images": _ref_images,
                                        "video_profile_sheet_ids": _sheet_ids,
                                        "character_sheets": _sheets,
                                        "dialogue_attribution": _dialogue,
                                        "video_refinement": refinement, "video_options": opts})
    # Skip preview generation: start the actual-video job straight
    # from the reused original frame with the refinement direction,
    # sheets/dialogue/voice carried for cloned dialogue.
    voice, _verr = (resolve_media_voice(fields["voice_profile_id"]
                                        or fields["voice_id"])
                    if (fields["voice_profile_id"] or fields["voice_id"])
                    else (None, None))
    if voice is None:
        voice = _clip_meta.get("video_voice") or _stored.get("video_voice")
    job_id = _start_actual_video_job(
        preview_path, prompt, opts, voice=voice, sheets=_sheets,
        sheet_ids=_sheet_ids, dialogue=_dialogue,
        voice_profile_id=fields["voice_profile_id"],
        lip_sync=req.lip_sync)
    log_console("VIDEO", f"Refinement actual-video job {job_id} started "
                         f"from reused frame {preview_path} (preview skipped)")
    badge = f"Refined from {os.path.basename(preview_path)} — {summary}"
    content = (f"🎬 {badge}\n\nRefining — actual video generating "
               "straight from the original preview frame (no new "
               "preview generated).")
    msg = {"role": "assistant", "content": content, "media_mode": "video",
           "media_path": preview_path, "refined_from": preview_path,
           "video_refinement": refinement, "video_options": opts,
           "ref_images": _ref_images,
           "video_profile_sheet_ids": _sheet_ids,
           "character_sheets": _sheets,
           "dialogue_attribution": _dialogue,
           "video_voice": voice,
           "voice_id": fields["voice_id"], "voice_label": voice_label,
           "voice_profile_id": fields["voice_profile_id"],
           "status": "ready", "video_job_id": job_id}
    append_session_message(session_id, msg)
    # Same Files folder as the original clip, when it has one.
    try:
        fid = _media_folder_id_for("video", "workspace", preview_path)
        if fid:
            MEDIA_ASSIGNMENTS[_media_folder_key("video", "workspace", preview_path)] = fid
            _save_media_folders_locked()
    except Exception:
        pass
    log_console("VIDEO", f"Clip refined from {preview_path}: {summary} (actual video job {job_id}, preview skipped)")
    return {"status": "ready", "session_id": session_id, "refined_from": preview_path,
            "preview_path": preview_path, "video_job_id": job_id, "badge": badge,
            "video_refinement": refinement, "options": opts,
            "label": video_options_label(opts), "message": msg}


@app.get("/api/speech/voices")
def api_speech_voices():
    """Real server voice catalog: live Edge voices (cached 24h,
    bundled catalog offline) plus optional Azure Speech voices when
    AZURE_SPEECH_KEY/AZURE_SPEECH_REGION are set. Each record names
    provider, exact voice, locale, region, gender and whether it is
    a multilingual persona; coverage counts are computed from the
    catalog + country registry, never hardcoded."""
    catalog = get_voice_catalog()
    voices = catalog["voices"]
    locales = {"default": "en-US", "aria": "en-US", "helio": "en-GB"}
    return {"voices": voices,
            "personas": [{"id": k, "label": v[0], "locale": locales[k],
                          "accent_locale": locales[k],
                          "edge_voice": edge_voice_for(k, locales[k])[0]}
                         for k, v in SPEECH_VOICES.items()],
            "exact_locales": sorted({r["locale"] for r in voices}),
            "exact_locale_count": len({r["locale"] for r in voices}),
            "coverage": speech_coverage(voices),
            "catalog_source": catalog["source"],
            "catalog_fetched_at": catalog["fetched_at"],
            "catalog_error": catalog["error"],
            "azure_configured": catalog["azure_configured"],
            **speech_provider_status()}


@app.post("/api/speech")
def api_speech(req: SpeechReq):
    """Start text-to-speech synthesis with a real server country
    voice. Accepts an explicit catalog voice (server_voice=
    "edge:vi-VN-HoaiMyNeural", or voice_id server:voice:<name> /
    server:nearest:<locale>:<provider>:<name> /
    server:locale:<loc>[:female|male]),
    the Aria/Helio/default personas, and legacy locale:<loc>. Clone
    profiles and Maya1 styles are refused here (they speak from
    their exact sample/design elsewhere, never a substitute).
    Returns a job to poll; the clip is saved under
    data/audio/chat-audio/ when ready."""
    text = (req.text or "").strip()
    if not text:
        return JSONResponse({"error": "Text to speak is required."}, status_code=400)
    if len(text) > 4000:
        return JSONResponse({"error": "Text is too long (max 4000 characters)."}, status_code=400)
    raw_voice_id = (req.voice_id or "default").strip()
    voice_id = raw_voice_id.lower()
    profile = None
    if req.profile_id:
        profile = next((p for p in load_voice_profiles() if p.get("id") == req.profile_id), None)
        if not profile:
            return JSONResponse({"error": "Voice profile not found."}, status_code=404)
        voice_id = profile.get("voice_id", "default")
        raw_voice_id = voice_id
    if voice_id == "maya1" or (profile and profile.get("kind") == "style"):
        return JSONResponse(
            {"error": "This is a designed voice style — it speaks via "
                      "Maya1 voice design, not a default voice. Use "
                      "Audio → Speak with the style selected.",
             "voice_kind": "style",
             "description": (profile or {}).get("description")
             or (req.maya_description or "")}, status_code=400)
    if voice_id == "clone":
        return JSONResponse(
            {"error": "A clone profile speaks by cloning its exact sample "
                      "(Audio → Speak with), never a default voice."},
            status_code=400)
    # Parse explicit server voice selections (case-sensitive names).
    explicit_spec = (req.server_voice or "").strip()
    locale_voice = ""
    locale_gender = ""
    nearest_locale = ""
    if raw_voice_id.startswith("server:voice:"):
        explicit_spec = explicit_spec or raw_voice_id[len("server:voice:"):]
        voice_id = "default"
    elif raw_voice_id.startswith("server:nearest:"):
        rest = raw_voice_id[len("server:nearest:"):]
        nearest_locale, _, spec = rest.partition(":")
        explicit_spec = explicit_spec or spec
        voice_id = "default"
    elif raw_voice_id.startswith("server:locale:"):
        rest = raw_voice_id[len("server:locale:"):]
        locale_voice, _, locale_gender = rest.partition(":")
        locale_gender = locale_gender.strip().lower()
        if locale_gender and locale_gender not in ("female", "male"):
            return JSONResponse(
                {"error": f"Invalid voice gender '{locale_gender}' — "
                          "use female or male."}, status_code=400)
        voice_id = "default"
    elif raw_voice_id.startswith("locale:"):
        locale_voice = raw_voice_id.split(":", 1)[1]
        voice_id = "default"
    elif raw_voice_id.startswith("server:"):
        voice_id = raw_voice_id[len("server:"):].lower()
    if voice_id not in SPEECH_VOICES:
        return JSONResponse({"error": f"Unknown voice '{raw_voice_id}'."}, status_code=400)
    explicit_record = None
    server_voice = ""
    if explicit_spec:
        provider, sep, name = explicit_spec.partition(":")
        if not sep or provider not in ("edge", "azure"):
            provider, name = "", explicit_spec
        if not VOICE_NAME_RE.match(name or ""):
            return JSONResponse(
                {"error": f"Invalid server voice '{explicit_spec}' — "
                          "pick a named voice from the server voice list."},
                status_code=400)
        if provider == "azure" and not azure_speech_config()[0]:
            return JSONResponse(
                {"error": "Azure Speech is not configured on this server "
                          "(set AZURE_SPEECH_KEY and AZURE_SPEECH_REGION "
                          "in .env); pick an Edge server voice instead."},
                status_code=400)
        explicit_record = find_catalog_voice(provider, name)
        if not explicit_record:
            return JSONResponse(
                {"error": f"Unknown server voice '{name}' — it is not in "
                          "the current server voice catalog."},
                status_code=400)
        server_voice = f"{explicit_record['provider']}:{name}"
    requested_locale = (req.accent_locale or req.locale
                        or nearest_locale or locale_voice or "").strip()
    intrinsic_locale = ((explicit_record or {}).get("locale")
                        or (profile or {}).get("language")
                        or (profile or {}).get("locale")
                        or {"aria": "en-US", "helio": "en-GB"}.get(
                            voice_id, "en-US"))
    locale = normalize_speech_locale(requested_locale or intrinsic_locale,
                                     fallback="")
    if not locale:
        return JSONResponse(
            {"error": f"Invalid accent locale '{requested_locale}' — "
                      "use a locale such as vi-VN, en-GB or en-US."},
            status_code=400)
    req_gender = (req.gender or "").strip().lower()
    if req_gender and req_gender not in ("female", "male"):
        return JSONResponse(
            {"error": f"Invalid voice gender '{req.gender}' — "
                      "use female or male."}, status_code=400)
    gender = locale_gender or req_gender or \
        ("male" if voice_id == "helio" else "female")
    if explicit_record:
        gender = explicit_record["gender"].lower()
        vloc = explicit_record["locale"]
        tier = "exact" if vloc == locale else \
            ("nearest" if vloc.split("-")[0] == locale.split("-")[0]
             else "selected")
        voice_name = explicit_record["voice_id"]
        voice_locale = vloc
        provider_label = "Azure" if explicit_record["provider"] == "azure" \
            else "Edge"
        voice_label = (f"{provider_label} {voice_name} · {vloc} · "
                       f"{'exact accent' if tier == 'exact' else 'nearest accent' if tier == 'nearest' else 'selected voice'}")
        if tier == "nearest":
            voice_label += f" (requested {locale})"
    else:
        resolved = resolve_server_voice(
            locale, gender,
            strict_gender=bool(locale_gender or req_gender))
        tier = resolved["tier"]
        rec = resolved["record"]
        voice_name = rec["voice_id"] if rec else ""
        voice_locale = rec["locale"] if rec else ""
        if rec:
            provider_label = "Azure" if rec["provider"] == "azure" else "Edge"
            voice_label = (f"{provider_label} {voice_name} · "
                           f"{voice_locale} · "
                           f"{'exact accent' if tier == 'exact' else 'nearest accent'}")
            if tier == "nearest":
                voice_label += f" (requested {locale})"
        else:
            voice_label = (f"{'Male' if gender == 'male' else 'Female'}"
                           f" ({'M' if gender == 'male' else 'F'}) · "
                           f"{locale} · language-only/simulated "
                           "(no neural voice for this language)")
    edge_voice, edge_locale = edge_voice_for(voice_id, locale, gender)
    _audio_sess = resolve_media_session(
        "audio", req.session_id or "", req.folder_id or "",
        bool(req.fresh_session))
    job_id = uuid.uuid4().hex[:12]
    job = {"id": job_id, "status": "pending", "text": text,
           "profile_id": req.profile_id or None,
           "profile_name": profile["name"] if profile else None,
           "voice_id": voice_id, "voice_label": voice_label,
           "server_voice": server_voice, "gender": gender,
           "voice_name": voice_name, "voice_locale": voice_locale,
           "tier": tier,
           "locale": locale, "accent_locale": locale,
           "edge_voice": edge_voice, "edge_locale": edge_locale,
           "session_id": _audio_sess["id"], "folder_id": req.folder_id or "",
           "agent_id": "tts", "audio_path": None, "error": None,
           "created_at": datetime.now().strftime("%H:%M:%S")}
    cache_key = _speech_cache_key(text, server_voice, voice_id,
                                  locale, gender)
    job["cache_key"] = cache_key
    with SPEECH_JOBS_LOCK:
        cached = SPEECH_CACHE.get(cache_key)
        SPEECH_JOBS[job_id] = job
    if cached and os.path.isfile(safe_path(cached["audio_path"])):
        with SPEECH_JOBS_LOCK:
            job.update({"status": "ready",
                        "audio_path": cached["audio_path"],
                        "voice_label": cached["voice_label"],
                        "voice_name": cached["voice_name"],
                        "voice_locale": cached["voice_locale"],
                        "tier": cached["tier"], "cached": True})
        if not job.get("session_recorded"):
            job["session_recorded"] = True
            record_media_session(
                "audio", _audio_sess["id"], req.folder_id or "",
                user_text=text, assistant_text=f"🔊 {cached['voice_label']}",
                media_path=cached["audio_path"],
                extra={"voice_label": cached["voice_label"]})
        return {"job_id": job_id, "status": "ready", "cached": True,
                "session_id": _audio_sess["id"],
                "audio_url": f"/api/preview/{cached['audio_path']}",
                "voice_label": cached["voice_label"],
                "locale": locale, "accent_locale": locale,
                "voice_name": cached["voice_name"],
                "voice_locale": cached["voice_locale"],
                "tier": cached["tier"], "gender": gender,
                "server_voice": server_voice}
    log_console("AUDIO", f"Speech job {job_id} started ({voice_label})")
    thread = threading.Thread(target=_run_speech_job, args=(job_id,), daemon=True)
    thread.start()
    return {"job_id": job_id, "status": "pending",
            "session_id": _audio_sess["id"],
            "voice_label": voice_label, "locale": locale,
            "accent_locale": locale, "edge_voice": edge_voice,
            "edge_locale": edge_locale, "voice_name": voice_name,
            "voice_locale": voice_locale, "tier": tier,
            "gender": gender, "server_voice": server_voice}



@app.get("/api/speech/jobs/{job_id}")
def api_speech_job(job_id: str):
    with SPEECH_JOBS_LOCK:
        job = SPEECH_JOBS.get(job_id)
    if not job:
        return JSONResponse({"error": "Speech job not found."}, status_code=404)
    out = dict(job)
    if job.get("audio_path"):
        out["audio_url"] = f"/api/preview/{job['audio_path']}"
        out["download_url"] = f"/api/download/{job['audio_path']}"
    return out


@app.get("/api/audio")
def api_audio():
    """List workspace audio files (speech clips + voice-profile recordings)."""
    items = []
    for root, dirs, files in os.walk(WORKSPACE_DIR):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__pycache__"]
        for fn in files:
            if fn.lower().endswith(AUDIO_EXTS):
                p = os.path.join(root, fn)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                rel = rel_of(p)
                ts = file_timestamp_info(p)
                items.append({"path": rel, "name": fn, "size": st.st_size,
                              "mtime": st.st_mtime_ns // 1_000_000_000, "v": st.st_mtime_ns,
                              "timestamp": ts["timestamp"], "timestamp_display": ts["timestamp_display"],
                              "created_at": ts["created_at"],
                              "folder_id": _media_folder_id_for("audio", "workspace", rel)})
    items.sort(key=lambda i: i["v"], reverse=True)
    gather_unfiled_voice_profiles()
    with MEDIA_FOLDERS_LOCK:
        folders = [dict(f) for f in MEDIA_FOLDERS if f.get("kind") == "audio"]
    for f in folders:
        f["item_count"] = sum(1 for it in items if (it.get("folder_id") or None) == f["id"])
    return {"audio": items, "folders": folders}


@app.post("/api/chat/clear")
def api_chat_clear():
    CHAT_HISTORY.clear()
    log_console("CHAT", "Cleared chat history")
    return {"status": "cleared"}


# --- Chat sessions (fifth batch; folders + locked titles, tenth batch) ----
@app.get("/api/chat/sessions")
def api_list_chat_sessions(mode: str = ""):
    mode = (mode or "").lower()
    if mode == "director":
        mode = "general"  # combined chat: Director sessions are General
    with CHAT_SESSIONS_LOCK:
        # Sessions exist only once a prompt has been submitted: empty
        # legacy auto-created sessions are never listed.
        sessions = [session_public(x) for x in CHAT_SESSIONS.values()
                    if (not mode or x.get("mode") == mode) and x.get("messages")]
    sessions.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
    with CHAT_SESSIONS_LOCK:
        folders = [_chat_folder_public(f, sum(1 for s in CHAT_SESSIONS.values()
                                              if (s.get("folder_id") or None) == f["id"]))
                   for f in CHAT_FOLDERS if not mode or f.get("mode") == mode]
    folders.sort(key=lambda x: x.get("name", "").lower())
    return {"sessions": sessions, "folders": folders}


@app.post("/api/chat/sessions")
def api_create_chat_session(req: dict):
    mode = (req or {}).get("mode", "general")
    folder_id = (req or {}).get("folder_id") or None
    force_new = bool((req or {}).get("force_new"))
    first_message = str((req or {}).get("first_message") or "").strip()
    if force_new and not first_message:
        # A forced-new session still needs its first submitted prompt:
        # empty sessions are never created/listed on open or New chat.
        return JSONResponse(
            {"error": "A new session needs its first prompt."},
            status_code=400)
    try:
        sess = create_chat_session(mode, folder_id, force_new=force_new,
                                   first_message=first_message[:2000])
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return {"session": session_public(sess)}


@app.get("/api/chat/sessions/{session_id}")
def api_get_chat_session(session_id: str):
    sess = get_chat_session(session_id)
    if not sess:
        return JSONResponse({"error": "That chat session no longer exists."}, status_code=404)
    return {"session": session_public(sess), "messages": sess.get("messages", [])}


def _sync_story_store(session_id: str, title: str = None,
                      delete: bool = False):
    """Keep data/story_sessions.json in step with the authoritative
    chat session: rename updates the story row's title, delete/clear
    removes it, so /api/story/sessions never retains a deleted or
    stale-renamed story."""
    try:
        full = safe_path("data/story_sessions.json")
        if not os.path.isfile(full):
            return
        with open(full, encoding="utf-8") as f:
            rows = json.load(f)
        if not isinstance(rows, list):
            return
        if delete:
            rows = [r for r in rows if r.get("id") != session_id]
        elif title is not None:
            for r in rows:
                if r.get("id") == session_id:
                    r["title"] = title
        tmp = full + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rows, f, indent=2)
        os.replace(tmp, full)
    except Exception as e:
        log_console("STORY", f"Story store sync failed: {e}")


@app.post("/api/chat/sessions/{session_id}/rename")
def api_rename_chat_session(session_id: str, req: SessionRenameReq):
    title = (req.title or "").strip()
    with CHAT_SESSIONS_LOCK:
        sess = CHAT_SESSIONS.get(session_id)
        if not sess:
            return JSONResponse({"error": "That chat session no longer exists."}, status_code=404)
        if not title:
            # Clearing the title resets it to 'New chat' and unlocks
            # auto-title: the next request names the session again.
            # Applies in every mode (general/image/video/audio/story/
            # director sessions all rename through here).
            sess["title"] = "New chat"
            sess["title_locked"] = False
            sess["title_cleared"] = True
            sess["title_from_clear"] = False
        else:
            # A renamed title is locked: auto-titling never overwrites
            # it and clearing the session keeps it (tenth batch).
            sess["title"] = title[:80]
            sess["title_locked"] = True
            sess["title_cleared"] = False
            sess["title_from_clear"] = False
        sess["updated_at"] = datetime.now().isoformat(timespec="seconds")
        _save_chat_sessions_locked()
    _sync_story_store(session_id, title=session_public(sess)["title"])
    return {"session": session_public(sess)}


@app.post("/api/chat/sessions/{session_id}/move")
def api_move_chat_session(session_id: str, req: dict):
    folder_id = (req or {}).get("folder_id") or None
    with CHAT_SESSIONS_LOCK:
        sess = CHAT_SESSIONS.get(session_id)
        if not sess:
            return JSONResponse({"error": "That chat session no longer exists."}, status_code=404)
        if folder_id:
            folder = _get_chat_folder(folder_id)
            if not folder:
                return JSONResponse({"error": "That project folder no longer exists."}, status_code=404)
            if folder.get("mode", "general") != sess.get("mode", "general"):
                return JSONResponse({"error": f"That folder is a {folder.get('mode')} folder — this is a {sess.get('mode')} chat, so it can only go in a {sess.get('mode')} folder."}, status_code=400)
        sess["folder_id"] = folder_id
        sess["updated_at"] = datetime.now().isoformat(timespec="seconds")
        _save_chat_sessions_locked()
    return {"session": session_public(sess)}


@app.delete("/api/chat/sessions/{session_id}")
def api_delete_chat_session(session_id: str, save_artifacts: bool = False):
    """Delete a chat session. The delete dialog defaults to deleting the
    session's created artifacts with it (save_artifacts=false): the
    messages' stored files — preview frames, actual videos, saved last
    frames, clips, uploads and reference images — are removed from disk,
    except any file a surviving message still references. With
    save_artifacts=true the artifact files are kept on disk, so they stay
    listed in Files (the repo's Files views are disk-based)."""
    with CHAT_SESSIONS_LOCK:
        sess = CHAT_SESSIONS.pop(session_id, None)
        if not sess:
            return JSONResponse({"error": "That chat session no longer exists."}, status_code=404)
        _save_chat_sessions_locked()
    _sync_story_store(session_id, delete=True)
    msgs = sess.get("messages", [])
    artifacts = [m for m in msgs if m.get("role") == "assistant" and m.get("media_path") and not m.get("media_deleted")]
    removed = 0
    if not save_artifacts:
        candidates = set()
        for m in msgs:
            candidates |= _message_file_refs(m)
        removed = _delete_unreferenced_files(candidates)
    log_console("CHAT", f"Deleted chat session {session_id} (kept_artifacts={len(artifacts) if save_artifacts else 0}, removed_files={removed})")
    return {"status": "deleted", "deleted_messages": len(msgs),
            "kept_artifacts": len(artifacts) if save_artifacts else 0,
            "removed_artifacts": 0 if save_artifacts else len(artifacts),
            "removed_files": removed}


@app.post("/api/chat/sessions/{session_id}/clear")
def api_clear_chat_session(session_id: str):
    with CHAT_SESSIONS_LOCK:
        sess = CHAT_SESSIONS.get(session_id)
        if not sess:
            return JSONResponse({"error": "That chat session no longer exists."}, status_code=404)
        cleared = list(sess.get("messages", []))
        sess["messages"] = []
        # A cleared session starts over: reset its auto title so the old
        # topic's name doesn't stick to the next topic typed in it. A
        # title the user explicitly renamed (title_locked) is kept.
        if not sess.get("title_locked"):
            sess["title"] = "New chat"
            sess["title_cleared"] = False
            sess["title_from_clear"] = False
        sess["updated_at"] = datetime.now().isoformat(timespec="seconds")
        _save_chat_sessions_locked()
    _sync_story_store(session_id, delete=True)
    candidates = set()
    for m in cleared:
        candidates |= _message_file_refs(m)
    removed = _delete_unreferenced_files(candidates)
    log_console("CHAT", f"Cleared chat session {session_id} (removed_files={removed})")
    return {"status": "cleared", "removed_files": removed}


# --- Chat project folders (tenth batch) --------------------------------------
class ChatFolderReq(BaseModel):
    name: str
    mode: str = "general"


@app.get("/api/chat/folders")
def api_list_chat_folders(mode: str = ""):
    mode = (mode or "").lower()
    with CHAT_SESSIONS_LOCK:
        folders = [_chat_folder_public(f, sum(1 for s in CHAT_SESSIONS.values()
                                              if (s.get("folder_id") or None) == f["id"]))
                   for f in CHAT_FOLDERS if not mode or f.get("mode") == mode]
    folders.sort(key=lambda x: x.get("name", "").lower())
    return {"folders": folders}


@app.post("/api/chat/folders")
def api_create_chat_folder(req: ChatFolderReq):
    mode = (req.mode or "general").lower()
    if mode not in CHAT_SESSION_MODES:
        return JSONResponse({"error": f"Unknown chat category '{mode}'."}, status_code=400)
    name = (req.name or "").strip()[:60]
    if not name:
        return JSONResponse({"error": "Give the project folder a name."}, status_code=400)
    with CHAT_FOLDERS_LOCK:
        if any(f.get("mode") == mode and f.get("name") == name for f in CHAT_FOLDERS):
            return JSONResponse({"error": f"A {mode} project folder named '{name}' already exists."}, status_code=400)
        now = datetime.now().isoformat(timespec="seconds")
        folder = {"id": f"cf-{uuid.uuid4().hex[:12]}", "name": name, "mode": mode,
                  "created_at": now, "updated_at": now}
        CHAT_FOLDERS.append(folder)
        _save_chat_folders_locked()
    log_console("CHAT", f"Created {mode} project folder '{name}' ({folder['id']})")
    return {"folder": _chat_folder_public(folder, 0)}


@app.post("/api/chat/folders/{folder_id}/rename")
def api_rename_chat_folder(folder_id: str, req: ChatFolderReq):
    name = (req.name or "").strip()[:60]
    if not name:
        return JSONResponse({"error": "Give the project folder a name."}, status_code=400)
    with CHAT_FOLDERS_LOCK:
        folder = next((f for f in CHAT_FOLDERS if f.get("id") == folder_id), None)
        if not folder:
            return JSONResponse({"error": "That project folder no longer exists."}, status_code=404)
        if any(f.get("mode") == folder.get("mode") and f.get("name") == name and f.get("id") != folder_id
               for f in CHAT_FOLDERS):
            return JSONResponse({"error": f"A {folder.get('mode')} project folder named '{name}' already exists."}, status_code=400)
        folder["name"] = name
        folder["updated_at"] = datetime.now().isoformat(timespec="seconds")
        _save_chat_folders_locked()
    return {"folder": _chat_folder_public(folder, 0)}


@app.delete("/api/chat/folders/{folder_id}")
def api_delete_chat_folder(folder_id: str):
    """Delete a chat project folder. The chats inside are NOT deleted —
    they become unfiled (folder_id cleared) and stay in the category's
    session list under 'No folder'."""
    with CHAT_FOLDERS_LOCK:
        folder = next((f for f in CHAT_FOLDERS if f.get("id") == folder_id), None)
        if not folder:
            return JSONResponse({"error": "That project folder no longer exists."}, status_code=404)
        CHAT_FOLDERS[:] = [f for f in CHAT_FOLDERS if f.get("id") != folder_id]
        _save_chat_folders_locked()
    moved = 0
    with CHAT_SESSIONS_LOCK:
        for sess in CHAT_SESSIONS.values():
            if (sess.get("folder_id") or None) == folder_id:
                sess["folder_id"] = None
                moved += 1
        _save_chat_sessions_locked()
    log_console("CHAT", f"Deleted project folder {folder_id} — {moved} chat(s) moved to No folder.")
    return {"status": "deleted", "moved_sessions": moved}


# --- Live news / web search (fifth batch) ------------------------------------
@app.get("/api/live-news")
def api_live_news(topic: str = "", limit: int = 10):
    return fetch_live_news(topic=topic, limit=max(1, min(20, limit)))


@app.get("/api/web-search")
def api_web_search(q: str = ""):
    q = (q or "").strip()
    if not q:
        return JSONResponse({"error": "Query required."}, status_code=400)
    if q.startswith(("http://", "https://")):
        return fetch_url_text(q)
    news = fetch_live_news(topic=q, limit=5)
    try:
        results = DDGS().text(q, max_results=5) or []
        web = [{"title": r.get("title", ""), "link": r.get("href", ""), "source": "web search",
                "snippet": r.get("body", "")} for r in results]
    except Exception as e:
        news["errors"].append(f"web search: {e}")
        web = []
    return {"query": q, "news": news["items"], "web": web, "errors": news["errors"]}


# --- Media rename / delete (fifth batch) -------------------------------------
def _rewrite_media_markers(content: str, old: str, new: str) -> str:
    """Rewrite [[IMAGE:...]]/[[VIDEO:...]] marker payloads pointing at
    old so a renamed result still renders from its stored message."""
    def _sub(m):
        try:
            raw = base64.urlsafe_b64decode(m.group(2) + "=" * (-len(m.group(2)) % 4))
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            return m.group(0)
        if payload.get("path") != old:
            return m.group(0)
        payload["path"] = new
        payload["name"] = os.path.basename(new)
        b64 = base64.urlsafe_b64encode(
            json.dumps(payload).encode("utf-8")).decode("ascii")
        return f"[[{m.group(1)}:{b64}]]"
    return re.sub(r"\[\[(IMAGE|VIDEO):([A-Za-z0-9_=\-]+)\]\]",
                  _sub, content or "")


_MEDIA_PATH_KEYS = ("path", "media_path", "video_path", "last_frame_path",
                    "preview_path", "audio_path", "recording_path")


def _rewrite_media_refs(obj, old: str, new: str):
    """Recursively rewrite every stored reference to old -> new in a
    session/message structure: path fields (media_path, ref_images,
    attachments, character_sheets, ref_detection used/skipped, ...),
    sibling display names, and [[IMAGE:]] markers in content."""
    if isinstance(obj, dict):
        renamed_here = False
        for key in _MEDIA_PATH_KEYS:
            if obj.get(key) == old:
                obj[key] = new
                renamed_here = True
        if renamed_here:
            for name_key in ("name", "media_name"):
                if obj.get(name_key) == os.path.basename(old):
                    obj[name_key] = os.path.basename(new)
        for key, value in list(obj.items()):
            if key == "content" and isinstance(value, str):
                obj[key] = _rewrite_media_markers(value, old, new)
            else:
                _rewrite_media_refs(value, old, new)
    elif isinstance(obj, list):
        for item in obj:
            _rewrite_media_refs(item, old, new)


def _load_sheet_registry() -> list:
    try:
        with open(safe_path("data/character_sheets.json"), encoding="utf-8") as f:
            data = json.load(f)
        rows = data.get("character_sheets") if isinstance(data, dict) else data
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def _save_sheet_registry(rows: list):
    path = safe_path("data/character_sheets.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"character_sheets": rows}, f, indent=2)
    os.replace(tmp, path)


def _save_sheet_mappings(mappings: dict):
    mpath = safe_path("data/profile_sheet_audio.json")
    os.makedirs(os.path.dirname(mpath), exist_ok=True)
    tmp = mpath + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(mappings, f, indent=2)
    os.replace(tmp, mpath)


def _rename_media_references(old: str, new: str):
    """Keep every registry pointing at a renamed file: chat sessions
    (incl. markers), media-folder assignments, the character_sheets
    registry (id stays stable) and the profile-sheet audio mapping
    (path key moves; id key already stable)."""
    with CHAT_SESSIONS_LOCK:
        for sess in CHAT_SESSIONS.values():
            _rewrite_media_refs(sess.get("messages", []), old, new)
        _save_chat_sessions_locked()
    with MEDIA_FOLDERS_LOCK:
        moved = {}
        for key, folder_id in list(MEDIA_ASSIGNMENTS.items()):
            if key.endswith(":" + old):
                moved[key[: -len(old)] + new] = folder_id
                del MEDIA_ASSIGNMENTS[key]
        MEDIA_ASSIGNMENTS.update(moved)
        if moved:
            _save_media_folders_locked()
    rows = _load_sheet_registry()
    changed = False
    for row in rows:
        if isinstance(row, dict) and row.get("path") == old:
            row["path"] = new
            row["name"] = os.path.splitext(os.path.basename(new))[0]
            changed = True
    if changed:
        _save_sheet_registry(rows)
    mappings = _sheet_mappings()
    if old in mappings:
        mappings[new] = mappings.pop(old)
        _save_sheet_mappings(mappings)


def _delete_sheet_references(path: str):
    """Deleting a sheet removes its registry row and every audio-mapping
    row for it (path key, registry id key, derived sheet-<stem> key)."""
    rows = _load_sheet_registry()
    kept, removed_ids = [], []
    for row in rows:
        if isinstance(row, dict) and row.get("path") == path:
            if row.get("id"):
                removed_ids.append(str(row["id"]))
        else:
            kept.append(row)
    if len(kept) != len(rows):
        _save_sheet_registry(kept)
    mappings = _sheet_mappings()
    keys = {path, "sheet-" + os.path.splitext(os.path.basename(path))[0],
            *removed_ids}
    if any(k in mappings for k in keys):
        for k in keys:
            mappings.pop(k, None)
        _save_sheet_mappings(mappings)


@app.post("/api/media/rename")
def api_media_rename(req: MediaRenameReq):
    path = (req.path or "").strip()
    new_name = (req.new_name or "").strip()
    if not path or not new_name:
        return JSONResponse({"error": "Path and new name required."}, status_code=400)
    if "/" in new_name or "\\" in new_name or new_name in (".", ".."):
        return JSONResponse({"error": "New name must be a plain filename."}, status_code=400)
    try:
        full = safe_path(path)
    except ValueError:
        return JSONResponse({"error": "Invalid path."}, status_code=400)
    if not os.path.isfile(full):
        return JSONResponse({"error": "That media file no longer exists."}, status_code=404)
    _base, ext = os.path.splitext(os.path.basename(full))
    if not new_name.lower().endswith(ext.lower()):
        new_name = new_name + ext  # extension stays locked; only the name part is edited
    new_rel = os.path.join(os.path.dirname(path), new_name).replace(os.sep, "/")
    try:
        new_full = safe_path(new_rel)
        if os.path.exists(new_full):
            return JSONResponse({"error": "A file with that name already exists."}, status_code=400)
        # Rename keeps the file's timestamps exactly (atime/mtime ns).
        _stamps = {}
        for _src in [full] + [full + suf for suf in (".meta.json", ".thumb")]:
            try:
                _st = os.stat(_src)
                _stamps[_src] = (_st.st_atime_ns, _st.st_mtime_ns)
            except OSError:
                pass
        os.rename(full, new_full)
        for suffix in (".meta.json", ".thumb"):
            if os.path.isfile(full + suffix) and not os.path.exists(new_full + suffix):
                os.rename(full + suffix, new_full + suffix)
        for _src, (_at, _mt) in _stamps.items():
            _dst = new_full + _src[len(full):]
            try:
                os.utime(_dst, ns=(_at, _mt))
            except OSError:
                pass
    except ValueError:
        return JSONResponse({"error": "Invalid path."}, status_code=400)
    _rename_media_references(path, new_rel)
    log_console("FILES", f"Renamed media {path} -> {new_rel}")
    return {"status": "renamed", "path": new_rel, "name": new_name}


@app.post("/api/media/delete")
def api_media_delete(req: MediaDeleteReq):
    path = (req.path or "").strip()
    if not path:
        return JSONResponse({"error": "Path required."}, status_code=400)
    try:
        full = safe_path(path)
    except ValueError:
        return JSONResponse({"error": "Invalid path."}, status_code=400)
    if os.path.isfile(full):
        os.remove(full)
    for suffix in (".meta.json", ".thumb"):
        try:
            if os.path.isfile(full + suffix):
                os.remove(full + suffix)
        except OSError:
            pass
    removed_items = 0
    with CHAT_SESSIONS_LOCK:
        for sess in CHAT_SESSIONS.values():
            kept = []
            for m in sess.get("messages", []):
                # Deleted media: the chat item is removed entirely,
                # no placeholder left behind.
                if m.get("role") == "assistant" and (
                        m.get("media_path") == path
                        or path in _message_preview_paths(m)):
                    removed_items += 1
                    continue
                if m.get("last_frame_path") == path:
                    m["last_frame_path"] = ""
                    m["last_frame_message_id"] = None
                if m.get("video_path") == path:
                    m["video_path"] = ""
                kept.append(m)
            sess["messages"] = kept
        _save_chat_sessions_locked()
    _delete_sheet_references(path)
    # Drop any media-folder assignment for the deleted file.
    with MEDIA_FOLDERS_LOCK:
        kind = media_kind_for_path(path)
        if kind:
            MEDIA_ASSIGNMENTS.pop(_media_folder_key(kind, "workspace", path), None)
            _save_media_folders_locked()
    log_console("FILES", f"Deleted media {path}")
    return {"status": "deleted", "path": path, "removed_chat_items": removed_items}


# --- Files media project folders (tenth batch) -------------------------------
class MediaFolderReq(BaseModel):
    name: str
    kind: str = "image"


class MediaMoveReq(BaseModel):
    item_type: str  # generated | workspace | voice_profile
    item_id: str
    folder_id: str = ""  # empty = No folder


def _media_folder_public(folder: dict) -> dict:
    return {"id": folder["id"], "name": folder.get("name", ""),
            "kind": folder.get("kind", "image"),
            "pinned": bool(folder.get("pinned")),
            "created_at": folder.get("created_at", ""),
            "updated_at": folder.get("updated_at", "")}


@app.get("/api/media/folders")
def api_list_media_folders(kind: str = ""):
    kind = (kind or "").lower()
    if kind in ("", "audio"):
        gather_unfiled_voice_profiles()
    with MEDIA_FOLDERS_LOCK:
        folders = [_media_folder_public(f) for f in MEDIA_FOLDERS
                   if not kind or f.get("kind") == kind]
    return {"folders": folders}


@app.post("/api/media/folders")
def api_create_media_folder(req: MediaFolderReq):
    kind = (req.kind or "image").lower()
    if kind not in MEDIA_KINDS:
        return JSONResponse({"error": f"Unknown media directory '{kind}'."}, status_code=400)
    name = (req.name or "").strip()[:60]
    if not name:
        return JSONResponse({"error": "Give the project folder a name."}, status_code=400)
    with MEDIA_FOLDERS_LOCK:
        if any(f.get("kind") == kind and f.get("name") == name for f in MEDIA_FOLDERS):
            return JSONResponse({"error": f"A {kind} project folder named '{name}' already exists in this directory."}, status_code=400)
        now = datetime.now().isoformat(timespec="seconds")
        folder = {"id": f"mf-{uuid.uuid4().hex[:12]}", "name": name, "kind": kind,
                  "created_at": now, "updated_at": now}
        MEDIA_FOLDERS.append(folder)
        _save_media_folders_locked()
    log_console("FILES", f"Created {kind} project folder '{name}' ({folder['id']}) in Files")
    return {"folder": _media_folder_public(folder)}


@app.post("/api/media/folders/{folder_id}/rename")
def api_rename_media_folder(folder_id: str, req: MediaFolderReq):
    _folder = _get_media_folder(folder_id)
    if folder_id == VOICE_PROFILE_FOLDER_ID or (_folder or {}).get("pinned"):
        return JSONResponse(
            {"error": "The pinned Voice Profile folder cannot be renamed."},
            status_code=400)
    name = (req.name or "").strip()[:60]
    if not name:
        return JSONResponse({"error": "Give the project folder a name."}, status_code=400)
    with MEDIA_FOLDERS_LOCK:
        folder = next((f for f in MEDIA_FOLDERS if f.get("id") == folder_id), None)
        if not folder:
            return JSONResponse({"error": "That project folder no longer exists."}, status_code=404)
        if any(f.get("kind") == folder.get("kind") and f.get("name") == name and f.get("id") != folder_id
               for f in MEDIA_FOLDERS):
            return JSONResponse({"error": f"A {folder.get('kind')} project folder named '{name}' already exists."}, status_code=400)
        folder["name"] = name
        folder["updated_at"] = datetime.now().isoformat(timespec="seconds")
        _save_media_folders_locked()
    return {"folder": _media_folder_public(folder)}


@app.delete("/api/media/folders/{folder_id}")
def api_delete_media_folder(folder_id: str):
    """Delete a Files media project folder. The files inside are NOT
    deleted — they become unfiled (assignment cleared) and stay in the
    directory under 'No folder'. Only the folder itself is removed."""
    _folder = _get_media_folder(folder_id)
    if folder_id == VOICE_PROFILE_FOLDER_ID or (_folder or {}).get("pinned"):
        return JSONResponse(
            {"error": "The pinned Voice Profile folder cannot be deleted."},
            status_code=400)
    with MEDIA_FOLDERS_LOCK:
        folder = next((f for f in MEDIA_FOLDERS if f.get("id") == folder_id), None)
        if not folder:
            return JSONResponse({"error": "That project folder no longer exists."}, status_code=404)
        MEDIA_FOLDERS[:] = [f for f in MEDIA_FOLDERS if f.get("id") != folder_id]
        moved = sum(1 for v in MEDIA_ASSIGNMENTS.values() if v == folder_id)
        for k in [k for k, v in MEDIA_ASSIGNMENTS.items() if v == folder_id]:
            MEDIA_ASSIGNMENTS.pop(k, None)
        _save_media_folders_locked()
    log_console("FILES", f"Deleted media project folder {folder_id} — {moved} file(s) moved to No folder.")
    return {"status": "deleted", "moved_files": moved}


@app.post("/api/media/move")
def api_move_media(req: MediaMoveReq):
    """Move a file in Files → Images / Videos / Audio into a project folder
    of the SAME kind, or out of any folder (folder_id empty = No folder).
    item_type: 'generated' (a created image/video/audio, item_id = its
    workspace path), 'workspace' (a workspace file, item_id = its path),
    or 'voice_profile' (a recording, item_id = its id, audio only). The
    file keeps its name and content — only its folder changes; a workspace
    file's path never moves."""
    folder_id = (req.folder_id or "").strip() or None
    folder = None
    if folder_id:
        folder = _get_media_folder(folder_id)
        if not folder:
            return JSONResponse({"error": "That project folder no longer exists."}, status_code=404)
    item_type = (req.item_type or "").strip()
    item_id = (req.item_id or "").strip()
    if item_type not in ("generated", "workspace", "voice_profile") or not item_id:
        return JSONResponse({"error": "item_type must be generated, workspace or voice_profile, with an item_id."}, status_code=400)
    if item_type == "voice_profile":
        kind = "audio"
        profiles = load_voice_profiles()
        if not any(p.get("id") == item_id for p in profiles):
            return JSONResponse({"error": "That recording no longer exists."}, status_code=404)
        if folder and folder.get("kind") != "audio":
            return JSONResponse({"error": f"That folder is in the {folder.get('kind')} directory — a voice recording can only go in an audio folder."}, status_code=400)
    else:
        kind = media_kind_for_path(item_id)
        if not kind:
            return JSONResponse({"error": "That file isn't an image, video or audio file, so it can't go in a media project folder."}, status_code=400)
        full = resolve_existing(item_id)
        if not full or not os.path.isfile(full):
            return JSONResponse({"error": "That file no longer exists."}, status_code=404)
        if folder and folder.get("kind") != kind:
            return JSONResponse({"error": f"That folder is in the {folder.get('kind')} directory — this is a {kind} file, so it can only go in a {kind} folder."}, status_code=400)
    with MEDIA_FOLDERS_LOCK:
        key = _media_folder_key(kind, item_type, item_id)
        if folder_id:
            MEDIA_ASSIGNMENTS[key] = folder_id
        else:
            MEDIA_ASSIGNMENTS.pop(key, None)
        _save_media_folders_locked()
    return {"status": "moved", "folder_id": folder_id}


# --- Folder movies (tenth batch) ---------------------------------------------
# Join the playable videos of ONE Videos project folder into one movie with
# ffmpeg: each clip normalized to its chosen play length (1280x720,
# H.264/AAC), then concatenated. Runs in a background thread; the movie
# record keeps the spec so a failed join can be retried identically.
class MovieClipReq(BaseModel):
    path: str
    duration_sec: int = 5
    start_sec: float = 0  # starting time in the source video (eleventh batch)


class MovieReq(BaseModel):
    folder_id: str
    title: str = ""
    clips: list[MovieClipReq] = []


def _movie_public(movie: dict) -> dict:
    dims = {}
    if movie.get("video_path"):
        full = resolve_existing(movie["video_path"])
        if full and os.path.isfile(full):
            dims = _ffprobe_dimensions(full) or {}
    return {"id": movie["id"], "folder_id": movie.get("folder_id"),
            "folder_name": movie.get("folder_name", ""), "title": movie.get("title", "Movie"),
            "clips": movie.get("clips", []), "status": movie.get("status", "pending"),
            "video_path": movie.get("video_path"), "error": movie.get("error"),
            "width": dims.get("width"), "height": dims.get("height"),
            "orientation": dims.get("orientation"),
            "total_sec": movie.get("total_sec", 0),
            "created_at": movie.get("created_at", ""), "updated_at": movie.get("updated_at", "")}


_VIDEO_DURATION_CACHE = {}

def _ffprobe_duration(full: str):
    """Real probed duration in seconds, or None. Start-time validation uses
    this -- never a stored length option, which can disagree with the file."""
    try:
        st = os.stat(full)
        key = (full, st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    if key in _VIDEO_DURATION_CACHE:
        return _VIDEO_DURATION_CACHE[key]
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "csv=p=0", full], capture_output=True, text=True, timeout=30)
        dur = float(r.stdout.strip())
    except Exception:
        dur = None
    _VIDEO_DURATION_CACHE[key] = dur
    return dur


def _ffprobe_has_audio(full: str) -> bool:
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a",
                            "-show_entries", "stream=index", "-of", "csv=p=0", full],
                           capture_output=True, text=True, timeout=30)
        return bool(r.stdout.strip())
    except Exception:
        return False


def _run_movie_job(movie_id: str):
    """Background worker: normalize each clip to its chosen length and
    concat with ffmpeg. Fail-closed: any clip that cannot be read, or a
    failed join, marks the movie failed with the reason — never a partial
    movie."""
    with MOVIES_LOCK:
        movie = next((m for m in MOVIES if m.get("id") == movie_id), None)
    if not movie:
        return
    tmpdir = None
    try:
        if shutil.which("ffmpeg") is None:
            raise RuntimeError("ffmpeg is not installed on this server, so the movie could not be joined.")
        tmpdir = os.path.join("/tmp", f"agent-bench-movie-{movie_id}")
        os.makedirs(tmpdir, exist_ok=True)
        seg_files = []
        for i, clip in enumerate(movie["clips"]):
            dur = int(clip["duration_sec"])
            start = float(clip.get("start_sec") or 0)
            full = resolve_existing(clip["path"])
            if not full or not os.path.isfile(full):
                raise RuntimeError(f"Clip '{clip.get('name') or clip['path']}' could not be retrieved, so the movie was not generated from a partial set.")
            seg = os.path.join(tmpdir, f"seg_{i}.mp4")
            vf = ("scale=1280:720:force_original_aspect_ratio=decrease,"
                  "pad=1280:720:(ow-iw)/2:(oh-ih)/2,fps=30,setsar=1,"
                  f"tpad=stop_mode=clone:stop_duration=120,trim=duration={dur},setpts=PTS-STARTPTS[v]")
            if _ffprobe_has_audio(full):
                fc = (f"[0:v]{vf};[0:a]aresample=44100,aformat=channel_layouts=stereo,"
                      f"apad,atrim=duration={dur},asetpts=PTS-STARTPTS[a0];"
                      f"[1:a]atrim=duration={dur},asetpts=PTS-STARTPTS[a1];"
                      "[a0][a1]amix=inputs=2:duration=first:dropout_transition=0[a]")
                cmd = ["ffmpeg", "-y", "-ss", str(start), "-i", full, "-f", "lavfi", "-t", str(dur),
                       "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                       "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
                       "-c:v", "libx264", "-preset", "medium", "-crf", "20",
                       "-c:a", "aac", "-b:a", "128k", seg]
            else:
                fc = (f"[0:v]{vf};[1:a]atrim=duration={dur},asetpts=PTS-STARTPTS[a]")
                cmd = ["ffmpeg", "-y", "-ss", str(start), "-i", full, "-f", "lavfi", "-t", str(dur),
                       "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                       "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
                       "-c:v", "libx264", "-preset", "medium", "-crf", "20",
                       "-c:a", "aac", "-b:a", "128k", seg]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if r.returncode != 0:
                raise RuntimeError(f"Normalizing clip '{clip.get('name') or clip['path']}' failed: {(r.stderr or '').strip()[-300:]}")
            seg_files.append(seg)
        list_path = os.path.join(tmpdir, "list.txt")
        with open(list_path, "w", encoding="utf-8") as f:
            for seg in seg_files:
                f.write(f"file '{seg}'\n")
        slug = re.sub(r"[^a-z0-9_-]", "-", (movie.get("title") or "movie").lower())[:40] or "movie"
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        rel = f"data/videos/movies/{slug}-{stamp}.mp4"
        full_out = safe_path(rel)
        os.makedirs(os.path.dirname(full_out), exist_ok=True)
        r = subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0",
                            "-i", list_path, "-c", "copy", full_out],
                           capture_output=True, text=True, timeout=300)
        if r.returncode != 0 or not os.path.isfile(full_out):
            raise RuntimeError(f"The join failed: {(r.stderr or '').strip()[-300:]}")
        with MOVIES_LOCK:
            m = next((x for x in MOVIES if x.get("id") == movie_id), None)
            if m:
                m["status"] = "ready"
                m["video_path"] = rel
                m["error"] = None
                m["updated_at"] = datetime.now().isoformat(timespec="seconds")
                _save_movies_locked()
        log_console("MEDIA", f"Folder movie ready: {rel} ({movie.get('total_sec')}s, {len(seg_files)} clips).")
    except Exception as e:
        with MOVIES_LOCK:
            m = next((x for x in MOVIES if x.get("id") == movie_id), None)
            if m:
                m["status"] = "failed"
                m["error"] = str(e)[:500]
                m["video_path"] = None
                m["updated_at"] = datetime.now().isoformat(timespec="seconds")
                _save_movies_locked()
        log_console("MEDIA", f"Folder movie {movie_id} failed: {e}")
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)


@app.get("/api/media/movies")
def api_list_movies(folder_id: str = ""):
    with MOVIES_LOCK:
        movies = [_movie_public(m) for m in MOVIES
                  if not folder_id or m.get("folder_id") == folder_id]
    movies.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return {"movies": movies}


@app.post("/api/media/movies")
def api_generate_movie(req: MovieReq):
    folder = _get_media_folder(req.folder_id)
    if not folder:
        return JSONResponse({"error": "That project folder no longer exists."}, status_code=404)
    if folder.get("kind") != "video":
        return JSONResponse({"error": "Movies can only be generated from a Videos project folder."}, status_code=400)
    clips = req.clips or []
    if len(clips) < 2 or len(clips) > 12:
        return JSONResponse({"error": "Pick between 2 and 12 videos to join into a movie."}, status_code=400)
    total = 0
    seen = set()
    spec_clips = []
    for c in clips:
        dur = int(c.duration_sec or 0)
        start = float(c.start_sec or 0)
        if start < 0 or start > 3600:
            return JSONResponse({"error": "Each clip's starting time must be between 0 and 3600 seconds."}, status_code=400)
        if dur < 1 or dur > 30:
            return JSONResponse({"error": "Each clip's play length must be between 1 and 30 seconds."}, status_code=400)
        total += dur
        path = (c.path or "").strip()
        if path in seen:
            return JSONResponse({"error": "Each video can only be selected once in a movie."}, status_code=400)
        seen.add(path)
        if _media_folder_id_for("video", "workspace", path) != req.folder_id:
            return JSONResponse({"error": f"'{os.path.basename(path)}' isn't in the '{folder.get('name')}' folder — a movie only joins videos from its own folder."}, status_code=400)
        full = resolve_existing(path)
        if not full or not os.path.isfile(full):
            return JSONResponse({"error": f"'{os.path.basename(path)}' no longer exists — reopen the movie builder and pick the videos again."}, status_code=404)
        if not path.lower().endswith(VIDEO_EXTS):
            return JSONResponse({"error": f"'{os.path.basename(path)}' doesn't have a playable video yet — only playable videos can be joined."}, status_code=400)
        probed = _ffprobe_duration(full)
        # A start at/past the probed end is clamped by the join (last frame
        # freezes for the clip length) instead of failing; validation here
        # only rejects a start the probed file cannot contain at all when
        # it is wildly beyond it, naming the real probed duration.
        if probed is not None and start > probed + 120:
            return JSONResponse({"error": f"'{os.path.basename(path)}' is {probed:.1f}s long (probed) — pick a starting time before {probed:.1f}s."}, status_code=400)
        spec_clips.append({"path": path, "name": os.path.basename(path), "duration_sec": dur, "start_sec": start})
    if total > 120:
        return JSONResponse({"error": f"The movie would be {total}s long — keep the total at 120s or less (shorten a clip or select fewer videos)."}, status_code=400)
    title = (req.title or "").strip()[:80] or f"{folder.get('name')} movie"
    now = datetime.now().isoformat(timespec="seconds")
    movie = {"id": f"movie-{uuid.uuid4().hex[:12]}", "folder_id": req.folder_id,
             "folder_name": folder.get("name", ""), "title": title,
             "clips": spec_clips, "status": "pending", "video_path": None,
             "error": None, "total_sec": total, "created_at": now, "updated_at": now}
    with MOVIES_LOCK:
        MOVIES.append(movie)
        _save_movies_locked()
    log_console("MEDIA", f"Folder movie requested: '{title}' — joining {len(spec_clips)} video(s) from folder '{folder.get('name')}' ({total}s total).")
    thread = threading.Thread(target=_run_movie_job, args=(movie["id"],), daemon=True)
    thread.start()
    return {"movie": _movie_public(movie), "status": "pending", "total_sec": total}


@app.post("/api/media/movies/{movie_id}/retry")
def api_retry_movie(movie_id: str):
    """Retry a failed (or stalled) folder movie from its stored spec — the
    same source videos, in the same order, each trimmed to the same chosen
    length."""
    with MOVIES_LOCK:
        movie = next((m for m in MOVIES if m.get("id") == movie_id), None)
        if not movie:
            return JSONResponse({"error": "That movie no longer exists."}, status_code=404)
        if movie.get("status") == "ready" and movie.get("video_path"):
            return {"movie": _movie_public(movie), "status": "ready"}
        # Re-validate the sources: a clip deleted or moved since the movie
        # was first requested can't be joined any more.
        for c in movie.get("clips", []):
            full = resolve_existing(c.get("path") or "")
            if not full or not os.path.isfile(full):
                movie["status"] = "failed"
                movie["error"] = f"'{c.get('name')}' no longer has a playable video, so the movie can't be joined from the same clips"
                movie["updated_at"] = datetime.now().isoformat(timespec="seconds")
                _save_movies_locked()
                return {"movie": _movie_public(movie), "status": "failed",
                        "error": movie["error"]}
        movie["status"] = "pending"
        movie["error"] = None
        movie["updated_at"] = datetime.now().isoformat(timespec="seconds")
        _save_movies_locked()
    thread = threading.Thread(target=_run_movie_job, args=(movie_id,), daemon=True)
    thread.start()
    return {"movie": _movie_public(movie), "status": "pending"}



# --- Convert landscape video to portrait 9:16 (Files -> Videos) -------------
_VIDEO_DIMS_CACHE = {}
PORTRAIT_JOBS = {}
PORTRAIT_JOBS_LOCK = threading.Lock()

def _ffprobe_dimensions(full: str):
    """{width,height,orientation} via ffprobe (cached by path+mtime+size),
    honouring rotation metadata, or None when unprobeable."""
    try:
        st = os.stat(full)
        key = (full, st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    if key in _VIDEO_DIMS_CACHE:
        return _VIDEO_DIMS_CACHE[key]
    dims = None
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                            "-show_entries", "stream=width,height:stream_tags=rotate:stream_side_data=rotation",
                            "-of", "json", full], capture_output=True, text=True, timeout=30)
        stream = (json.loads(r.stdout or "{}").get("streams") or [{}])[0]
        w, h = int(stream.get("width") or 0), int(stream.get("height") or 0)
        rot = 0
        try:
            rot = abs(int((stream.get("tags") or {}).get("rotate") or 0))
        except Exception:
            pass
        for sd in stream.get("side_data_list") or []:
            try:
                rot = max(rot, abs(int(sd.get("rotation") or 0)))
            except Exception:
                pass
        if rot in (90, 270):
            w, h = h, w
        if w and h:
            dims = {"width": w, "height": h,
                    "orientation": "portrait" if h > w else ("landscape" if w > h else "square")}
    except Exception:
        dims = None
    _VIDEO_DIMS_CACHE[key] = dims
    return dims

def _ffprobe_codecs(full: str) -> dict:
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                            "stream=codec_type,codec_name,pix_fmt",
                            "-of", "json", full],
                           capture_output=True, text=True, timeout=30)
        streams = json.loads(r.stdout or "{}").get("streams") or []
    except Exception:
        streams = []
    return {"video": next((s.get("codec_name") for s in streams
                           if s.get("codec_type") == "video"), None),
            "pix_fmt": next((s.get("pix_fmt") for s in streams
                             if s.get("codec_type") == "video"), None),
            "audio": next((s.get("codec_name") for s in streams
                           if s.get("codec_type") == "audio"), None)}

def _mp4_is_compliant(full: str) -> bool:
    """Actual MP4: .mp4 container, H.264/yuv420p video, AAC (or no)
    audio, moov before mdat (faststart) -- ffprobe/container
    verified, so a renamed webm/image cannot pass. Used to verify
    Convert-to-portrait and pre-upload conversion output."""
    if not full.lower().endswith(".mp4"):
        return False
    codecs = _ffprobe_codecs(full)
    if codecs["video"] != "h264" or codecs.get("pix_fmt") != "yuv420p" \
            or codecs["audio"] not in (None, "aac"):
        return False
    try:
        with open(full, "rb") as f:
            head = f.read(2_000_000)
        moov, mdat = head.find(b"moov"), head.find(b"mdat")
        return moov != -1 and (mdat == -1 or moov < mdat)
    except OSError:
        return False

class ConvertPortraitReq(BaseModel):
    path: str
    mode: str = "crop"  # crop (center-crop, default) | blur (fit + blurred pad)

def _portrait_job_public(job: dict) -> dict:
    return {k: job.get(k) for k in ("id", "status", "progress", "source_path",
            "video_path", "mode", "width", "height", "error")}

def _run_portrait_job(job_id: str):
    with PORTRAIT_JOBS_LOCK:
        job = PORTRAIT_JOBS.get(job_id)
        if not job:
            return
        job["status"] = "running"
    try:
        full = resolve_existing(job["source_path"])
        if not full or not os.path.isfile(full):
            raise RuntimeError("The source video no longer exists, so it could not be converted.")
        if shutil.which("ffmpeg") is None:
            raise RuntimeError("ffmpeg is not installed on this server, so the video could not be converted to portrait.")
        if job["mode"] == "blur":
            vf = ("split[a][b];[a]scale=720:1280:force_original_aspect_ratio=increase,"
                  "crop=720:1280,boxblur=20:5[bg];"
                  "[b]scale=720:1280:force_original_aspect_ratio=decrease[fg];"
                  "[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v]")
            fc = True
        else:
            vf = ("crop=w='trunc(ih*9/32)*2':h=ih,scale=720:1280,setsar=1")
            fc = False
        out_full = safe_path(job["video_path"])
        os.makedirs(os.path.dirname(out_full), exist_ok=True)
        cmd = ["ffmpeg", "-y", "-i", full]
        if fc:
            cmd += ["-filter_complex", vf, "-map", "[v]"]
        else:
            cmd += ["-vf", vf, "-map", "0:v:0"]
        # One combined pass: portrait 9:16 AND actual MP4 (H.264/yuv420p +
        # AAC, faststart) in the same pass — no second conversion/copy.
        cmd += ["-map", "0:a?", "-c:v", "libx264", "-preset", "medium", "-crf", "20",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                "-progress", "pipe:1", "-nostats", out_full]
        duration = _ffprobe_duration(full) or 0
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        err_lines = []
        def _drain_err():
            for line in proc.stderr:
                err_lines.append(line)
        t = threading.Thread(target=_drain_err, daemon=True); t.start()
        for line in proc.stdout:
            if line.startswith("out_time_ms=") and duration:
                try:
                    pct = min(99, int(int(line.split("=", 1)[1]) / 1_000_000 / duration * 100))
                    with PORTRAIT_JOBS_LOCK:
                        if job_id in PORTRAIT_JOBS:
                            PORTRAIT_JOBS[job_id]["progress"] = pct
                except Exception:
                    pass
        proc.wait(timeout=1800)
        if proc.returncode != 0 or not os.path.isfile(out_full):
            raise RuntimeError("Portrait conversion failed: " + "".join(err_lines).strip()[-300:])
        dims = _ffprobe_dimensions(out_full) or {}
        if dims.get("orientation") != "portrait":
            raise RuntimeError("Portrait conversion did not produce a portrait video.")
        if not _mp4_is_compliant(out_full):
            raise RuntimeError("Portrait conversion did not produce an actual MP4 (H.264/AAC, faststart).")
        # Same Files -> Videos project folder as the source; original untouched.
        fid = _media_folder_id_for("video", "workspace", job["source_path"])
        if fid:
            with MEDIA_FOLDERS_LOCK:
                MEDIA_ASSIGNMENTS[_media_folder_key("video", "workspace", job["video_path"])] = fid
                _save_media_folders_locked()
        try:
            with open(out_full + ".meta.json", "w", encoding="utf-8") as f:
                json.dump({"options": {"view": "Portrait 9:16"}, "label": "Portrait 9:16",
                           "length_label": "Portrait 9:16", "source_path": job["source_path"],
                           "portrait_mode": job["mode"], "format": "mp4",
                           "codecs": "h264/aac"}, f, indent=2)
        except Exception:
            pass
        with PORTRAIT_JOBS_LOCK:
            j = PORTRAIT_JOBS[job_id]
            j.update(status="ready", progress=100, width=dims.get("width"), height=dims.get("height"))
        log_console("MEDIA", f"Converted to portrait ({job['mode']}): {job['source_path']} -> {job['video_path']} ({dims.get('width')}x{dims.get('height')}).")
    except Exception as e:
        with PORTRAIT_JOBS_LOCK:
            if job_id in PORTRAIT_JOBS:
                PORTRAIT_JOBS[job_id].update(status="failed", error=str(e)[:500])
        log_console("MEDIA", f"Portrait conversion {job_id} failed: {e}")

@app.post("/api/videos/convert-portrait")
def api_convert_portrait(req: ConvertPortraitReq):
    """Convert a landscape workspace video to portrait 9:16 (new file,
    original unchanged). Owner-gated in middleware (workspace-writing)."""
    path = (req.path or "").strip()
    mode = (req.mode or "crop").strip().lower()
    if mode not in ("crop", "blur"):
        return JSONResponse({"error": "Portrait mode must be 'crop' (center-crop) or 'blur' (fit with blurred padding)."}, status_code=400)
    if not path.lower().endswith(VIDEO_EXTS):
        return JSONResponse({"error": f"'{os.path.basename(path)}' is not a playable video file."}, status_code=400)
    full = resolve_existing(path)
    if not full or not os.path.isfile(full):
        return JSONResponse({"error": f"'{os.path.basename(path)}' no longer exists — refresh Files and pick the video again."}, status_code=404)
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        return JSONResponse({"error": "ffmpeg/ffprobe is not installed on this server, so the video could not be converted to portrait."}, status_code=400)
    dims = _ffprobe_dimensions(full)
    if not dims:
        return JSONResponse({"error": f"Could not read the dimensions of '{os.path.basename(path)}', so it was not converted."}, status_code=400)
    if dims["orientation"] == "portrait":
        return JSONResponse({"error": f"'{os.path.basename(path)}' is already portrait ({dims['width']}x{dims['height']}) — no conversion needed.",
                             "status": "already_portrait", **dims}, status_code=400)
    stem, _ext = os.path.splitext(path)
    rel = f"{stem}-portrait.mp4"
    n = 2
    while os.path.exists(safe_path(rel)):
        rel = f"{stem}-portrait-{n}.mp4"; n += 1
    job = {"id": f"portrait-{uuid.uuid4().hex[:12]}", "status": "pending", "progress": 0,
           "source_path": path, "video_path": rel, "mode": mode,
           "width": None, "height": None, "error": None}
    with PORTRAIT_JOBS_LOCK:
        PORTRAIT_JOBS[job["id"]] = job
    log_console("MEDIA", f"Portrait conversion requested: {path} ({dims['width']}x{dims['height']}, {mode}) -> {rel}")
    threading.Thread(target=_run_portrait_job, args=(job["id"],), daemon=True).start()
    return {"job": _portrait_job_public(job), "status": "pending"}

@app.get("/api/videos/convert-portrait/{job_id}")
def api_convert_portrait_status(job_id: str):
    with PORTRAIT_JOBS_LOCK:
        job = PORTRAIT_JOBS.get(job_id)
        if not job:
            return JSONResponse({"error": "That portrait conversion job no longer exists."}, status_code=404)
        return {"job": _portrait_job_public(job)}


# --- Import a video file (Files -> Videos) ---------------------------------
# Hoang: import a (landscape) video for later conversion to portrait MP4.
# Streamed to a temp file (large files never load into memory), probed with
# ffprobe, thumbnailed, filed into the chosen Videos project folder. The
# imported file then flows through the existing Convert-to-portrait-MP4
# path like any created clip. Owner-gated.
def _video_import_max_bytes() -> int:
    try:
        mb = float(os.environ.get("VIDEO_IMPORT_MAX_MB") or 2048)
    except Exception:
        mb = 2048
    return int(max(1, mb) * 1024 * 1024)

def _sha256_file(full: str) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(full, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

def _make_video_thumbnail(full: str, duration) -> bool:
    """One JPEG frame beside the video as <file>.thumb (no image extension,
    so it never shows up as a Files -> Images item). Best-effort."""
    if shutil.which("ffmpeg") is None:
        return False
    at = 0.5
    try:
        if duration and float(duration) > 2:
            at = min(1.0, float(duration) / 2)
    except Exception:
        pass
    try:
        r = subprocess.run(["ffmpeg", "-y", "-ss", str(at), "-i", full,
                            "-frames:v", "1", "-vf", "scale=480:-2",
                            "-f", "image2", "-c:v", "mjpeg", full + ".thumb"],
                           capture_output=True, text=True, timeout=120)
        return r.returncode == 0 and os.path.isfile(full + ".thumb") \
            and os.path.getsize(full + ".thumb") > 0
    except Exception:
        return False

@app.get("/api/videos/thumbnail")
def api_video_thumbnail(path: str = ""):
    full = resolve_existing((path or "").strip())
    if not full or not os.path.isfile(full + ".thumb"):
        return JSONResponse({"error": "No thumbnail for that video."}, status_code=404)
    return FileResponse(full + ".thumb", media_type="image/jpeg",
                        headers={"Cache-Control": "no-cache"})

@app.post("/api/videos/import")
async def api_import_video(file: UploadFile = File(...), folder_id: str = Form("")):
    """Import one video file into Files -> Videos (data/videos/), optionally
    into a Videos project folder. Re-importing the identical file returns
    the existing copy (no duplicate); a different file with the same name
    gets a -2/-3 suffix, never an overwrite."""
    name = os.path.basename((file.filename or "").replace("\\", "/")).strip()
    if not name:
        return JSONResponse({"error": "Choose a video file to import."}, status_code=400)
    ext = os.path.splitext(name)[1].lower()
    if ext not in VIDEO_EXTS:
        return JSONResponse({"error": f"'{name}' is not a supported video file. "
                             f"Supported: {', '.join(e[1:] for e in VIDEO_EXTS)}."},
                            status_code=400)
    folder_id = (folder_id or "").strip()
    if folder_id:
        folder = _get_media_folder(folder_id)
        if not folder or folder.get("kind") != "video":
            return JSONResponse({"error": "That Videos project folder no longer exists — refresh Files and pick again."},
                                status_code=400)
    if shutil.which("ffprobe") is None:
        return JSONResponse({"error": "ffprobe is not installed on this server, so the imported video could not be checked."},
                            status_code=400)
    dest_dir = safe_path("data/videos")
    os.makedirs(dest_dir, exist_ok=True)
    tmp_full = os.path.join(dest_dir, f".import-{uuid.uuid4().hex[:12]}{ext}")
    max_bytes = _video_import_max_bytes()
    size = 0
    try:
        with open(tmp_full, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    return JSONResponse({"error": f"'{name}' is larger than the "
                                         f"{max_bytes // (1024 * 1024)} MB import limit "
                                         f"(VIDEO_IMPORT_MAX_MB). Nothing was imported."},
                                        status_code=413)
                out.write(chunk)
        if size == 0:
            return JSONResponse({"error": f"'{name}' is empty — nothing was imported."},
                                status_code=400)
        dims = _ffprobe_dimensions(tmp_full)
        if not dims:
            return JSONResponse({"error": f"'{name}' could not be read as a video "
                                 "(no video stream found) — nothing was imported."},
                                status_code=400)
        duration = _ffprobe_duration(tmp_full)
        # Destination: keep the original name; identical re-import reuses
        # the existing file, a different same-name file gets a suffix.
        stem = os.path.splitext(name)[0]
        rel = f"data/videos/{name}"
        duplicate = False
        if os.path.exists(safe_path(rel)):
            if os.path.getsize(safe_path(rel)) == size and \
                    _sha256_file(safe_path(rel)) == _sha256_file(tmp_full):
                duplicate = True
            else:
                n = 2
                while os.path.exists(safe_path(f"data/videos/{stem}-{n}{ext}")):
                    n += 1
                rel = f"data/videos/{stem}-{n}{ext}"
        dest_full = safe_path(rel)
        if duplicate:
            os.remove(tmp_full)
            tmp_full = None
            dims = _ffprobe_dimensions(dest_full) or dims
            duration = _ffprobe_duration(dest_full) or duration
        else:
            os.replace(tmp_full, dest_full)
            tmp_full = None
        thumb = os.path.isfile(dest_full + ".thumb") or \
            _make_video_thumbnail(dest_full, duration)
        # Sidecar meta: merge with any existing record (never clobber it).
        meta = {}
        try:
            with open(dest_full + ".meta.json", encoding="utf-8") as mf:
                meta = json.load(mf) or {}
        except Exception:
            meta = {}
        meta.update({"imported": True, "original_name": name,
                     "width": dims.get("width"), "height": dims.get("height"),
                     "orientation": dims.get("orientation"),
                     "duration": duration, "size": os.path.getsize(dest_full),
                     "imported_at": datetime.now().isoformat(timespec="seconds")})
        try:
            with open(dest_full + ".meta.json", "w", encoding="utf-8") as mf:
                json.dump(meta, mf, indent=2)
        except Exception:
            pass
        if folder_id:
            with MEDIA_FOLDERS_LOCK:
                MEDIA_ASSIGNMENTS[_media_folder_key("video", "workspace", rel)] = folder_id
                _save_media_folders_locked()
        log_console("MEDIA", f"Imported video: {rel} ({dims.get('width')}x{dims.get('height')} "
                             f"{dims.get('orientation')}, {size} bytes"
                             f"{', already imported — existing copy kept' if duplicate else ''})")
        return {"status": "duplicate" if duplicate else "imported",
                "duplicate": duplicate, "path": rel,
                "name": os.path.basename(rel), "size": os.path.getsize(dest_full),
                "width": dims.get("width"), "height": dims.get("height"),
                "orientation": dims.get("orientation"), "duration": duration,
                "folder_id": folder_id or _media_folder_id_for("video", "workspace", rel),
                "thumbnail_url": ("/api/videos/thumbnail?path=" + rel) if thumb else None,
                "convert_eligible": dims.get("orientation") != "portrait"}
    except Exception as e:
        log_console("MEDIA", f"Video import failed for {name}: {e}")
        return JSONResponse({"error": f"Import of '{name}' failed: {e}"}, status_code=400)
    finally:
        if tmp_full and os.path.exists(tmp_full):
            try:
                os.remove(tmp_full)
            except OSError:
                pass


# --- Director output clear (fifth batch) --------------------------------------
@app.post("/api/director/output/clear")
def api_clear_director_output():
    log_console("DIRECTOR", "Director output cleared.")
    return {"status": "cleared"}


@app.post("/api/director")
def api_director(req: DirectorReq):
    from thirteenth_video import director_goal_blocked, DIRECTOR_MEDIA_GUARD
    _blocked = director_goal_blocked(req.goal)
    if _blocked:
        return JSONResponse({"error": _blocked}, status_code=400)
    global DIRECTOR_RUNS
    DIRECTOR_RUNS += 1
    log_console("DIRECTOR", f"New objective received (auto_approve={req.auto_approve}): {req.goal}")
    agents = list_agents()
    agent_summary = "\n".join(
        f"- {k}: {v['name']} ({v['role']}) tools={v['tools'] or 'all'} model_profile={v['model_profile'] or 'global'}"
        for k, v in agents.items()
    )
    if req.auto_approve:
        mode = ("Writes are saved immediately. Everything you create is live, so you can delegate to the new "
                "sub agents, run tools and launch apps in this same run.")
    else:
        mode = ("Writes are STAGED for user approval and do not exist until approved. Build everything needed, "
                "then tell the user what to approve and how to try it afterwards (Chat tab, Apps tab). "
                "Do not try to run or delegate against files that are still staged.")
    system = DIRECTOR_GUIDE.format(agents=agent_summary) + "\n" + DIRECTOR_MEDIA_GUARD + "\n" + mode
    return StreamingResponse(
        stream_agent_turn("default", [{"role": "user", "content": f"Objective: {req.goal}"}],
                          save_to_chat=False, require_write_approval=not req.auto_approve,
                          extra_system=system),
        media_type="text/event-stream"
    )



# --- Director research / troubleshoot / fix loop ---------------------------
# Hoang: "i need to make the director able to research, troubleshoot code
# issue and fix them like you (muse)". Structured loop in director_loop.py:
# research (live web + code search, sources) -> reproduce -> hypothesis ->
# diff -> approval (or auto-apply) -> backup -> apply -> verify -> iterate,
# rollback from backup. Owner-gated (middleware /api/director/loop),
# secrets never touched, provider failover on quota/unavailable.
def _director_llm_complete(system, user):
    provider, model, temp, base_url, api_key = resolve_engine(get_agent("default"))
    candidates = _failover_candidates(provider, model, temp, base_url, api_key)
    if len(candidates) > 1 and not api_key and provider != "ollama":
        candidates = candidates[1:]
    if not candidates or (not candidates[0]["api_key"] and candidates[0]["provider"] != "ollama"):
        raise RuntimeError("No LLM provider is configured. Set a provider "
                           "key in Engine (or .env), then run the Director loop.")
    notes, tried = [], []
    for idx, cand in enumerate(candidates):
        prov, mdl = cand["provider"], cand["model"]
        url, key, tmp = cand["base_url"], cand["api_key"], cand["temperature"]
        tried.append(f"{PROVIDER_LABELS.get(prov, prov)} ({mdl})")
        try:
            if prov == "genai":
                client = genai.Client(api_key=key, http_options={"api_version": "v1beta", "timeout": MODEL_TIMEOUT * 1000})
                resp = client.models.generate_content(
                    model=mdl, contents=[types.Content(role="user", parts=[types.Part.from_text(text=user)])],
                    config=types.GenerateContentConfig(system_instruction=system, **_temperature_kwargs(tmp)))
                text = (resp.text or "").strip()
            elif prov in OPENAI_COMPAT_PROVIDERS:
                client = _openai_compat_client(prov, key, url)
                resp = client.chat.completions.create(
                    model=mdl, **_temperature_kwargs(tmp),
                    messages=[{"role": "system", "content": system},
                              {"role": "user", "content": user}])
                text = (resp.choices[0].message.content or "").strip()
            elif prov == "claude":
                client = anthropic.Anthropic(api_key=key, base_url=url, timeout=MODEL_TIMEOUT)
                # No temperature: anthropic SDK 2.x rejects the kwarg.
                resp = client.messages.create(model=mdl, max_tokens=4096, system=system,
                                              messages=[{"role": "user", "content": user}])
                text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
            else:
                text = ""
            if not text:
                raise RuntimeError("Empty response from engine.")
            if idx > 0 or notes:
                _keep_switched_provider_active(prov, mdl)
            return text, " ".join(notes)
        except Exception as e:
            kind = classify_provider_error(e)
            if kind in FAILOVER_KINDS and idx < len(candidates) - 1:
                _mark_provider_cooldown(prov, kind)
                nxt = candidates[idx + 1]
                notes.append(_record_provider_switch(prov, mdl, nxt["provider"], nxt["model"], kind))
                continue
            _k, msg = format_provider_error(e, prov, mdl)
            if len(tried) > 1:
                msg += " Auto-switch tried, in order: " + " → ".join(tried) + "."
            raise RuntimeError(_redact_secrets(msg))

def _director_web_research(query):
    """Live web research with sources: pasted URLs fetched, DDGS text/news,
    Google News RSS fallback. Honest empty list on failure."""
    out = []
    for url in URL_RE.findall(query or "")[:2]:
        fetched = fetch_url_text(url)
        if "error" not in fetched:
            out.append({"title": fetched.get("title") or url, "link": url,
                        "source": "pasted URL", "snippet": fetched.get("text", "")[:500]})
    q = re.sub(r"https?://\S+", "", query or "").strip()[:200]
    if q:
        try:
            for r in DDGS().text(q, max_results=5) or []:
                out.append({"title": r.get("title", ""), "link": r.get("href") or r.get("url", ""),
                            "source": "web search", "snippet": r.get("body", "")})
        except Exception as e:
            log_console("DIRECTOR", f"Web search failed: {e}")
        if len(out) < 3:
            try:
                for r in DDGS().news(q, max_results=5) or []:
                    out.append({"title": r.get("title", ""), "link": r.get("url", ""),
                                "source": r.get("source", "news"), "snippet": r.get("body", "")})
            except Exception:
                pass
        if not out:
            news = fetch_live_news(topic=q, limit=5)
            out += [{"title": i["title"], "link": i["link"], "source": i["source"],
                     "snippet": ""} for i in news.get("items", [])]
    seen, deduped = set(), []
    for r in out:
        if r.get("link") and r["link"] not in seen:
            seen.add(r["link"]); deduped.append(r)
    return deduped[:8]

_DIRECTOR_LOOP = None
def _director_loop():
    global _DIRECTOR_LOOP
    if _DIRECTOR_LOOP is None:
        from director_loop import DirectorLoop
        _DIRECTOR_LOOP = DirectorLoop(WORKSPACE_DIR, BASE_DIR, log_console,
                                      _director_llm_complete,
                                      _director_web_research)
    return _DIRECTOR_LOOP

@app.post("/api/director/loop")
def api_director_loop_start(req: DirectorReq):
    from thirteenth_video import director_goal_blocked
    _blocked = director_goal_blocked(req.goal)
    if _blocked:
        return JSONResponse({"error": _blocked}, status_code=400)
    try:
        run = _director_loop().start(
            req.goal, mode=req.mode, target=req.target,
            auto_apply=req.auto_approve, verify_command=req.verify_command,
            max_iterations=req.max_iterations)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    global DIRECTOR_RUNS
    DIRECTOR_RUNS += 1
    log_console("DIRECTOR", f"Loop started ({req.mode}, target={req.target}, "
                            f"auto_apply={req.auto_approve}): {req.goal[:120]}")
    return {"run": _director_loop().public(run)}

@app.get("/api/director/loop")
def api_director_loop_list():
    return {"runs": _director_loop().list_runs()}

@app.get("/api/director/loop/{run_id}")
def api_director_loop_get(run_id: str):
    run = _director_loop().get(run_id)
    if not run:
        return JSONResponse({"error": "Unknown Director run."}, status_code=404)
    return {"run": run}

@app.post("/api/director/loop/{run_id}/{action}")
def api_director_loop_action(run_id: str, action: str):
    loop = _director_loop()
    try:
        if action == "approve":
            run = loop.approve(run_id)
        elif action == "reject":
            run = loop.reject(run_id)
        elif action == "rollback":
            run = loop.rollback(run_id)
        else:
            return JSONResponse({"error": "action must be approve, reject or rollback."},
                                status_code=400)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    record_director_outcome("approved" if action == "approve" else "rejected")
    return {"run": loop.public(run)}



# --- Director as a conversational chat agent --------------------------------
# Hoang: "director also can be like chat agent". Multi-turn sessions
# (one combined General + Director chat in the Chat tab), plain
# answers, research, troubleshoot/fix through the
# existing Director loop with diff approval, Build via the Director guide.
# Tools / code-running / loop are owner-gated; without the owner token the
# Director still answers, with tools disabled and a plain note. Provider
# failover/quota handling is inherited from stream_agent_turn (chat) and
# _director_llm_complete (loop).
DIRECTOR_CHAT_GUIDE = """You are the Director, now also a conversational chat agent.
Answer directly and remember this session's earlier turns. When the user asks
to research, troubleshoot, diagnose or fix a code issue, the system runs the
Director loop (live research with sources, code search, reproduce, proposed
diff, approval, backup, verify, rollback) -- say what you found, never claim
a fix was applied before approval/verification. When asked to build agents,
tools or apps, build/orchestrate them. Never touch secrets/.env/keys. Be
concise, concrete, and honest about what was verified and what was not."""

_DIRECTOR_FIX_RE = re.compile(
    r"(traceback|\b(fix|repair|patch|debug|troubleshoot|diagnose)\b|"
    r"not working|doesn'?t work|is broken|keeps failing|"
    r"\b(422|500|503)\b.*\b(error|failed|failing)\b)", re.I)
_DIRECTOR_RESEARCH_RE = re.compile(
    r"\b(research|look up|search (the )?web|find out|investigate online)\b", re.I)
_DIRECTOR_BUILD_RE = re.compile(
    r"\b(build|create|make)\b[^.]{0,60}\b(agent|app|tool|application)\b", re.I)


def _director_chat_intent(message: str) -> str:
    text = (message or "").strip()
    low = text.lower()
    for prefix, intent in (("fix:", "fix"), ("troubleshoot:", "troubleshoot"),
                           ("research:", "research"), ("build:", "build")):
        if low.startswith(prefix):
            return intent
    if _DIRECTOR_FIX_RE.search(text):
        return "troubleshoot" if re.search(r"\btroubleshoot\b|\bdiagnose\b", low) else "fix"
    if _DIRECTOR_RESEARCH_RE.search(text):
        return "research"
    if _DIRECTOR_BUILD_RE.search(text):
        return "build"
    return "chat"


def _director_chat_turn(session_id, message, history, owner_ok=True,
                        auto_approve=False, target="workspace",
                        verify_command="", media_mode="general",
                        route_reason="Director chat agent.",
                        extra_direction="", translate_target=None):
    """Yield the Director's streamed reply and persist it in the session.

    With translation on, the finished reply is buffered and its
    text translated before it is yielded (and the persisted copy
    swapped to match), so the bubble, session and read-aloud all
    carry the translated text — not only the agent voice.
    """
    if translate_target:
        _raw = "".join(_director_chat_turn(
            session_id, message, history, owner_ok=owner_ok,
            auto_approve=auto_approve, target=target,
            verify_command=verify_command, media_mode=media_mode,
            route_reason=route_reason,
            extra_direction=extra_direction))
        _reply, _translated, _note = translate_reply_text(
            _raw, translate_target, agent_id="director")
        if _note:
            _reply += _note
        if _reply != _raw:
            _replace_last_assistant_text(session_id, _raw.strip(),
                                         _reply.strip())
        if _reply:
            yield _reply
        return
    from thirteenth_video import director_goal_blocked, DIRECTOR_MEDIA_GUARD
    intent = _director_chat_intent(message)
    collected = []

    def emit(text):
        collected.append(text)
        return text

    blocked = director_goal_blocked(message)
    if blocked:
        yield emit(blocked)
    elif intent in ("fix", "troubleshoot", "research") and not owner_ok:
        yield emit(
            "I can research/troubleshoot/fix that through the Director loop, "
            "but code search, running commands and applying fixes are "
            "owner-gated. Set AGENTBENCH_OWNER_TOKEN in .env, recreate, "
            "click 🔑 Owner and enter the same token, then ask again. "
            "Plain questions I can answer right now.")
    elif intent in ("fix", "troubleshoot", "research"):
        context = "\n".join(
            f"{m['role']}: {m['content'][:500]}" for m in history[-6:-1])
        goal = message + (("\n\nConversation context (earlier turns):\n"
                           + context) if context else "")
        try:
            run = _director_loop().start(
                goal, mode=intent, target=target,
                auto_apply=auto_approve, verify_command=verify_command)
        except ValueError as e:
            log_console("ERROR", _redact_secrets(
                f"Director loop could not start: {e}"))
            run = None
        if run is not None:
            global DIRECTOR_RUNS
            DIRECTOR_RUNS += 1
            record_route("director", route_reason, message, outcome="text")
            yield emit(f"🧭 Director {intent} loop started — researching "
                       f"(web + code search)…\n")
            seen_steps = 0
            deadline = time.time() + 900
            while time.time() < deadline:
                current = _director_loop().get(run["id"]) or {}
                steps = current.get("steps") or []
                for step in steps[seen_steps:]:
                    # Provider-switch/error steps are Console-only;
                    # chat carries the Director's final answer.
                    if step.get("kind") in ("provider", "error"):
                        continue
                    yield emit(f"- {step.get('title', '')}\n")
                seen_steps = len(steps)
                if current.get("status") not in ("running", "verifying"):
                    break
                time.sleep(0.5)
            final = _director_loop().get(run["id"]) or {}
            parts = []
            if final.get("hypothesis"):
                parts.append(f"**Hypothesis:** {final['hypothesis']}")
            if final.get("sources"):
                parts.append("**Sources:**\n" + "\n".join(
                    f"- [{s.get('title') or s.get('link')}]({s.get('link')})"
                    for s in final["sources"] if s.get("link")))
            if final.get("diff"):
                parts.append("**Proposed fix diff:**\n```diff\n"
                             + final["diff"][:6000] + "\n```")
            status = final.get("status", "unknown")
            if status == "awaiting_approval":
                parts.append("✋ **Awaiting your approval** — Approve applies "
                             "the fix (backup first) and verifies; Reject "
                             "leaves files unchanged.")
            elif status == "done":
                ver = final.get("verification") or {}
                parts.append("🏁 Director loop done"
                             + (f" — verification exit {ver.get('exit_code')}."
                                if ver else "."))
            elif status == "failed":
                # Real error is in Console + Director Output, not chat.
                log_console("ERROR",
                            "Director loop failed — see Director Output "
                            "for the real error.")
            else:
                parts.append(f"Director loop status: {status}.")
            parts.append(f"[[DIRECTOR_LOOP:{run['id']}]]")
            yield emit("\n\n".join(parts))
    else:
        system = DIRECTOR_CHAT_GUIDE + "\n" + DIRECTOR_MEDIA_GUARD
        if extra_direction:
            system = extra_direction + "\n\n" + system
        if intent == "build":
            agents = list_agents()
            summary = "\n".join(
                f"- {k}: {v['name']} ({v['role']})" for k, v in agents.items())
            system += "\n\n" + DIRECTOR_GUIDE.format(agents=summary)
            system += ("\nWrites are saved immediately." if auto_approve else
                       "\nWrites are STAGED for user approval.")
        if not owner_ok:
            system += ("\nTools are disabled for this turn (owner token not "
                       "entered): answer from knowledge/session only and say "
                       "so if a tool would be needed.")
        # Director plain chat shares the Chat provider path, so it gets
        # the same exact default when every selected provider limits
        # out / is temporarily unavailable (persisted below like any
        # Director reply). The fix/research loop above keeps its own
        # status/Director Output handling.
        for chunk in stream_agent_turn(
                "director", history, save_to_chat=False,
                require_write_approval=not auto_approve,
                extra_system=system, allow_tools=owner_ok,
                chat_default_on_exhaustion=True):
            yield emit(chunk)
    text = "".join(collected).strip()
    if text:
        append_session_message(session_id, {
            "role": "assistant", "content": text, "agent_id": "director",
            "route_reason": route_reason, "media_mode": media_mode})
        CHAT_HISTORY.append({"role": "assistant", "content": text})


@app.post("/api/director/chat")
def api_director_chat(req: DirectorChatReq):
    """Conversational Director: session created only on first submit."""
    message = (req.message or "").strip()
    if not message:
        return JSONResponse({"error": "Message required."}, status_code=400)
    if req.target not in ("workspace", "repo"):
        return JSONResponse({"error": "target must be 'workspace' or 'repo'."},
                            status_code=400)
    if req.session_id:
        sess = get_chat_session(req.session_id)
        if not sess or sess.get("mode") not in ("general", "director"):
            return JSONResponse(
                {"error": "That chat session no longer exists — "
                          "start a new chat."}, status_code=404)
    elif req.fresh_session:
        sess = create_chat_session("general")
    else:
        sess = resolve_chat_session("general")
    session_id = sess["id"]
    append_session_message(session_id, {
        "role": "user", "content": message, "media_mode": "general",
        "agent_id": "director"})
    sess = get_chat_session(session_id) or sess
    history = [{"role": m["role"], "content": m["content"]}
               for m in sess.get("messages", [])
               if m.get("role") in ("user", "assistant")][-20:]
    log_console("DIRECTOR", f"Director chat ({session_id}): {message[:120]}")
    return StreamingResponse(
        _director_chat_turn(session_id, message, history, owner_ok=True,
                            auto_approve=req.auto_approve,
                            target=req.target,
                            verify_command=req.verify_command,
                            media_mode="general"),
        media_type="text/event-stream",
        headers={"X-Routed-Agent": "director",
                 "X-Routed-Agent-Name": "Director",
                 "X-Route-Reason": "Director chat agent.",
                 "X-Chat-Session": session_id})


@app.post("/api/director/approvals/{approval_id}/approve")
def api_approve_file(approval_id: str):
    ap = PENDING_APPROVALS.get(approval_id)
    if not ap:
        return {"status": "error", "message": "Approval request not found."}
    if ap["status"] != "pending":
        return {"status": ap["status"], "filename": ap["path"]}
    ok, msg = apply_approval(ap)
    if not ok:
        return {"status": "error", "message": msg, "filename": ap["path"]}
    ap["status"] = "approved"
    record_director_outcome("approved")
    log_console("DIRECTOR", f"User APPROVED {ap['kind']}: {ap['path']}")
    return {"status": "approved", "filename": ap["path"]}


@app.post("/api/director/approvals/{approval_id}/reject")
def api_reject_file(approval_id: str):
    ap = PENDING_APPROVALS.get(approval_id)
    if not ap:
        return {"status": "error", "message": "Approval request not found."}
    ap["status"] = "rejected"
    record_director_outcome("rejected")
    log_console("DIRECTOR", f"User REJECTED {ap['kind']}: {ap['path']}")
    return {"status": "rejected", "filename": ap["path"]}


@app.get("/api/packages")
def api_packages():
    """Project folders: which agent/tools/data/models form one app."""
    seed_workspace_structure()
    pkgs = [{k: v for k, v in p.items() if k != "dir"}
            for p in load_capability_packages()]
    return {"packages": pkgs, "projects": pkgs}


@app.get("/api/agents")
def api_get_agents():
    # Thirteenth batch pruning: Media Studio does image/video/audio/story,
    # so removed media agents never render even if stale files remain.
    from thirteenth_video import REMOVED_AGENT_IDS, agent_label
    pkgs = {}
    for p in load_capability_packages():
        for a in p["agents"]:
            pkgs[a["id"]] = p
    return {k: {**v, "label": agent_label(k), "path": agent_project_rel(k),
                "package": ({"id": pkgs[k]["id"], "name": pkgs[k]["name"],
                             "kind": pkgs[k]["kind"],
                             "app": pkgs[k]["app"],
                             "project_dir": pkgs[k]["project_dir"],
                             "data_dir": pkgs[k]["data_dir"],
                             "models_dir": pkgs[k]["models_dir"]}
                            if k in pkgs else None)}
            for k, v in list_agents().items() if k not in REMOVED_AGENT_IDS}


@app.post("/api/agents")
def api_save_agent(req: AgentReq):
    aid = req.id.strip().lower()
    from thirteenth_video import REMOVED_AGENT_IDS
    if aid in REMOVED_AGENT_IDS:
        return {"status": "error", "message": "That media agent was removed — Media Studio handles image/video/audio/story and voice profiles."}
    if not SLUG_RE.match(aid):
        return {"status": "error", "message": "Agent ID must be lowercase letters, digits, '-' or '_'."}
    # Preserve the existing avatar when the edit form does not send one.
    existing = {}
    try:
        with open(agent_existing_path(aid), encoding="utf-8") as f:
            existing = json.load(f)
    except Exception:
        existing = {}
    icon, color = agent_avatar(aid, {
        "avatar_icon": req.avatar_icon or existing.get("avatar_icon"),
        "avatar_color": req.avatar_color or existing.get("avatar_color"),
    })
    data = {"name": req.name, "role": req.role, "tools": req.tools,
            "model_profile": req.model_profile.strip(),
            "avatar_icon": icon, "avatar_color": color,
            **{k: existing[k] for k in ("avatar_character", "avatar_color_name",
                                         "avatar_accessory") if k in existing}}
    write_workspace_file(agent_project_rel(aid), json.dumps(data, indent=2))
    log_console("AGENTS", f"Saved agent profile: {req.name} ({aid})")
    return {"status": "saved", "agents": list_agents()}


@app.post("/api/agents/{aid}/avatar")
def api_save_agent_avatar(aid: str, req: AgentAvatarReq):
    """Change one agent's avatar icon/colour. Owner-gated in middleware
    (workspace-writing); persisted in the agent's project file so it survives
    restarts, and the Sankey bar colour follows avatar_color."""
    aid = aid.strip().lower()
    from thirteenth_video import REMOVED_AGENT_IDS
    if aid in REMOVED_AGENT_IDS or not SLUG_RE.match(aid):
        return JSONResponse({"error": "Unknown agent."}, status_code=404)
    path = agent_existing_path(aid)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return JSONResponse({"error": "Unknown agent."}, status_code=404)
    if data.get("removed"):
        return JSONResponse({"error": "Unknown agent."}, status_code=404)
    icon = req.avatar_icon.strip()
    color = req.avatar_color.strip().lower()
    if icon and icon not in AGENT_AVATAR_ICONS:
        return JSONResponse({"error": "Pick an avatar icon from the choices shown."},
                            status_code=400)
    if color and color not in AGENT_AVATAR_COLORS:
        return JSONResponse({"error": "Pick an avatar colour from the choices shown."},
                            status_code=400)
    if req.avatar_character and req.avatar_character not in AGENT_AVATAR_CHARACTERS:
        return JSONResponse({"error": "Pick a character: bot, owl, fox, cat, astronaut or wizard."}, status_code=400)
    if req.avatar_accessory and req.avatar_accessory not in AGENT_AVATAR_ACCESSORIES:
        return JSONResponse({"error": "Pick an accessory: none, sunglasses, headset, cap or star."}, status_code=400)
    if req.avatar_color_name and req.avatar_color_name not in AGENT_AVATAR_COLOR_NAMES:
        return JSONResponse({"error": "Pick a colour from the choices shown."}, status_code=400)
    cur_icon, cur_color = agent_avatar(aid, data)
    if req.reset_avatar:
        for k in ("avatar_character", "avatar_color_name", "avatar_accessory"):
            data.pop(k, None)
        full = agent_avatar_full(aid, {})
        data["avatar_icon"] = full["icon"]; data["avatar_color"] = full["color"]
    else:
        if req.avatar_character:
            data["avatar_character"] = req.avatar_character
            icon = AGENT_AVATAR_CHARACTERS[req.avatar_character]
        if req.avatar_accessory:
            data["avatar_accessory"] = req.avatar_accessory
        if req.avatar_color_name:
            data["avatar_color_name"] = req.avatar_color_name
            color = AGENT_AVATAR_COLOR_NAMES[req.avatar_color_name]
        data["avatar_icon"] = icon or cur_icon
        data["avatar_color"] = color or cur_color
    write_workspace_file(agent_project_rel(aid), json.dumps(data, indent=2))
    refresh_agents()
    log_console("AGENTS", f"Avatar updated: {aid} {data['avatar_icon']} {data['avatar_color']}")
    return {"status": "saved", "agent_id": aid,
            "avatar_icon": data["avatar_icon"], "avatar_color": data["avatar_color"],
            "avatar": agent_avatar_full(aid, data),
            "agents": list_agents()}


@app.get("/api/models")
def api_model_profiles():
    out = []
    for name, (p, pid) in sorted(model_profile_paths().items()):
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            out.append({"name": name, "provider": d.get("provider"),
                        "model": current_model(
                            str(d.get("provider") or "").strip().lower(),
                            str(d.get("model") or "")),
                        "project": pid,
                        "path": os.path.relpath(p, WORKSPACE_DIR).replace(os.sep, "/")})
        except Exception:
            continue
    return {"profiles": out}


@app.get("/api/tools")
def api_custom_tools():
    from thirteenth_video import REMOVED_TOOL_NAMES, tool_label
    return {"tools": [{"name": k, "description": v["description"],
                       "package": v.get("package"),
                       "label": tool_label(k)}
                      for k, v in load_dynamic_tools().items()
                      if k not in REMOVED_TOOL_NAMES]}


@app.get("/api/files")
def api_get_files():
    """Root listing of the LIVE seeded workspace (host ./workspace).

    One pruned walk: heavy/runtime trees (app venvs, node_modules,
    .twelfth, .logs) are never descended, meta is built only for
    listed files, and ffprobe runs only for data/ videos (capped).
    Previously this walked/stat-ed every file in a 30k-file bind
    mount and the file list capped out inside node_modules before
    data/tools were reached, so localhost Files rendered empty
    while Apps/Engine listed fine. Root category folders are
    always reported, even when empty."""
    seed_workspace_structure()
    seed_builtin_apps()
    seed_mark_lviii_placeholder()
    seed_mark_lviii_config_template()
    files = []
    folders = []
    folder_meta = {}
    meta = {}
    truncated = False
    probes = 0
    for root, dirs, names in os.walk(WORKSPACE_DIR):
        dirs[:] = sorted(d for d in dirs if d not in FILES_PRUNE_DIRS)
        rel_root = os.path.relpath(root, WORKSPACE_DIR).replace(os.sep, "/")
        if rel_root != ".":
            folders.append(rel_root)
            ts = file_timestamp_info(root)
            folder_meta[rel_root] = {"timestamp": ts["timestamp"],
                                     "timestamp_display": ts["timestamp_display"],
                                     "created_at": ts["created_at"]}
        for name in sorted(names):
            full = os.path.join(root, name)
            rel = rel_of(full)
            if len(files) >= 10000:
                truncated = True
                continue
            files.append(rel)
            try:
                st = os.stat(full)
                ts = file_timestamp_info(full)
                meta[rel] = {"size": st.st_size, "mtime": int(st.st_mtime),
                             "host_path": host_workspace_rel(rel),
                             "container_path": WORKSPACE_DIR.rstrip("/") + "/" + rel,
                             "secret": is_secret_workspace_rel(rel),
                             "writable": os.access(full, os.W_OK),
                             "timestamp": ts["timestamp"],
                             "timestamp_display": ts["timestamp_display"],
                             "created_at": ts["created_at"],
                             "folder_id": _media_folder_id_for(
                                 media_kind_for_path(rel) or "", "workspace", rel)}
                if media_kind_for_path(rel) == "video" and \
                        rel.startswith("data/") and probes < 200:
                    probes += 1
                    meta[rel].update(_ffprobe_dimensions(full) or {})
                    meta[rel]["duration"] = _ffprobe_duration(full)
                    if os.path.isfile(full + ".thumb"):
                        meta[rel]["thumbnail_url"] = "/api/videos/thumbnail?path=" + rel
                    try:
                        with open(full + ".meta.json", encoding="utf-8") as _mf:
                            _vm = json.load(_mf) or {}
                        meta[rel]["imported"] = bool(_vm.get("imported"))
                        # Stored clip record for Files refine / View
                        # actual: its own preview frame + options.
                        meta[rel]["preview_path"] = _vm.get("preview_path") or ""
                        meta[rel]["options"] = _vm.get("options") or {}
                        meta[rel]["prompt"] = _vm.get("prompt") or ""
                        if _vm.get("duration"):
                            meta[rel]["duration"] = _vm["duration"]
                    except Exception:
                        pass
            except OSError:
                pass
    files.sort()
    for cat in CATEGORIES:  # root always lists, even if a dir is empty
        if cat not in folders:
            folders.append(cat)
    gather_unfiled_voice_profiles()
    with MEDIA_FOLDERS_LOCK:
        media_folders = [dict(f) for f in MEDIA_FOLDERS]
        media_assignments = dict(MEDIA_ASSIGNMENTS)
    return {"files": files, "categories": CATEGORIES,
            "truncated": truncated,
            "workspace_seed_notice": _WORKSPACE_SEED_NOTICE,
            "workspace_path": WORKSPACE_DIR,
            "host_workspace_path": "./workspace",
            "workspace_rel_prefix": "workspace",
            "workspace_root": WORKSPACE_DIR,
            "structure": sorted(CATEGORIES.keys()),
            "parity_note": ("Structure/features match preview; "
                            "media/sessions stay in preview."),
            "workspace_file_count": len(files),
            "folders": sorted(folders), "folder_meta": folder_meta, "meta": meta,
            "media_folders": media_folders, "media_assignments": media_assignments}


@app.get("/api/files/content/{path:path}")
def api_get_file_content(path: str, request: _Request):
    """Read a text workspace file for the Files editor (binary files: 415)."""
    try:
        rel = "/".join(clean_parts(path))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    full = resolve_existing(rel)
    if not full or not os.path.isfile(full):
        return JSONResponse({"error": "not found"}, status_code=404)
    if is_secret_workspace_rel(rel_of(full)) and not owner_token_ok(request):
        # Owner-authenticated localhost Files/IDE may edit the live
        # workspace copy (workspace/apps/Mark-LVIII/config/
        # api_keys.json); unauthenticated/LAN callers never see it.
        return JSONResponse(
            {"error": "Secret config: enter the Owner token to edit "
                      + host_workspace_rel(rel_of(full)) + " here, "
                      "or set keys in the app GUI / .env / Engine.",
             "owner_gate": "token_required", "secret": True,
             "host_path": host_workspace_rel(rel_of(full))},
            status_code=403)
    try:
        with open(full, "r", encoding="utf-8") as f:
            content = f.read()
    except (UnicodeDecodeError, OSError):
        return JSONResponse({"error": "That file is not a text file."}, status_code=415)
    ts = file_timestamp_info(full)
    return {"path": rel_of(full), "host_path": host_workspace_rel(rel_of(full)),
            "container_path": full, "secret": is_secret_workspace_rel(rel_of(full)),
            "content": content,
            "timestamp": ts["timestamp"], "timestamp_display": ts["timestamp_display"],
            "created_at": ts["created_at"]}


@app.post("/api/files/save")
def api_save_file(req: SaveFileReq):
    """Save (create or overwrite) a text workspace file from the Files editor."""
    # Same 60,000-character limit the preview enforces (its saveFile schema):
    # it backs the GitLab "Copy into the local workspace" cap, so a copy can
    # never silently truncate a file.
    if len(req.content) > 60000:
        return JSONResponse({"error": "That file is over the local workspace's 60,000-character file limit."}, status_code=400)
    try:
        rel = normalize_rel(req.path)
        write_workspace_file(rel, req.content)
        return {"status": "saved", "path": rel}
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.post("/api/gitlab")
def api_gitlab_relay(req: GitLabRelayReq):
    """Same-origin relay for the GitLab Files source (ninth batch).

    The eighth batch's direct browser fetch to a GitLab instance is
    CORS-blocked in the embedded preview, so the browser calls this endpoint
    instead and the server forwards one request to {instance}/api/v4{path}
    with the PRIVATE-TOKEN header. GitLab's status/body are returned
    unchanged (including 401/404); the token is never stored or logged here
    — it arrives per-request and is forwarded only to that instance.
    """
    from urllib.parse import urlparse
    instance = (req.instance or "").strip()
    token = (req.token or "").strip()
    method = (req.method or "GET").strip().upper()
    path = req.path or ""
    response_kind = (req.response_kind or "json").strip().lower()
    if not instance or len(instance) > 300:
        return JSONResponse({"error": "Enter a GitLab instance URL, for example https://gitlab.com."}, status_code=400)
    if not token or len(token) > 512:
        return JSONResponse({"error": "Enter a Personal Access Token."}, status_code=400)
    if method not in ("GET", "PUT"):
        return JSONResponse({"error": "Only GET and PUT are relayed to GitLab."}, status_code=400)
    if response_kind not in ("json", "raw"):
        return JSONResponse({"error": "response_kind must be json or raw."}, status_code=400)
    if not path or len(path) > 4000:
        return JSONResponse({"error": "Enter a GitLab API path."}, status_code=400)
    if req.body is not None and len(req.body) > 262144:
        return JSONResponse({"error": "That request body is too large to relay to GitLab."}, status_code=400)
    try:
        parsed = urlparse(instance)
    except Exception:
        return JSONResponse({"error": f"{instance} isn't a valid URL. Enter the GitLab instance URL, for example https://gitlab.com."}, status_code=400)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return JSONResponse({"error": f"{instance} isn't a valid URL. Enter the GitLab instance URL, for example https://gitlab.com."}, status_code=400)
    if parsed.username or parsed.password:
        return JSONResponse({"error": "The instance URL must not contain a username or password."}, status_code=400)
    if _gitlab_host_is_private(parsed.hostname):
        return JSONResponse({"error": f"{parsed.hostname} is a private or local address — the instance must be publicly reachable (for example https://gitlab.com); nothing was connected."}, status_code=400)
    if (not path.startswith("/") or "//" in path or "://" in path or "\\" in path
            or ".." in path.split("/")):
        return JSONResponse({"error": "That GitLab API path is not allowed through the relay."}, status_code=400)
    base = parsed.scheme + "://" + parsed.netloc + parsed.path.rstrip("/")
    url = base + "/api/v4" + path
    proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or \
        os.environ.get("http_proxy") or os.environ.get("HTTP_PROXY")
    verify = os.environ.get("SSL_CERT_FILE") or True
    headers = {"PRIVATE-TOKEN": token, "Accept": "application/json"}
    if req.body is not None:
        headers["Content-Type"] = "application/json"
    try:
        r = httpx.request(method, url, headers=headers, content=req.body,
                          timeout=25.0, follow_redirects=True, trust_env=False,
                          proxy=proxy or None, verify=verify)
    except Exception as e:
        return JSONResponse({"error": f"Couldn't reach {base} — the Agent Bench server's relay request failed before GitLab answered ({e}). Check the instance URL is correct and the instance is publicly reachable; nothing was connected."}, status_code=502)
    if len(r.content) > GITLAB_RELAY_MAX_RESPONSE_BYTES:
        return JSONResponse({"error": "GitLab's response was larger than 16 MB — too large to relay."}, status_code=502)
    next_page = (r.headers.get("x-next-page") or "").strip() or None
    content_type = r.headers.get("content-type") or ""
    if response_kind == "raw":
        return {"ok": True, "status": r.status_code, "next_page": next_page,
                "content_type": content_type, "body_text": None,
                "body_base64": base64.b64encode(r.content).decode("ascii")}
    return {"ok": True, "status": r.status_code, "next_page": next_page,
            "content_type": content_type,
            "body_text": r.content.decode("utf-8", errors="replace"),
            "body_base64": None}


@app.post("/api/upload")
async def api_upload(file: UploadFile = File(...)):
    rel = "data/" + os.path.basename(file.filename)
    dest = safe_path(rel)
    with open(dest, "wb") as f:
        f.write(await file.read())
    log_console("FILES", f"Uploaded file: {rel}")
    return {"status": "ok"}


@app.get("/api/images")
def api_images():
    items = []
    for p, mt in image_snapshot().items():
        try:
            size = os.path.getsize(p)
        except OSError:
            size = 0
        rel = rel_of(p)
        ts = file_timestamp_info(p)
        dims = _ffprobe_dimensions(p) or {}
        items.append({"path": rel, "width": dims.get("width"), "height": dims.get("height"),
                      "orientation": dims.get("orientation"), "name": os.path.basename(p), "size": size,
                      "mtime": mt // 1_000_000_000, "v": mt,
                      "timestamp": ts["timestamp"], "timestamp_display": ts["timestamp_display"],
                      "created_at": ts["created_at"],
                      "folder_id": _media_folder_id_for("image", "workspace", rel)})
    items.sort(key=lambda i: i["v"], reverse=True)
    with MEDIA_FOLDERS_LOCK:
        folders = [dict(f) for f in MEDIA_FOLDERS if f.get("kind") == "image"]
    for f in folders:
        f["item_count"] = sum(1 for it in items if (it.get("folder_id") or None) == f["id"])
    return {"images": items, "folders": folders}


@app.get("/api/image/{path:path}")
def api_image(path: str):
    full = resolve_existing(path)
    if not full or not os.path.isfile(full) or not full.lower().endswith(IMAGE_EXTS):
        return JSONResponse({"error": "not found"}, status_code=404)
    # 'sandbox' stops scripts in SVGs from running if the file is opened directly
    return FileResponse(full, headers={"Content-Security-Policy": "sandbox", "Cache-Control": "no-cache"})


@app.get("/api/preview/{path:path}")
def api_preview(path: str):
    """Serve workspace media inline so browser audio/video players can stream it."""
    full = resolve_existing(path)
    if not full or not os.path.isfile(full):
        return JSONResponse({"error": "not found"}, status_code=404)
    ext = os.path.splitext(full)[1].lower()
    media_types = {
        ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg",
        ".m4a": "audio/mp4", ".aac": "audio/aac", ".flac": "audio/flac",
        ".opus": "audio/ogg", ".mp4": "video/mp4", ".webm": "video/webm",
        ".mov": "video/quicktime", ".m4v": "video/mp4", ".mpeg": "video/mpeg",
        ".mpg": "video/mpeg", ".mkv": "video/x-matroska", ".avi": "video/x-msvideo",
        ".wmv": "video/x-ms-wmv", ".flv": "video/x-flv", ".3gp": "video/3gpp",
        ".ogv": "video/ogg", ".ts": "video/mp2t", ".m2ts": "video/mp2t"
    }
    media_type = media_types.get(ext)
    if ext == ".webm" and "/audio/" in ("/" + rel_of(full).replace("\\", "/") + "/"):
        # .webm is ambiguous: recordings under data/audio/ are audio.
        media_type = "audio/webm"
    if not media_type:
        return JSONResponse({"error": "unsupported media type"}, status_code=415)
    return FileResponse(full, media_type=media_type)


@app.get("/api/download/{path:path}")
def api_download(path: str, request: _Request):
    full = resolve_existing(path)
    if not full or not os.path.isfile(full):
        return JSONResponse({"error": "not found"}, status_code=404)
    if is_secret_workspace_rel(rel_of(full)) and not owner_token_ok(request):
        return JSONResponse({"error": "Secret config: Owner token required."},
                            status_code=403)
    return FileResponse(full, filename=os.path.basename(full), content_disposition_type="attachment")


@app.delete("/api/files/{filename:path}")
def api_delete_file(filename: str):
    full = resolve_existing(filename)
    if full and os.path.isfile(full):
        rel = rel_of(full)
        repair_workspace_permissions(full)
        try:
            os.remove(full)
        except OSError as exc:
            return JSONResponse(
                {"error": str(workspace_os_error(rel, "delete", exc))},
                status_code=400)
        log_console("FILES", f"Deleted file: {rel}")
    return {"status": "deleted"}


# ---- apps ----
@app.get("/api/apps")
def api_list_apps():
    return {"apps": list_apps_info(), "port_range": [APP_PORTS[0], APP_PORTS[-1]]}


@app.post("/api/apps/{name}/rename")
def api_rename_app(name: str, body: dict = None):
    """Rename an app folder (preview parity). Owner-gated by middleware
    path rules for /api/apps writes; never overwrites, stops backend."""
    new = str((body or {}).get("new_name") or "").strip()
    if not new or "/" in new or "\\" in new or new in (".", ".."):
        return JSONResponse({"error": "Invalid new app name."}, status_code=400)
    try:
        src = _app_dir(name)
    except ValueError:
        return JSONResponse({"error": "Invalid app name."}, status_code=400)
    if not os.path.isdir(src):
        return JSONResponse({"error": "App not found."}, status_code=404)
    dest = os.path.join(APPS_DIR, new)
    if os.path.exists(dest):
        return JSONResponse({"error": f"An app named {new} already exists."},
                            status_code=409)
    try:
        app_stop(name)
    except Exception:
        pass
    os.rename(src, dest)
    log_console("APPS", f"Renamed app {name} -> {new}")
    return {"status": "renamed", "name": new, "apps": list_apps_info()}


@app.post("/api/apps/{name}/run")
def api_run_app(name: str):
    return {"message": app_start(name)}


@app.post("/api/apps/{name}/stop")
def api_stop_app(name: str):
    return {"message": app_stop(name)}


@app.get("/api/apps/{name}/logs")
def api_app_logs(name: str):
    return {"logs": tool_manage_app("logs", name)}


@app.get("/api/apps/{name}/frontend")
def api_app_frontend(name: str):
    """What the Apps viewer can run live for this app.

    Static apps: their real index.html, served at /apps/<name>/.
    Server apps: their stored front-end if one exists (index.html in the
    app folder, or the page embedded in main.py); otherwise the main.py
    source, with an honest note that the Python backend is not live in
    the browser -- the process itself runs under uvicorn on its port
    when the user runs it locally, as the original app already does.
    """
    try:
        d = _app_dir(name)
    except ValueError:
        return JSONResponse({"error": "Invalid app name."}, status_code=400)
    if not os.path.isdir(d):
        return JSONResponse({"error": "App not found."}, status_code=404)
    kind = "server" if os.path.exists(os.path.join(d, "main.py")) else (
        "static" if os.path.exists(os.path.join(d, "index.html")) else "empty")
    running = _is_running(name)
    main_py = ""
    if os.path.isfile(os.path.join(d, "main.py")):
        try:
            with open(os.path.join(d, "main.py"), "r", encoding="utf-8", errors="replace") as f:
                main_py = f.read()
        except Exception:
            main_py = ""
    has_main = os.path.exists(os.path.join(d, "main.py"))
    has_front = os.path.exists(os.path.join(d, "index.html"))
    return {"name": name, "kind": kind, "type": kind, "running": running,
            "port": RUNNING_APPS[name]["port"] if running else None,
            "has_main_py": has_main,
            "has_frontend": has_front,
            "hybrid": bool(has_main and has_front),
            "frontend_url": f"/apps/{name}/" if has_front else None,
            "viewer_url": (f"/api/apps/{name}/backend/proxy/" if has_main
                           else f"/apps/{name}/" if has_front else None),
            "main_py": main_py[:6000],
            "backend_live": kind == "server" and running}


@app.get("/apps/{name}")
def app_static_root(name: str):
    return RedirectResponse(f"/apps/{name}/")


@app.get("/apps/{name}/{path:path}")
def app_static(name: str, path: str = ""):
    try:
        base = _app_dir(name)
        full = safe_path(f"apps/{name}/{path or 'index.html'}")
    except ValueError:
        return JSONResponse({"error": "bad path"}, status_code=400)
    if os.path.isdir(full):
        full = os.path.join(full, "index.html")
    if not os.path.isfile(full) or not full.startswith(base):
        return JSONResponse({"error": "not found"}, status_code=404)
    _base_name = os.path.basename(full).lower()
    if _base_name in ("api_keys.json", "engine_config.json", "token.json",
                 "client_secrets.json") or \
            _base_name.startswith(".env"):
        return JSONResponse({"error": "not found"}, status_code=404)
    # Hybrid app opened via the static path: send the document to the
    # backend proxy so its buttons call main.py same-origin. Assets
    # (js/css/img) still serve directly; only HTML documents redirect.
    if full.lower().endswith((".html", ".htm")) and \
            os.path.exists(os.path.join(base, "main.py")):
        _rel = os.path.relpath(full, base).replace(os.sep, "/")
        _target = f"/api/apps/{name}/backend/proxy/" + \
            ("" if _rel == "index.html" else _rel)
        return RedirectResponse(_target)
    return FileResponse(full)


@app.get("/api/console")
def api_console():
    return {"logs": CONSOLE_LOGS}


@app.post("/api/console/clear")
def api_clear_console():
    CONSOLE_LOGS.clear()
    return {"status": "cleared"}


@app.get("/api/engine")
def api_get_engine():
    p = ENGINE_CONFIG["provider"]
    return {
        "provider": p,
        "base_url": ENGINE_CONFIG["urls"].get(p, ""),
        "model": ENGINE_CONFIG["models"].get(p) or ENGINE_CONFIG["model"],
        "temperature": _engine_temperature(p),
        "temperatures": {prov: _engine_temperature(prov)
                         for prov in VALID_PROVIDERS},
        "has_key": bool(ENGINE_CONFIG["keys"].get(p)),
        "urls": ENGINE_CONFIG["urls"],
        "models": ENGINE_CONFIG["models"],
        "keys_status": {k: bool(v) for k, v in ENGINE_CONFIG["keys"].items()},
        # One slot per provider, each with its own key/model/base URL.
        "providers": _engine_slots_status(),
        "failover": _failover_status(),
        "local_fallback": {"enabled": _local_fallback_enabled(),
                           "image_video_app": "media_studio",
                           "audio_app": "voice_studio",
                           "media_studio_present": _local_app_exists("media_studio"),
                           "voice_studio_present": _local_app_exists("voice_studio")},
        "config_path": ENGINE_CONFIG_PATH,
    }


@app.post("/api/engine")
def api_set_engine(req: EngineReq):
    p = req.provider.strip().lower()
    if p not in VALID_PROVIDERS:
        return JSONResponse(status_code=400, content={
            "error": f"Unknown provider '{req.provider}'. Choose one of: "
                     + ", ".join(VALID_PROVIDERS) + "."})
    slot = PROVIDER_SLOTS[p]
    if req.failover_order is not None:
        order = [x.strip().lower() for x in req.failover_order.split(",")
                 if x.strip()]
        # Removed providers in a pasted old order are dropped, not an
        # error; genuinely unknown ids still refuse plainly.
        order = [x for x in order if x not in REMOVED_ENGINE_PROVIDERS]
        unknown = [x for x in order if x not in VALID_PROVIDERS]
        if unknown:
            return JSONResponse(status_code=400, content={
                "error": "Unknown provider(s) in failover order: "
                         + ", ".join(unknown) + ". Choose from: "
                         + ", ".join(VALID_PROVIDERS) + "."})
        ENGINE_CONFIG["failover_order"] = list(dict.fromkeys(order))
    if req.failover_enabled is not None:
        ENGINE_CONFIG["failover_enabled"] = bool(req.failover_enabled)
    if req.local_fallback_enabled is not None:
        ENGINE_CONFIG["local_fallback_enabled"] = bool(req.local_fallback_enabled)
    if req.base_url.strip():
        ENGINE_CONFIG["urls"][p] = req.base_url.strip()
    elif p == "custom" and not ENGINE_CONFIG["urls"].get(p):
        return JSONResponse(status_code=400, content={
            "error": f"{slot['label']} needs a base URL "
                     "(CUSTOM_AI_BASE_URL in .env, or type it in this "
                     "slot) before it can be applied."})
    ENGINE_CONFIG["provider"] = p
    deprecated_warning = None
    if req.model.strip():
        _repl = deprecated_model_replacement(p, req.model.strip())
        if _repl:
            deprecated_warning = (
                f"Deprecated model {req.model.strip()} was removed; "
                f"{_repl} was applied instead.")
            log_console("ENGINE", deprecated_warning)
        ENGINE_CONFIG["models"][p] = _repl or req.model.strip()
    ENGINE_CONFIG["model"] = ENGINE_CONFIG["models"].get(p, "")
    if "temperature" in req.model_fields_set:
        # Only this engine changes; every other engine keeps its own.
        ENGINE_CONFIG["temperatures"][p] = _clean_temperature(req.temperature)
    _sync_active_temperature()
    if req.clear_key:
        ENGINE_CONFIG["keys"][p] = "ollama" if p == "ollama" else ""
    elif req.api_key.strip():
        ENGINE_CONFIG["keys"][p] = req.api_key.strip()
    persisted = _save_engine_config_file()
    has_key = bool(ENGINE_CONFIG["keys"].get(p))
    warning = deprecated_warning
    if slot["key_required"] and not has_key:
        warning = (f"Settings applied, but no API key is set for {slot['label']} yet — "
                   "paste a key in its slot and Apply again.")
    elif slot["env_key"] and clean_env(slot["env_key"]) and (req.api_key.strip() or req.clear_key):
        warning = (f"Applied for this run and saved, but {slot['env_key']} is set in the "
                   "environment (.env) and wins on restart — update .env to change it permanently.")
    elif not persisted:
        warning = ("Settings applied for this server run, but could not be "
                   "saved to disk; they will reset on restart. Set "
                   "AGENTBENCH_ENGINE_CONFIG to a writable path to persist.")
    if deprecated_warning and warning and deprecated_warning not in warning:
        warning = deprecated_warning + " " + warning
    log_console("ENGINE", f"Applied provider={p}, model={ENGINE_CONFIG['model']}, "
                          f"temperature[{p}]={_engine_temperature(p) if _engine_temperature(p) is not None else 'unset'}, "
                          f"has_key={has_key}, persisted={persisted}")
    return {"status": "updated", "provider": p, "model": ENGINE_CONFIG["model"],
            "temperature": _engine_temperature(p),
            "temperatures": {prov: _engine_temperature(prov)
                             for prov in VALID_PROVIDERS},
            "base_url": ENGINE_CONFIG["urls"].get(p, ""), "has_key": has_key,
            "keys_status": {k: bool(v) for k, v in ENGINE_CONFIG["keys"].items()},
            "providers": _engine_slots_status(),
            "failover": _failover_status(),
            "local_fallback_enabled": _local_fallback_enabled(),
            "persisted": persisted, "warning": warning}


@app.post("/api/engine/failover")
def api_set_engine_failover(req: EngineFailoverReq):
    """Save failover settings WITHOUT changing the active provider
    (preview parity: toggling/reordering failover is not an Apply)."""
    if req.failover_priorities is not None:
        prio = {}
        for prov, val in (req.failover_priorities or {}).items():
            prov = str(prov).strip().lower()
            if prov in REMOVED_ENGINE_PROVIDERS:
                continue
            if prov not in VALID_PROVIDERS:
                return JSONResponse(status_code=400, content={
                    "error": f"Unknown provider '{prov}' in failover "
                             "priorities. Choose from: "
                             + ", ".join(VALID_PROVIDERS) + "."})
            try:
                val = int(val)
            except (TypeError, ValueError):
                return JSONResponse(status_code=400, content={
                    "error": f"Failover priority for {prov} must be a "
                             f"whole number 1-{len(VALID_PROVIDERS)}."})
            if not 1 <= val <= len(VALID_PROVIDERS):
                return JSONResponse(status_code=400, content={
                    "error": f"Failover priority for {prov} must be "
                             f"1-{len(VALID_PROVIDERS)} (1 = tried first)."})
            prio[prov] = val
        if len(set(prio.values())) != len(prio):
            return JSONResponse(status_code=400, content={
                "error": "Each engine needs its own failover priority — "
                         "two engines cannot share the same number."})
        order = sorted(prio, key=lambda p: prio[p])
        order += [p for p in VALID_PROVIDERS if p not in order]
        ENGINE_CONFIG["failover_order"] = order
    elif req.failover_order is not None:
        order = [x.strip().lower() for x in req.failover_order.split(",")
                 if x.strip()]
        order = [x for x in order if x not in REMOVED_ENGINE_PROVIDERS]
        unknown = [x for x in order if x not in VALID_PROVIDERS]
        if unknown:
            return JSONResponse(status_code=400, content={
                "error": "Unknown provider(s) in failover order: "
                         + ", ".join(unknown) + ". Choose from: "
                         + ", ".join(VALID_PROVIDERS) + "."})
        ENGINE_CONFIG["failover_order"] = list(dict.fromkeys(order))
    if req.failover_enabled is not None:
        ENGINE_CONFIG["failover_enabled"] = bool(req.failover_enabled)
    if req.local_fallback_enabled is not None:
        ENGINE_CONFIG["local_fallback_enabled"] = bool(req.local_fallback_enabled)
    persisted = _save_engine_config_file()
    log_console("ENGINE", "Failover settings saved: enabled="
                          f"{ENGINE_CONFIG['failover_enabled']}, order="
                          f"{','.join(_failover_order())}, active unchanged "
                          f"({ENGINE_CONFIG['provider']}).")
    return {"status": "updated", "provider": ENGINE_CONFIG["provider"],
            "failover": _failover_status(),
            "local_fallback_enabled": _local_fallback_enabled(),
            "providers": _engine_slots_status(), "persisted": persisted}


@app.post("/api/engine/models")
def api_list_models(req: ModelsReq):
    p = req.provider.strip().lower()
    if p not in VALID_PROVIDERS:
        return JSONResponse(status_code=400, content={
            "error": f"Unknown provider '{req.provider}'. Choose one of: "
                     + ", ".join(VALID_PROVIDERS) + "."})
    slot = PROVIDER_SLOTS[p]
    key = req.api_key.strip() or ENGINE_CONFIG["keys"].get(p, "")
    url = req.base_url.strip() or ENGINE_CONFIG["urls"].get(p, "")
    models = []
    try:
        if slot["kind"] == "genai":
            if not key:
                return {"models": [],
                        "model_presets": without_deprecated_models(
                            p, MODEL_PRESETS.get(p, []))[0],
                        "error": "Enter a Gemini API key first."}
            client = genai.Client(api_key=key, http_options={"api_version": "v1beta"})
            for m in client.models.list():
                name = getattr(m, "name", "")
                if name.startswith("models/"):
                    name = name.split("/", 1)[1]
                actions = getattr(m, "supported_actions", []) or []
                if not actions or "generateContent" in actions:
                    models.append(name)
        elif slot["kind"] == "claude":
            if not key:
                return {"models": [],
                        "model_presets": without_deprecated_models(
                            p, MODEL_PRESETS.get(p, []))[0],
                        "error": "Enter an Anthropic API key first."}
            client = anthropic.Anthropic(api_key=key, base_url=url or "https://api.anthropic.com")
            resp = client.models.list()
            models = [m.id for m in resp.data]
        elif p == "ollama":
            target = (url or "http://host.docker.internal:11434").rstrip("/")
            if target.endswith("/v1"):
                target = target[:-3]
            r = httpx.get(f"{target}/api/tags", timeout=5.0)
            r.raise_for_status()
            models = [m["name"] for m in r.json().get("models", [])]
        else:
            # OpenAI-compatible slots. OpenRouter's model catalog is
            # public, so its live list works before a key is pasted.
            if slot["key_required"] and not key and p != "openrouter":
                return {"models": [], "error": f"Enter a {slot['label']} API key first."}
            if p == "custom" and not url:
                return {"models": [], "error": f"Enter the {slot['label']} base URL first."}
            client = _openai_compat_client(p, key, url)
            resp = client.models.list()
            ids = [m.id for m in resp.data]
            if p == "openrouter":
                # Free models first (free-tier Engine), then the rest.
                models = sorted(ids, key=lambda i: (
                    0 if (i.endswith(":free") or i == "openrouter/free")
                    else 1, i))
            else:
                models = sorted(ids)
        models, removed_deprecated = without_deprecated_models(p, models)
        log_console(
            "ENGINE",
            f"Fetched {len(models)} model(s) for {p}"
            + (f"; removed {removed_deprecated} deprecated model(s)"
               if removed_deprecated else ""))
        return {"models": models,
                "removed_deprecated": removed_deprecated,
                "model_details": [{"id": m, "cost": model_cost_info(p, m)}
                                  for m in models]}
    except Exception as e:
        _kind, _msg = format_provider_error(e, p, ENGINE_CONFIG["models"].get(p, ""))
        log_console("ENGINE", _redact_secrets(f"Model fetch failed for {p}: {e}"))
        return {"models": [], "error": _msg if _kind else _redact_secrets(str(e)),
                "error_kind": _kind}



# --- Engine credit / free-tier / usage check ------------------------------
# Static published terms live in PROVIDER_CAPABILITIES[*]["credit"].
# Only OpenRouter exposes a balance/usage read with the normal API
# key; the rest honestly report dashboard-only (never invent a balance).
def _fmt_usd(v):
    try:
        return f"${float(v):,.4f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return str(v)


@app.post("/api/engine/credit")
def api_engine_credit(req: ModelsReq):
    p = req.provider.strip().lower()
    if p not in VALID_PROVIDERS:
        return JSONResponse(status_code=400, content={
            "error": f"Unknown provider '{req.provider}'. Choose one of: "
                     + ", ".join(VALID_PROVIDERS) + "."})
    credit = PROVIDER_CAPABILITIES.get(p, {}).get("credit", {})
    base = {"provider": p, "credit": credit, "live": False, "lines": []}
    if not credit.get("live_check"):
        base["note"] = ("No live balance check with a normal API key for "
                        "this provider — see the free-tier / credit / "
                        "usage notes in Capability details.")
        return base
    key = req.api_key.strip() or ENGINE_CONFIG["keys"].get(p, "")
    if not key:
        return {**base, "error": f"Enter/save a {PROVIDER_LABELS.get(p, p)} "
                                 "API key first, then check credit."}
    url = (req.base_url.strip() or ENGINE_CONFIG["urls"].get(p, "")
           or PROVIDER_SLOTS[p]["default_url"]).rstrip("/")
    if not url.startswith(("https://", "http://")):
        return {**base, "error": "Base URL must start with https:// "
                                 "(or http:// for a local endpoint)."}
    headers = {"Authorization": f"Bearer {key}"}
    lines = []
    try:
        if p == "openrouter":
            r = httpx.get(f"{url}/key", headers=headers, timeout=10.0)
            r.raise_for_status()
            d = (r.json() or {}).get("data") or {}
            lines.append(f"Key usage: {_fmt_usd(d.get('usage', 0))} total · "
                         f"{_fmt_usd(d.get('usage_daily', 0))} today · "
                         f"{_fmt_usd(d.get('usage_weekly', 0))} this week · "
                         f"{_fmt_usd(d.get('usage_monthly', 0))} this month")
            if d.get("limit") is not None:
                lines.append(f"Per-key credit limit: {_fmt_usd(d['limit'])}"
                             f" · remaining: {_fmt_usd(d.get('limit_remaining'))}")
            else:
                lines.append("Per-key credit limit: none set on this key")
            lines.append("Free tier account: "
                         + ("yes" if d.get("is_free_tier") else "no"))
            fm = d.get("free_model_daily_requests")
            if isinstance(fm, dict) and fm:
                lines.append("Free-model requests today: "
                             + ", ".join(f"{k}={v}" for k, v in fm.items()))
            # Account balance needs a management/admin key; a 403 here is
            # expected for a normal key and is reported, not hidden.
            try:
                rc = httpx.get(f"{url}/credits", headers=headers, timeout=10.0)
                if rc.status_code == 200:
                    cd = (rc.json() or {}).get("data") or {}
                    total = float(cd.get("total_credits") or 0)
                    used = float(cd.get("total_usage") or 0)
                    lines.append(f"Account credits: {_fmt_usd(total - used)} "
                                 f"available ({_fmt_usd(total)} bought, "
                                 f"{_fmt_usd(used)} used)")
                else:
                    lines.append("Account credit balance: not readable with "
                                 "this key (needs an OpenRouter management/"
                                 "admin key) — see openrouter.ai Credits.")
            except Exception:
                lines.append("Account credit balance: check failed — see "
                             "openrouter.ai Credits.")
    except Exception as e:
        _kind, _msg = format_provider_error(e, p, "")
        log_console("ENGINE", _redact_secrets(
            f"Credit check failed for {p}: {e}"))
        return {**base, "error": _msg if _kind else
                _redact_secrets(f"Credit check failed: {e}")}
    log_console("ENGINE", f"Credit/usage checked for {p} (live)")
    return {**base, "live": True, "lines": lines}


# --- Story hooks (Engine/failover LLM + country-voice TTS) -----------------
def _story_llm_call(prompt: str, images: list = None) -> str:
    """Story text via the configured Engine providers with the same
    quota/transient failover as Chat (switch detail Console-only).
    Reference/sheet images are vision input for genai / OpenAI-compat
    slots. Raises RuntimeError('no_provider_configured: ...') when no
    slot can be called, 'providers_unavailable: ...' when the whole
    chain limits out (Story then falls back to structured scenes; the
    exact all-out wording is Chat-only), else 'provider_error: ...'."""
    provider, model, temp, base_url, api_key = resolve_engine(get_agent("default"))
    candidates = _failover_candidates(provider, model, temp, base_url, api_key)
    keyless = ("ollama", "custom")
    if len(candidates) > 1 and not api_key and provider not in keyless:
        candidates = candidates[1:]
    candidates = [c for c in candidates if c["model"]
                  and (c["api_key"] or c["provider"] in keyless)]
    if not candidates:
        raise RuntimeError(
            "no_provider_configured: no Engine provider slot has a "
            "model + key/endpoint configured")
    loaded = []
    for img in (images or [])[:6]:
        full = resolve_existing(img.get("path") or "")
        if not full or not os.path.isfile(full):
            continue
        mime = {".png": "image/png", ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg", ".gif": "image/gif",
                ".webp": "image/webp"}.get(os.path.splitext(full)[1].lower())
        if not mime:
            continue
        try:
            with open(full, "rb") as f:
                data = f.read(MAX_ATTACHMENT_BYTES + 1)
        except OSError:
            continue
        if len(data) > MAX_ATTACHMENT_BYTES:
            continue
        loaded.append({"name": img.get("name") or os.path.basename(full),
                       "mime_type": mime, "data": data,
                       "data_b64": base64.b64encode(data).decode("ascii")})
    tried, last_kind, last_msg = [], None, ""
    for idx, cand in enumerate(candidates):
        prov, mdl = cand["provider"], cand["model"]
        key, url = cand["api_key"], cand["base_url"]
        tried.append(f"{PROVIDER_LABELS.get(prov, prov)} ({mdl})")
        try:
            if prov == "genai":
                client = genai.Client(api_key=key, http_options={
                    "api_version": "v1beta", "timeout": MODEL_TIMEOUT * 1000})
                parts = [types.Part.from_text(text=prompt)]
                for i, x in enumerate(loaded):
                    parts.append(types.Part.from_text(
                        text=f"Story source image {i + 1}: {x['name']}"))
                    parts.append(types.Part.from_bytes(
                        data=x["data"], mime_type=x["mime_type"]))
                resp = client.models.generate_content(
                    model=mdl,
                    contents=[types.Content(role="user", parts=parts)],
                    config=types.GenerateContentConfig(**_temperature_kwargs(cand["temperature"])))
                text = (resp.text or "").strip()
            elif prov in OPENAI_COMPAT_PROVIDERS:
                client = _openai_compat_client(prov, key, url)
                content = [{"type": "text", "text": prompt}]
                for i, x in enumerate(loaded):
                    content.append({"type": "text", "text":
                                    f"Story source image {i + 1}: {x['name']}"})
                    content.append({"type": "image_url", "image_url": {
                        "url": f"data:{x['mime_type']};base64,{x['data_b64']}"}})
                resp = client.chat.completions.create(
                    model=mdl, **_temperature_kwargs(cand["temperature"]),
                    messages=[{"role": "user", "content": content}])
                text = (resp.choices[0].message.content or "").strip()
            elif prov == "claude":
                client = anthropic.Anthropic(api_key=key, base_url=url,
                                             timeout=MODEL_TIMEOUT)
                content = [{"type": "text", "text": prompt}]
                for i, x in enumerate(loaded):
                    content.append({"type": "text",
                                    "text": f"Story source image {i + 1}: {x['name']}"})
                    content.append({"type": "image", "source": {
                        "type": "base64", "media_type": x["mime_type"],
                        "data": x["data_b64"]}})
                # No temperature: anthropic SDK 2.x rejects the kwarg.
                resp = client.messages.create(
                    model=mdl, max_tokens=4096,
                    messages=[{"role": "user", "content": content}])
                text = "".join(b.text for b in resp.content
                               if getattr(b, "type", "") == "text").strip()
            else:
                continue
            if not text:
                raise RuntimeError("Empty response from engine.")
            if idx > 0 or prov != provider:
                _keep_switched_provider_active(prov, mdl)
            log_console("STORY", f"Story text via [{prov}] model={mdl}"
                                 + (f" with {len(loaded)} vision image(s)"
                                    if loaded else ""))
            return text
        except Exception as e:
            kind = classify_provider_error(e)
            last_kind = kind
            _k, last_msg = format_provider_error(e, prov, mdl)
            if kind in FAILOVER_KINDS and idx < len(candidates) - 1:
                _mark_provider_cooldown(prov, kind)
                nxt = candidates[idx + 1]
                _record_provider_switch(prov, mdl, nxt["provider"],
                                        nxt["model"], kind)
                continue
            break
    detail = _redact_secrets(
        last_msg + (" Auto-switch tried, in order: " + " → ".join(tried)
                    if len(tried) > 1 else ""))
    if last_kind in FAILOVER_KINDS:
        raise RuntimeError("providers_unavailable: " + detail)
    raise RuntimeError("provider_error: " + detail)


def _story_server_tts(text: str, voice_id: str) -> str:
    """Synchronous country/server-voice narration via the same speech
    job machinery as the agent voice (exact/nearest/language-only
    labelled, no silent substitute). Returns the audio rel path."""
    info, problem = resolve_media_voice(voice_id)
    if problem:
        raise RuntimeError(problem)
    info = info or {}
    raw = (voice_id or "").strip()
    server_voice, persona = "", "default"
    if raw.startswith("server:voice:"):
        spec = raw[len("server:voice:"):]
        prov, sep, name = spec.partition(":")
        if not sep or prov not in ("edge", "azure"):
            prov, name = "", spec
        rec = find_catalog_voice(prov, name)
        if not rec:
            raise RuntimeError(f"Unknown server voice '{name}'.")
        server_voice = f"{rec['provider']}:{name}"
    elif raw.startswith("server:nearest:"):
        _loc, _, spec = raw[len("server:nearest:"):].partition(":")
        prov, sep, name = spec.partition(":")
        if not sep or prov not in ("edge", "azure"):
            prov, name = "", spec
        rec = find_catalog_voice(prov, name)
        if not rec:
            raise RuntimeError(f"Unknown server voice '{name}'.")
        server_voice = f"{rec['provider']}:{name}"
    elif raw.lower() in ("aria", "helio", "default",
                         "server:aria", "server:helio", "server:default"):
        persona = raw.lower().split(":")[-1]
    locale = info.get("locale") or "en-US"
    gender = info.get("gender") or ("male" if persona == "helio"
                                    else "female")
    job_id = uuid.uuid4().hex[:12]
    job = {"id": job_id, "status": "pending", "text": text,
           "profile_id": None, "profile_name": None,
           "voice_id": persona, "voice_label": info.get("label", raw),
           "server_voice": server_voice, "gender": gender,
           "locale": locale, "accent_locale": locale,
           "session_id": "", "folder_id": "", "agent_id": "tts",
           "audio_path": None, "error": None,
           "created_at": datetime.now().strftime("%H:%M:%S")}
    with SPEECH_JOBS_LOCK:
        SPEECH_JOBS[job_id] = job
    _run_speech_job(job_id)
    with SPEECH_JOBS_LOCK:
        done = dict(SPEECH_JOBS.get(job_id) or {})
    if done.get("status") != "ready" or not done.get("audio_path"):
        raise RuntimeError(done.get("error")
                           or "Server voice synthesis failed.")
    return done["audio_path"]


# --- Twelfth batch registration -------------------------------------------
try:
    from twelfth_backend import register_twelfth as _register_twelfth
    from twelfth_voice_story import register_voice_story as _register_voice_story
    _tw12_ctx = {
        "WORKSPACE_DIR": WORKSPACE_DIR, "APPS_DIR": APPS_DIR,
        "safe_path": safe_path, "rel_of": rel_of, "log_console": log_console,
        "RUNNING_APPS": RUNNING_APPS, "BACKEND_STATES": BACKEND_STATES,
        "APP_PORTS": APP_PORTS,
        "clean_env": clean_env, "load_voice_profiles": load_voice_profiles,
        "save_voice_profiles": save_voice_profiles,
        "create_chat_session": create_chat_session,
        "record_media_session": record_media_session,
        "resolve_media_session": resolve_media_session,
        "story_source_inventory": story_source_inventory,
        "merged_character_sheets": merged_character_sheets,
        "story_in_chat_sessions": True,
        "llm_call": _story_llm_call,
        "server_tts": _story_server_tts,
        "validate_voice": resolve_media_voice,
        "owner_token": _owner_token_value(),
        "engine_keys": lambda: dict(ENGINE_CONFIG.get("keys") or {}),
        "require_owner": lambda req: (None if owner_token_ok(req)
                                      else owner_gate_response()),
        "MEDIA_FOLDERS": MEDIA_FOLDERS,
        "MEDIA_ASSIGNMENTS": MEDIA_ASSIGNMENTS,
        "save_media_folders": _save_media_folders_locked,
        "engine_provider": lambda: ENGINE_CONFIG.get("provider", ""),
        # Quota/token errors in Story are named plainly in its notice.
        "format_provider_error": lambda e: format_provider_error(
            e, ENGINE_CONFIG.get("provider", ""), ENGINE_CONFIG.get("model", ""))[1],
    }
    try:
        from voice_runners import make_voice_runners
        _tw12_ctx.update(make_voice_runners(clean_env, WORKSPACE_DIR, log_console))
    except Exception as _ve:
        log_console("AUDIO", f"Voice runner wiring failed: {_ve}")
    _register_twelfth(app, _tw12_ctx)
    _register_voice_story(app, _tw12_ctx)
    # Frontend-contract aliases for the /api/twelfth/* routes.
    def _alias(old, new):
        # Alias EVERY method registered for old (GET+POST file, sheet
        # mapping, app-data CRUD...). Returning after the first route left
        # POST sheet-mapping / PUT app-data as 405s.
        for _r in list(app.router.routes):
            if getattr(_r, "path", None) == old:
                app.router.add_api_route(new, _r.endpoint, methods=list(_r.methods or ["GET"]))
    for _old, _new in [
        ("/api/twelfth/ide/scopes", "/api/ide/scopes"),
        ("/api/twelfth/ide/files", "/api/ide/files"),
        ("/api/twelfth/ide/file", "/api/ide/file"),
        ("/api/twelfth/ide/terminal/run", "/api/ide/run"),
        ("/api/twelfth/ide/terminal/jobs/latest", "/api/ide/jobs/latest"),
        ("/api/twelfth/ide/terminal/jobs/{job_id}", "/api/ide/jobs/{job_id}"),
        ("/api/twelfth/ide/terminal/jobs/{job_id}/cancel", "/api/ide/jobs/{job_id}/cancel"),
        ("/api/twelfth/ide/terminal/complete", "/api/ide/complete"),
        ("/api/twelfth/ide/pip/reset", "/api/ide/reset-packages"),
        ("/api/twelfth/ide/clear-python-cache", "/api/ide/clear-python-cache"),
        ("/api/twelfth/ide/pip/install", "/api/ide/install-requirements"),
        ("/api/twelfth/ide/create", "/api/ide/create"),
        ("/api/twelfth/ide/delete", "/api/ide/delete"),
        ("/api/twelfth/ide/rename", "/api/ide/rename"),
        ("/api/twelfth/ide/run-file", "/api/ide/run-file"),
        ("/api/twelfth/ide/terminal/history", "/api/ide/history"),
        ("/api/twelfth/apps/import/git", "/api/apps/import"),
        ("/api/twelfth/apps/import/zip", "/api/apps/import/zip"),
        ("/api/twelfth/apps/{name}/backend/start", "/api/apps/{name}/backend/run"),
        ("/api/twelfth/apps/{name}/backend/stop", "/api/apps/{name}/backend/stop"),
        ("/api/twelfth/apps/{name}/backend/restart", "/api/apps/{name}/gui/restart"),
        ("/api/twelfth/apps/{name}/backend/status", "/api/apps/{name}/backend/status"),
        ("/api/twelfth/apps/{name}/gui/status", "/api/apps/{name}/gui/status"),
        ("/api/twelfth/apps/{name}/gui/setup-fallback",
         "/api/apps/{name}/gui/setup-fallback"),
        ("/api/twelfth/apps/{name}/gui/screenshot", "/api/apps/{name}/gui/frame"),
        ("/api/twelfth/apps/{name}/gui/input", "/api/apps/{name}/gui/input"),
        ("/api/twelfth/apps/{name}/gui/pairing/mint",
         "/api/apps/{name}/gui/pairing/mint"),
        ("/api/twelfth/apps/{name}/gui/pairing/verify",
         "/api/apps/{name}/gui/pairing/verify"),
        ("/api/twelfth/apps/{name}/gui/audio/stream", "/api/apps/{name}/audio/stream"),
        ("/api/twelfth/apps/{name}/gui/audio/status", "/api/apps/{name}/audio/status"),
        ("/api/twelfth/apps/{name}/gui/audio/test-tone", "/api/apps/{name}/audio/test"),
        ("/api/twelfth/apps/{name}/gui/audio/mic", "/api/apps/{name}/audio/mic"),
        ("/api/twelfth/apps/{name}/gui/audio/diagnostics", "/api/apps/{name}/audio/diagnostics"),
        ("/api/twelfth/apps/{name}/app-data", "/api/app-data/{name}"),
        ("/api/profile-sheets/audio-mapping", "/api/voice-profiles/sheet-mapping"),
        ("/api/video/actual", "/api/videos/actual"),
    ]:
        _alias(_old, _new)
except Exception as _e:  # never block startup on twelfth modules
    log_console("TWELFTH", f"Twelfth-batch registration failed: {_e}")

# --- Thirteenth batch registration ----------------------------------------
try:
    from thirteenth_video import register_thirteenth as _register_thirteenth
    def _regenerate_actual_video(preview_path, prompt="", regenerate=True):
        # Regenerate with audio + voice: same stored-clip actual-video
        # job (sheets/dialogue/cloned voices carried), same frame.
        return api_video_actual(VideoActualReq(
            preview_path=preview_path, prompt=prompt or "",
            regenerate=bool(regenerate)))
    _register_thirteenth(app, {"WORKSPACE_DIR": WORKSPACE_DIR,
                               "log_console": log_console,
                               "start_actual_video": _regenerate_actual_video,
                               "merged_character_sheets": profile_folder_character_sheets})
except Exception as _e:
    log_console("THIRTEENTH", f"Thirteenth-batch registration failed: {_e}")


@app.get("/api/story")
def api_story_sources():
    """Story source inventory for the Story panel, from workspace data:
    reference_images / profile_sheets / video_clips / video_projects
    (picked ids resolve to paths server-side on POST /api/story)."""
    inv = story_source_inventory()
    stories = []
    try:
        with open(safe_path("data/story_sessions.json"),
                  encoding="utf-8") as f:
            rows = json.load(f)
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict) and r.get("id"):
                stories.append({
                    "id": r["id"], "title": r.get("title", "Story"),
                    "length": r.get("length"),
                    "narration_audio_path": r.get("narration_audio_path"),
                    "narration_status": r.get("narration_status"),
                    "updated_at": r.get("updated_at", "")})
    except Exception:
        pass
    return {**inv,
            "character_sheets": inv["profile_sheets"],
            "voice_profiles": load_voice_profiles(),
            "stories": stories,
            "note": "Story narration uses the chosen clone profile / "
                    "voice style / country voice; no default voice is "
                    "substituted for a profile."}


if __name__ == "__main__":
    # Polling endpoints (gui/frame, gui/status, backend/status) fire
    # every few seconds while an app installs/runs; logging every 200
    # flooded the container log and hid real errors. Suppress only
    # successful polling GETs; errors still log.
    import logging as _logging
    class _PollLogFilter(_logging.Filter):
        def filter(self, record):
            msg = record.getMessage()
            if any(x in msg for x in ("/gui/frame", "/gui/status",
                                      "/backend/status")) and " 200" in msg:
                return False
            return True
    _logging.getLogger("uvicorn.access").addFilter(_PollLogFilter())
    uvicorn.run(app, host="0.0.0.0", port=8000)
