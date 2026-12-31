"""Agent Bench twelfth-batch backend (chunk A).

Self-contained FastAPI route registration for the preview features in
twelfth-batch plan items 1-17 and 27-32 that need a server side:
owner-token gate, Web IDE + terminal jobs, Apps Import, folder-app
auto-register/dedupe, real server-app backends with HTTP/WebSocket relay,
headless GUI bridge (Xvfb/PulseAudio/screenshot/input/audio PCM), pairing
and first-run setup, per-app data files, and script-delivery info.

Usage (from agent_web.py, once Hoang lifts the port hold):

    from twelfth_backend import register_twelfth
    register_twelfth(app, {
        "WORKSPACE_DIR": WORKSPACE_DIR, "APPS_DIR": APPS_DIR,
        "safe_path": safe_path, "rel_of": rel_of,
        "log_console": log_console, "RUNNING_APPS": RUNNING_APPS,
        "APP_PORTS": APP_PORTS, "clean_env": clean_env,
    })

Security model (plan option B): every endpoint here except the plain
status probe requires AGENTBENCH_OWNER_TOKEN to be set in the environment
AND presented as `X-AgentBench-Owner-Token: <token>` or
`Authorization: Bearer <token>` (constant-time compare). When the env var
is unset the whole surface is disabled with a plain 403 JSON body, so a
reachable deployment never exposes code execution unauthenticated.
No secret is hard-coded; the owner token and API keys are never logged
and are stripped from child-process environments.

Stdlib + fastapi/pydantic/httpx only.
"""
import ast
import asyncio
import base64
import codecs
import hashlib
import hmac
import io
import json
import math
import os
import tempfile
import re
import secrets
import selectors
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import zipfile
from pathlib import Path

import httpx
from fastapi import File, Form, Request, UploadFile, WebSocket
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------
TOKEN_ENV = "AGENTBENCH_OWNER_TOKEN"
INLINE_SCRIPT_APPS = {"voice_studio", "media_studio"}  # plan item 32
APP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_IMPORT_FILE_BYTES = 25 * 1024 * 1024
MAX_ZIP_BYTES = 200 * 1024 * 1024
MAX_JOB_OUTPUT = 512 * 1024
DEFAULT_TIMEOUT = 600
INSTALL_TIMEOUT = 900
MAX_TIMEOUT = 900
SERVER_TIMEOUT = 4 * 3600  # server commands run until Cancel (4h cap)
SERVER_RE = re.compile(
    r"(?:^|[\s;&|])(?:\S*/)?python3?\s+(?:\S*/)?(?:main|app)\.py\b"
    r"|uvicorn|flask\s+run|streamlit\s+run|npm\s+(?:start|run\s+dev)", re.I)
INSTALL_RE = re.compile(
    r"(pip3?\s+install|setup\.py|playwright\s+install|npm\s+(install|ci)|"
    r"yarn\s+install|pnpm\s+install|git\s+clone|apt(-get)?\s+install|"
    r"install-module|install-package|cargo\s+build|make\b|cmake\b|"
    r"docker\s+(build|compose)|download)", re.I)
# A pip install is resumable: packages already installed stay installed and
# downloaded wheels stay in PIP_CACHE_DIR, so an interrupted attempt (timeout,
# killed runner, signal) is resumed once automatically instead of asking
# Hoang to re-run it by hand.
PIP_INSTALL_RE = re.compile(r"(?:^|[\s;&|])(?:\S*/)?python3?\s+-m\s+pip\s+install\b"
                            r"|(?:^|[\s;&|])pip3?\s+install\b", re.I)
# Distributions that only exist for Windows. Upstream apps (Mark-LVIII)
# list e.g. plain `pywin32` in requirements.txt with no environment
# marker, so `python -m pip install -r requirements.txt` on Linux dies
# with "No matching distribution found for pywin32" and the whole app
# install fails. On non-Windows these lines are skipped (and logged),
# never handed to pip; on Windows they install as before.
WINDOWS_ONLY_DISTS = {
    "pywin32", "pypiwin32", "pywin32-ctypes", "pywinpty", "winpty",
    "windows-curses", "comtypes", "pywinauto", "win32-setctime",
    "win32ctypes", "pywin32-system32", "pycaw", "win10toast", "wmi",
}


def _dist_name(spec):
    m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", spec or "")
    return re.sub(r"[-_.]+", "-", m.group(1)).lower() if m else ""


def requirement_applies_here(spec):
    """False for Windows-only dists / false environment markers here."""
    line = (spec or "").split("#", 1)[0].strip()
    if not line or line.startswith("-"):
        return True
    if sys.platform != "win32" and _dist_name(line) in WINDOWS_ONLY_DISTS:
        return False
    # Bare `core`/`gui` lines are an app's own local packages (Mark-LVIII
    # imports core.*/gui.*), never PyPI distributions: pip dies with
    # "No matching distribution found for core" and kills the install.
    if _dist_name(line) in ("core", "gui"):
        return False
    if ";" in line:
        marker = line.split(";", 1)[1].strip()
        try:
            from packaging.markers import Marker
            return bool(Marker(marker).evaluate())
        except Exception:
            # No packaging / unparseable marker: only honour the plain
            # Windows-platform forms pip itself would skip on Linux.
            if sys.platform != "win32" and re.search(
                    r"(sys_platform|platform_system|os_name)\s*==\s*"
                    r"['\"](win32|Windows|nt)['\"]", marker):
                return False
    return True


def filter_requirements_file(req_file):
    """(path_to_install, skipped_specs) for a requirements.txt.

    Unchanged file when nothing is platform-inapplicable. Otherwise a
    filtered copy beside the original (so relative -r/-e paths still
    resolve), with Windows-only lines commented out, not deleted --
    the app's own requirements.txt is never modified.
    """
    try:
        lines = Path(req_file).read_text(
            encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return req_file, []
    skipped, out = [], []
    for raw in lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith(("#", "-")) \
                and not requirement_applies_here(stripped):
            skipped.append(stripped)
            out.append(f"# skipped on {sys.platform} (Windows-only): "
                       f"{stripped}")
        else:
            out.append(raw)
    if not skipped:
        return req_file, []
    filtered = os.path.join(os.path.dirname(os.path.abspath(req_file)),
                            ".agentbench-requirements.filtered.txt")
    try:
        Path(filtered).write_text("\n".join(out) + "\n", encoding="utf-8")
        return filtered, skipped
    except Exception:
        # NEVER fall back to the original file: it still contains the
        # skipped lines (bare `core` killed Mark's install on a
        # read-only bind mount this way). A temp copy in the state/tmp
        # area always works; relative -r/-e lines are rewritten
        # absolute so they still resolve from there.
        import tempfile
        base = os.path.dirname(os.path.abspath(req_file))
        fixed = []
        for raw in out:
            m = re.match(r"(\s*(?:-r|--requirement|-e|--editable)\s+)(\S+.*)$", raw)
            if m and not os.path.isabs(m.group(2).strip()):
                raw = m.group(1) + os.path.join(base, m.group(2).strip())
            fixed.append(raw)
        fd, tmp = tempfile.mkstemp(prefix="agentbench-requirements-",
                                   suffix=".filtered.txt")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(fixed) + "\n")
        return tmp, skipped


JOB_TIMEOUT_EXIT = 124
JOB_CANCELLED_EXIT = 130
BINARY_EXTS = {
    ".exe", ".dll", ".so", ".dylib", ".bin", ".o", ".a", ".obj", ".class",
    ".pyc", ".pyo", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".db",
    ".sqlite", ".sqlite3", ".mp4", ".mov", ".avi", ".mkv", ".webm",
    ".onnx", ".pt", ".pth", ".ckpt", ".gguf", ".safetensors",
}
CREDENTIAL_KEY_RE = re.compile(
    r"(api[_-]?key|access[_-]?token|auth|bearer|cookie|credential|passwd|"
    r"password|private[_-]?key|secret|session[_-]?id|token)", re.I)
SHELLS = ("bash", "sh", "python", "node", "pwsh", "powershell")
SECRET_ENV_RE = re.compile(
    r"(TOKEN|SECRET|PASSWORD|PASSWD|API[_-]?KEY|PRIVATE|CREDENTIAL|AUTH)", re.I)


def _now():
    return time.time()


def _err(status, message, **extra):
    body = {"ok": False, "error": message}
    body.update(extra)
    return JSONResponse(body, status_code=status)


class IdeFileWrite(BaseModel):
    scope: str = "workspace"
    path: str
    content: str = ""


class IdeCreate(BaseModel):
    scope: str = "workspace"
    path: str
    kind: str = "file"  # file | dir
    content: str = ""


class IdeDelete(BaseModel):
    scope: str = "workspace"
    path: str


class IdeRename(BaseModel):
    scope: str = "workspace"
    path: str
    new_path: str


class TerminalRun(BaseModel):
    scope: str = "workspace"
    shell: str = "bash"
    command: str
    session_id: str = "default"
    timeout: int | None = None
    # The Web IDE frontend sends timeout_sec; accept it instead of silently
    # dropping the picker's value and falling back to a shorter default.
    timeout_sec: int | None = None
    cwd: str | None = None

    @property
    def effective_timeout(self):
        return self.timeout if self.timeout is not None else self.timeout_sec


class RunFile(BaseModel):
    scope: str = "workspace"
    path: str
    args: list[str] = Field(default_factory=list)
    timeout: int | None = None
    timeout_sec: int | None = None
    session_id: str = "default"

    @property
    def effective_timeout(self):
        return self.timeout if self.timeout is not None else self.timeout_sec


class CompleteReq(BaseModel):
    scope: str = "workspace"
    shell: str = "bash"
    session_id: str = "default"
    input: str = ""
    cursor: int | None = None


class PipReq(BaseModel):
    scope: str = "workspace"
    packages: list[str] = Field(default_factory=list)
    requirements: str | None = None  # path inside scope; default requirements.txt
    timeout: int | None = None
    timeout_sec: int | None = None

    @property
    def effective_timeout(self):
        return self.timeout if self.timeout is not None else self.timeout_sec


class ImportGit(BaseModel):
    url: str
    name: str | None = None
    branch: str | None = None
    replace: bool = False


class ImportZipUrl(BaseModel):
    url: str
    name: str | None = None
    replace: bool = False


class GuiInput(BaseModel):
    # Frontend sends {type: 'click'|'hover'|..., button: 'left'|'right'};
    # older callers send {action: ..., button: 1}. Accept both — requiring
    # `action` made every hover/click/key in the GUI viewer a 422.
    action: str = ""
    type: str = ""
    x: float | None = None
    y: float | None = None
    x2: float | None = None
    y2: float | None = None
    button: int | str = 1
    delta_x: float = 0
    delta_y: float = 0
    deltaY: float | None = None
    key: str | None = None
    text: str | None = None
    ctrl: bool = False
    alt: bool = False
    shift: bool = False


class AppDataReq(BaseModel):
    data: dict = Field(default_factory=dict)


class PairReq(BaseModel):
    key: str = ""


class GuiSetupFallbackReq(BaseModel):
    # Fallback only (Hoang, Dec 26): the GUI asks first; this is used
    # only when the streamed GUI setup does not release INITIALISING.
    gemini_api_key: str = ""
    local_only: bool = False


# --------------------------------------------------------------------------
# Import audit: requirements must cover what the app actually imports
# --------------------------------------------------------------------------
# Module (dotted prefix) -> PyPI distribution, where they differ.
_MODULE_DIST = {
    "PIL": "Pillow", "cv2": "opencv-python", "sklearn": "scikit-learn",
    "yaml": "PyYAML", "bs4": "beautifulsoup4", "dotenv": "python-dotenv",
    "edge_tts": "edge-tts", "google.genai": "google-genai",
    "google.auth": "google-auth", "google.oauth2": "google-auth",
    "google_auth_oauthlib": "google-auth-oauthlib",
    "googleapiclient": "google-api-python-client",
    "plotly": "plotly", "streamlit": "streamlit",
    "feedparser": "feedparser", "moviepy": "moviepy",
    "anthropic": "anthropic", "numpy": "numpy", "pandas": "pandas",
    "requests": "requests", "flask": "Flask", "fastapi": "fastapi",
    "uvicorn": "uvicorn", "httpx": "httpx", "openai": "openai",
    "matplotlib": "matplotlib", "seaborn": "seaborn",
    "pygame": "pygame", "selenium": "selenium",
    "playwright": "playwright", "torch": "torch",
    "tensorflow": "tensorflow", "keras": "keras",
    "sqlalchemy": "SQLAlchemy", "pydantic": "pydantic",
    "jwt": "PyJWT", "Crypto": "pycryptodome", "serial": "pyserial",
    "usb": "pyusb", "git": "GitPython", "docx": "python-docx",
    "pptx": "python-pptx", "fitz": "PyMuPDF", "attr": "attrs",
    "attrs": "attrs", "dateutil": "python-dateutil",
    "telegram": "python-telegram-bot", "discord": "discord.py",
    "skimage": "scikit-image", "ndimage": "scipy", "scipy": "scipy",
    "PyQt6": "PyQt6", "PyQt5": "PyQt5", "PySide6": "PySide6",
    "sounddevice": "sounddevice", "psutil": "psutil", "mss": "mss",
    "pyautogui": "pyautogui", "pyperclip": "pyperclip",
    "qrcode": "qrcode", "send2trash": "Send2Trash",
    "tinytuya": "tinytuya", "paho.mqtt": "paho-mqtt",
    "openpyxl": "openpyxl",
    "youtube_transcript_api": "youtube-transcript-api",
    "pygetwindow": "PyGetWindow", "ddgs": "ddgs",
    "pdfplumber": "pdfplumber", "PyPDF2": "PyPDF2",
    "pynvml": "pynvml", "sgp4": "sgp4", "babel": "babel",
    "av": "av", "yt_dlp": "yt-dlp", "cryptography": "cryptography",
}


def _dist_for_module(dotted):
    """Known PyPI distribution for an imported module, else None.

    Unknown top-level names are NOT guessed into a distribution: a
    vendored app whose local package folder is missing (Mark-LVIII
    imports `core.*` / `gui.*`, but core/ and gui/ never reached the
    repo) otherwise gets a bogus `core` line appended to its
    requirements.txt and pip kills the whole install with "No
    matching distribution found for core". Only distributions this
    map knows are auto-added; unknown imports are left for the app
    to report at start (ModuleNotFoundError names the real gap)."""
    parts = dotted.split(".")
    for i in range(len(parts), 0, -1):
        hit = _MODULE_DIST.get(".".join(parts[:i]))
        if hit:
            return hit
    if parts[0] == "google" and len(parts) > 1:
        return "google-" + parts[1].replace("_", "-")
    return None


def _scan_top_level_imports(folder):
    """Dotted names imported at module top level by the app's .py files.

    Top level only, and not inside try/except: those imports must succeed
    for the app to start at all (e.g. `import plotly.graph_objects` in a
    Streamlit app.py whose requirements.txt never listed plotly — the
    page renders blank/exception). Optional/function-local imports are
    left alone. Stdlib and app-local modules are excluded."""
    local = set()
    py_files = []
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in
                   ("__pycache__", ".venv", "venv", "node_modules", ".git")]
        for fn in files:
            if fn.endswith(".py"):
                py_files.append(os.path.join(root, fn))
                local.add(fn[:-3])
            elif os.path.isdir(os.path.join(root, fn)):
                local.add(fn)
    for entry in os.listdir(folder) if os.path.isdir(folder) else []:
        if os.path.isdir(os.path.join(folder, entry)):
            local.add(entry)
    stdlib = getattr(sys, "stdlib_module_names", set())
    found = []
    for path in sorted(py_files):
        try:
            tree = ast.parse(Path(path).read_text(
                encoding="utf-8", errors="replace"))
        except Exception:
            continue
        for node in tree.body:  # top level only; Try bodies excluded
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 \
                    and node.module:
                # `from google import genai` imports google.genai, whose
                # distribution differs from bare `google`; prefer the
                # submodule when it has a known distribution mapping.
                names = []
                for a in node.names:
                    sub = f"{node.module}.{a.name}"
                    names.append(sub if any(
                        ".".join(sub.split(".")[:i]) in _MODULE_DIST
                        for i in range(len(sub.split(".")), 0, -1))
                        else node.module)
            for dotted in names:
                top = dotted.split(".")[0]
                if top in stdlib or top in local or top == "__future__":
                    continue
                if dotted not in found:
                    found.append(dotted)
    return found


def _norm_dist(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def ensure_requirements_cover_imports(folder):
    """Append distributions for imported-but-unlisted modules.

    Migrates an existing workspace app in place (seeding never overwrites
    it): requirements.txt gains e.g. `plotly` when app.py imports it, so
    the next Run's hash differs and pip installs it into the app scope.
    Returns the list of distributions added."""
    imports = _scan_top_level_imports(folder)
    req_file = os.path.join(folder, "requirements.txt")
    existing = ""
    if os.path.isfile(req_file):
        existing = Path(req_file).read_text(encoding="utf-8",
                                            errors="replace")
    # Self-heal: an earlier audit guessed distributions for unknown
    # imports (Mark-LVIII got a bare `core` line appended, then pip
    # failed the whole install). Drop bare unknown names this audit
    # itself appended -- only lines after its own header comment,
    # never a line the app/user wrote.
    if existing:
        known = {_norm_dist(d) for d in _MODULE_DIST.values()}
        kept, in_audit_block, dropped = [], False, []
        for raw in existing.splitlines():
            if raw.startswith("# Added by Agent Bench import audit"):
                in_audit_block = True
                kept.append(raw)
                continue
            line = raw.strip()
            if _norm_dist(re.split(r"[<>=!~\[ ;]", line)[0]) in ("core", "gui") and line and not line.startswith("#") or (
                    in_audit_block
                    and re.fullmatch(r"[A-Za-z0-9_.-]+", line)
                    and _norm_dist(line) not in known):
                dropped.append(line)
                continue
            if line and not line.startswith("#"):
                in_audit_block = False
            kept.append(raw)
        if dropped:
            existing = "\n".join(kept) + "\n"
            try:
                Path(req_file).write_text(existing, encoding="utf-8")
            except Exception:
                pass  # read-only mount: install filter still drops them
    if not imports:
        return []
    listed = set()
    for raw in existing.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            listed.add(_norm_dist(re.split(r"[<>=!~\[ ;]", line)[0]))
    added = []
    for dotted in imports:
        dist = _dist_for_module(dotted)
        if dist and _norm_dist(dist) not in listed and dist not in added:
            added.append(dist)
    if added:
        with open(req_file, "a", encoding="utf-8") as fh:
            if existing and not existing.endswith("\n"):
                fh.write("\n")
            fh.write("# Added by Agent Bench import audit "
                     "(imported by the app, missing from requirements)\n")
            for dist in added:
                fh.write(dist + "\n")
    return added


def missing_local_packages(folder):
    """Top-level imports that look like the app's own packages but
    whose folder/file is absent (Mark-LVIII vendored without core/
    and gui/). Unknown to the distribution map and imported with
    submodules, so pip cannot fix them -- the folder must be added
    to the app. Returns sorted package names."""
    missing = set()
    for dotted in _scan_top_level_imports(folder):
        top = dotted.split(".")[0]
        if _dist_for_module(dotted) is None and "." in dotted:
            missing.add(top)
    return sorted(missing)


# --------------------------------------------------------------------------
# Registration
# --------------------------------------------------------------------------
def register_twelfth(app, ctx):
    """Register all twelfth-batch backend routes on `app`. Returns info dict."""
    workspace = os.path.realpath(ctx["WORKSPACE_DIR"])
    apps_dir = os.path.realpath(ctx.get("APPS_DIR") or os.path.join(workspace, "apps"))
    safe_path = ctx["safe_path"]
    rel_of = ctx["rel_of"]
    log_console = ctx.get("log_console") or (lambda s, m: None)
    running_apps = ctx.setdefault("RUNNING_APPS", {})
    app_ports = list(ctx.get("APP_PORTS") or range(8100, 8111))
    clean_env = ctx.get("clean_env") or (
        lambda k, d="": (os.environ.get(k) or d).strip().strip('"').strip("'"))
    # Live Engine settings (agent_web ENGINE_CONFIG): keys applied in the
    # Engine UI update this in-memory, so Mark-LVIII can pull its Gemini
    # key from Engine settings, not only from .env.
    engine_keys_fn = ctx.get("engine_keys")
    engine_provider_fn = ctx.get("engine_provider")

    legacy_state_dir = os.path.join(workspace, ".twelfth")
    # Venvs + pip wheel cache live OUTSIDE the bind-mounted workspace when
    # AGENTBENCH_STATE_DIR is set (compose: named volume /app/state).
    # pip unpacks thousands of small files; on a Docker Desktop bind
    # mount (Windows host) that took >700s for Mark-LVIII, and the old
    # workspace venv is left untouched (one reinstall into the fast
    # volume, then hash-skip on every later Run/recreate).
    fast_state_dir = clean_env("AGENTBENCH_STATE_DIR") or legacy_state_dir
    # Logs/registry/setup sidecars also live on the fast state volume,
    # not the bind-mounted workspace (slow + 30k-file growth there).
    state_dir = fast_state_dir
    venvs_dir = os.path.join(fast_state_dir, "venvs")
    pip_cache_dir = os.path.join(fast_state_dir, "pip-cache")
    os.makedirs(apps_dir, exist_ok=True)
    os.makedirs(state_dir, exist_ok=True)
    if os.path.realpath(state_dir) != os.path.realpath(legacy_state_dir) \
            and os.path.isdir(legacy_state_dir):
        import shutil as _sh
        for _n in os.listdir(legacy_state_dir):
            _src = os.path.join(legacy_state_dir, _n)
            _dst = os.path.join(state_dir, _n)
            try:
                if os.path.isfile(_src) and not os.path.exists(_dst):
                    _sh.copy2(_src, _dst)
            except OSError:
                pass
    os.makedirs(os.path.join(state_dir, "logs"), exist_ok=True)
    os.makedirs(venvs_dir, exist_ok=True)
    os.makedirs(pip_cache_dir, exist_ok=True)

    jobs = {}            # job_id -> dict
    jobs_lock = threading.Lock()
    sessions = {}        # (session_id, shell, scope) -> {"cwd": abs path}
    backends = ctx.setdefault("BACKEND_STATES", {})  # app name -> state, shared with /api/apps
    backends_lock = threading.Lock()
    backend_start_locks = {}  # per-app lifecycle lock (no concurrent-start port race)
    audio = {}           # app name -> {"speaker": bytearray, "speaker_seq": int,
    #                                     "mic": bytearray, "mic_seq": int, ...}
    audio_lock = threading.Lock()
    bridge = {"display": None, "xauthority": None, "xvfb_proc": None,
              "display_error": None, "frame_error": None,
              "last_frame": None, "last_frame_at": 0,
              "pulse": False, "pulse_error": None, "pulse_checked": 0,
              "display_ready_at": None, "pulse_ready_at": None,
              "capture_app": None, "lock": threading.Lock(),
              "pulse_lock": threading.RLock()}

    # Explicit ALSA -> Pulse routing (Hoang's suggestion, evaluated):
    # pcm.!default { type pulse } alone relies on PULSE_SINK/
    # PULSE_SOURCE + server defaults to pick the bridge devices.
    # Naming a device on !default itself would break one leg: a
    # single pcm.!default serves BOTH directions, so
    # device "agentbench_null" breaks capture and
    # device "agentbench_mic" breaks playback. Instead: explicit
    # default (type pulse, direction-aware via PULSE_SINK/SOURCE)
    # PLUS explicit named devices per direction, so PortAudio/
    # sounddevice and aplay/arecord -D can select the exact bridge
    # endpoint by name. Dockerfile /etc/asound.conf carries the
    # same text for children started outside child_env.
    ASOUND_CONF = (
        "pcm.!default {\n"
        "  type pulse\n"
        "  hint { show on description \"AgentBench Pulse bridge\" }\n"
        "}\n"
        "ctl.!default { type pulse }\n"
        "pcm.pulse { type pulse }\n"
        "ctl.pulse { type pulse }\n"
        "pcm.agentbench_speaker {\n"
        "  type pulse\n"
        "  device \"agentbench_null\"\n"
        "  hint { show on description \"agentbench_speaker\" }\n"
        "}\n"
        "ctl.agentbench_speaker {\n"
        "  type pulse\n"
        "  device \"agentbench_null\"\n"
        "}\n"
        "pcm.agentbench_mic {\n"
        "  type pulse\n"
        "  device \"agentbench_mic\"\n"
        "  hint { show on description \"agentbench_mic\" }\n"
        "}\n"
        "ctl.agentbench_mic {\n"
        "  type pulse\n"
        "  device \"agentbench_mic\"\n"
        "}\n")

    def write_asoundrc():
        """State-volume asoundrc, always rewritten (a stale copy from
        an older image must not keep old routing), returns path."""
        asound = os.path.join(state_dir, "asoundrc")
        Path(asound).write_text(ASOUND_CONF)
        return asound

    def bridge_snapshot():
        """What GUI-bridge pieces were ready at this moment.

        Recorded when a backend process starts. A backend launched
        before the display/Pulse bridge existed (pre-bridge) keeps the
        env it was born with -- no audio/scroll -- however healthy the
        bridge is now, so status can name it stale instead of leaving
        the GUI on INITIALISING behind a manual Restart banner.
        """
        auth = bridge.get("xauthority")
        return {"display": bool(bridge.get("display")),
                "pulse": bool(bridge.get("pulse")),
                "xauthority": bool(auth and os.path.isfile(auth)
                                   and os.path.getsize(auth) > 0)}

    def needs_bridge_restart(state, alive):
        """True when a live backend predates a now-ready bridge piece."""
        if not alive:
            return False
        snap = (state or {}).get("bridge_at_start")
        if not isinstance(snap, dict):
            return False
        now = bridge_snapshot()
        return any(now[k] and not snap.get(k)
                   for k in ("display", "pulse", "xauthority"))

    # -- token gate ---------------------------------------------------------
    def owner_token():
        return clean_env(TOKEN_ENV)

    def gate(request):
        """None if allowed, else plain 403 JSONResponse (disabled or bad token)."""
        expected = owner_token()
        if not expected:
            return _err(403, "Owner features are disabled: set "
                             "AGENTBENCH_OWNER_TOKEN on the server to enable "
                             "the Web IDE, import, terminal and GUI bridge.")
        presented = (request.headers.get("x-agentbench-owner-token") or "").strip()
        if not presented:
            auth = request.headers.get("authorization") or ""
            if auth.lower().startswith("bearer "):
                presented = auth[7:].strip()
        if not presented:
            # Iframe navigations and in-app fetch()/form posts cannot send
            # the owner header; a verified header call sets this HttpOnly
            # cookie (path /api/) so the app viewer relay works at all.
            presented = (request.cookies.get("agentbench_owner") or "").strip()
        if not presented or not hmac.compare_digest(presented, expected):
            return _err(403, "Owner token rejected: entered token does not match "
                             "AGENTBENCH_OWNER_TOKEN in the server .env exactly; "
                             "recreate the container after editing .env, then enter "
                             "the same token once via the Owner button.")
        return None

    def with_owner_cookie(resp):
        """Attach the relay cookie to a verified owner response."""
        token = owner_token()
        if token and isinstance(resp, (dict, JSONResponse)):
            if isinstance(resp, dict):
                resp = JSONResponse(resp)
            resp.set_cookie("agentbench_owner", token, httponly=True,
                            samesite="lax", path="/api/")
        return resp

    def gate_ws(websocket):
        expected = owner_token()
        if not expected:
            return False
        presented = ((websocket.headers.get("x-agentbench-owner-token")
                     or websocket.cookies.get("agentbench_owner")
                     or websocket.query_params.get("token") or "")).strip()
        if not presented:
            auth = websocket.headers.get("authorization") or ""
            if auth.lower().startswith("bearer "):
                presented = auth[7:].strip()
        return bool(presented) and hmac.compare_digest(presented, expected)

    # -- path helpers -------------------------------------------------------
    def scope_root(scope):
        """Resolve scope id -> (root_abs, scope_id). Raises ValueError."""
        s = (scope or "workspace").strip()
        if s in ("workspace", "", "."):
            return workspace, "workspace"
        name = s[4:] if s.startswith("app:") else s
        if not APP_NAME_RE.match(name) or name in (".", ".."):
            raise ValueError(f"Invalid scope: {scope!r}")
        # Exact-case folder wins; fall back to case-insensitive match so a
        # typed 'mark-lviii' still finds Mark-LVIII without duplicating it.
        exact = os.path.join(apps_dir, name)
        if os.path.isdir(exact):
            return os.path.realpath(exact), f"app:{name}"
        for entry in sorted(os.listdir(apps_dir)) if os.path.isdir(apps_dir) else []:
            if entry.lower() == name.lower() and os.path.isdir(os.path.join(apps_dir, entry)):
                return os.path.realpath(os.path.join(apps_dir, entry)), f"app:{entry}"
        return os.path.realpath(exact), f"app:{name}"

    _CATEGORIES = ("agents", "models", "tools", "apps", "data")

    def inside(root, rel):
        rel = (rel or "").replace("\\", "/").lstrip("/")
        parts = [x for x in rel.split("/") if x not in ("", ".")]
        if ".." in parts:
            raise ValueError("'..' is not allowed in paths.")
        # ONE live copy, every spelling (Hoang, Dec 26):
        # apps/Mark-LVIII/config/... == workspace/apps/... ==
        # /app/workspace/apps/... == apps/workspace/apps/... (the
        # nested-duplicate spelling that created a second tree).
        # In an app scope, config/... and Mark-LVIII/config/... too.
        app_name = os.path.basename(os.path.realpath(root))
        in_app_scope = os.path.realpath(root) != os.path.realpath(workspace)
        while True:
            if parts[:2] == ["app", "workspace"] and len(parts) > 2 \
                    and parts[2] in _CATEGORIES:
                parts = parts[2:]
            elif parts[:1] == ["workspace"] and len(parts) > 1 \
                    and parts[1] in _CATEGORIES:
                parts = parts[1:]
            elif len(parts) > 3 and parts[0] in _CATEGORIES \
                    and parts[1] == "workspace" and parts[2] == parts[0]:
                parts = [parts[0]] + parts[3:]
            elif in_app_scope and len(parts) > 2 \
                    and parts[0] == "apps" \
                    and parts[1].lower() == app_name.lower():
                parts = parts[2:]
            elif in_app_scope and len(parts) > 1 \
                    and parts[0].lower() == app_name.lower():
                parts = parts[1:]
            else:
                break
        rel = "/".join(parts)
        full = os.path.realpath(os.path.join(root, rel))
        if full != root and not full.startswith(root + os.sep):
            raise ValueError("Path escapes its scope.")
        return full

    def app_folder(name):
        """Exact-case app folder for `name` (case-insensitive lookup, no dup)."""
        if not APP_NAME_RE.match(name or ""):
            raise ValueError(f"Invalid app name: {name!r}")
        exact = os.path.join(apps_dir, name)
        if os.path.isdir(exact):
            return exact, name
        if os.path.isdir(apps_dir):
            for entry in sorted(os.listdir(apps_dir)):
                if entry.lower() == name.lower() and os.path.isdir(os.path.join(apps_dir, entry)):
                    return os.path.join(apps_dir, entry), entry
        return exact, name

    # -- Gemini key initialization from .env (Mark-LVIII first-run) -------
    # Hoang: "Gemini API key should be initialized with the provided key
    # in the .env" -- no typing the key again in the initialize form when
    # GEMINI_API_KEY (or GOOGLE_API_KEY) is already in the server env.
    # The value is written server-side into the app's own
    # config/api_keys.json (0600) and never echoed, logged or returned.
    # A sidecar in .twelfth/ records only the SHA-256 of the key we
    # wrote and its source, so: a manually entered key is never
    # overwritten by .env, while an env-initialized config picks up a
    # changed .env value on the next Run/status after a recreate.
    _PLACEHOLDER_KEY_RE = re.compile(
        r"^(|none|null|todo|changeme|change-me|placeholder|example|"
        r"your[_-].*|.*[_-]here|insert.*|replace.*|x{3,}.*|<.*>|"
        r"gemini[_-]?api[_-]?key|api[_-]?key)$", re.I)

    def _is_placeholder_key(value):
        v = str(value or "").strip().strip('"').strip("'").strip()
        return not v or bool(_PLACEHOLDER_KEY_RE.match(v))

    def _env_gemini_key():
        for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            value = clean_env(var)
            if value and not _is_placeholder_key(value):
                return value, var
        return "", None

    def _setup_source_path(exact):
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", exact)
        return os.path.join(state_dir, f"setup-source-{safe}.json")

    def _load_setup_source(exact):
        try:
            data = json.loads(Path(_setup_source_path(exact)).read_text())
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_setup_source(exact, source, key_value="", field_hashes=None):
        record = {"source": source,
                  "key_sha256": (hashlib.sha256(key_value.encode()).hexdigest()
                                 if key_value else None),
                  # Per-field hashes of values WE wrote from Engine/.env,
                  # so those fields refresh when Engine changes while a
                  # manually entered value (hash not recorded) is kept.
                  "field_hashes": field_hashes or {},
                  "updated": _now()}
        path = _setup_source_path(exact)
        tmp = path + ".tmp"
        Path(tmp).write_text(json.dumps(record))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)

    def _valid_os_system(value):
        return str(value or "").strip().lower() in ("windows", "mac", "linux")

    def _host_os_system():
        return ("windows" if sys.platform.startswith("win") else
                "mac" if sys.platform == "darwin" else "linux")

    def _config_bool(value):
        """Real boolean from a hand-edited config value.

        Mark's own _check_config() tests truthiness, so the string
        "false" for local_only used to pass setup while disabling
        Gemini -- INITIALISING/SLEEPING with a correct-looking file.
        Only an explicit true spelling counts."""
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        return str(value or "").strip().lower() in (
            "true", "yes", "on", "1")

    def _normalize_os_system(config):
        """os_system must name the OS Mark is RUNNING on (linux in
        Docker), not merely be a valid spelling: a config copied from
        a Windows host kept os_system="windows" here, so Mark took
        Windows branches inside the Linux container. Earlier Agent
        Bench also wrote os_system="agentbench", which left its
        setup/init path waiting forever."""
        host = _host_os_system()
        changed = config.get("os_system") != host
        config["os_system"] = host
        return changed

    def _normalize_config_shape(config):
        """Canonicalise the fields Mark's setup check reads, in place.

        Returns the list of fields changed. A Files-content 200 only
        proves Agent Bench can serve the file; Mark reads it directly
        and tested raw truthiness, so a placeholder key, a string
        "false" local_only, a non-string key, or a non-dict providers
        block each left it stuck INITIALISING behind a file that
        looked set. Manual real values are preserved (stripped)."""
        changed = []
        # Adopt a key stored under an alias field (hand-edited config:
        # google_api_key / api_key / GEMINI_API_KEY / providers.*).
        # Mark reads only gemini_api_key, so an alias key left setup
        # waiting forever behind a file that looked set. Whitespace
        # inside a pasted key (line wrap) is removed too.
        def _clean_key(value):
            if not isinstance(value, str):
                return ""
            cleaned = "".join(value.split()).strip('"').strip("'")
            return "" if _is_placeholder_key(cleaned) else cleaned
        key = _clean_key(config.get("gemini_api_key"))
        if not key:
            aliases = ("google_api_key", "google_genai_api_key",
                       "genai_api_key", "gemini_key", "api_key",
                       "GEMINI_API_KEY", "GOOGLE_API_KEY")
            for field in aliases:
                key = _clean_key(config.get(field))
                if key:
                    break
            if not key and isinstance(config.get("providers"), dict):
                prov = config["providers"]
                for field in ("gemini_api_key",) + aliases:
                    key = _clean_key(prov.get(field))
                    if key:
                        break
        if config.get("gemini_api_key") != key and \
                ("gemini_api_key" in config or key):
            config["gemini_api_key"] = key
            changed.append("gemini_api_key")
        if "local_only" in config:
            local = _config_bool(config.get("local_only"))
            if config["local_only"] is not local:
                config["local_only"] = local
                changed.append("local_only")
        if "providers" in config and \
                not isinstance(config.get("providers"), dict):
            mode = str(config.get("providers") or "").strip().lower()
            config["providers"] = ({"mode": "pipeline"}
                                    if mode == "pipeline" else {})
            changed.append("providers")
        elif isinstance(config.get("providers"), dict):
            mode = str(config["providers"].get("mode") or "").strip().lower()
            if config["providers"].get("mode") != (mode or None) and mode:
                config["providers"]["mode"] = mode
                changed.append("providers")
        return changed

    _config_error_logged = set()

    def _ensure_app_config_writable(folder):
        """Make apps/<app> + apps/<app>/config owner-writable and prove it.

        Hoang (again): "unable to save apps/Mark-LVIII/config/
        api_keys.json". Entrypoint chowned apps/*/config but never
        chmodded it, so a read-only (0555) config/app dir stayed
        read-only for its new owner and defeated both the atomic
        temp+replace save and Mark's own GUI save; a clone/import
        after entrypoint got no repair at all; and on a Windows bind
        mount chown can silently no-op, so ownership alone proves
        nothing. Add owner rwx to the app + config dirs (0600 on the
        secret file), then verify with a real create+unlink probe in
        the config dir. Returns (dir_writable, file_writable, error)
        with a plain error (never a key value) when saving would fail.
        """
        config_dir = os.path.join(folder, "config")
        config_path = os.path.join(config_dir, "api_keys.json")
        errors = []
        try:
            os.makedirs(config_dir, exist_ok=True)
        except OSError as exc:
            errors.append(f"cannot create {config_dir} "
                          f"({exc.strerror or exc})")
        for path in (folder, config_dir):
            try:
                mode = os.stat(path).st_mode
                os.chmod(path, (mode & 0o777) | 0o700)
            except OSError:
                pass  # probe below reports the real state plainly
        if os.path.isfile(config_path):
            try:
                os.chmod(config_path, 0o600)
            except OSError:
                try:
                    mode = os.stat(config_path).st_mode
                    os.chmod(config_path, (mode & 0o777) | 0o600)
                except OSError:
                    pass
        dir_writable = False
        probe = os.path.join(
            config_dir, f".agentbench-write-probe-{os.getpid()}-{uuid.uuid4().hex[:8]}")
        try:
            with open(probe, "w", encoding="utf-8") as fh:
                fh.write("ok\n")
            os.unlink(probe)
            dir_writable = True
        except OSError as exc:
            errors.append(
                f"config folder {config_dir} is not writable by the "
                f"app user ({exc.strerror or exc}), so the GUI save "
                "cannot create/replace api_keys.json")
            try:
                os.unlink(probe)
            except OSError:
                pass
        file_writable = (not os.path.isfile(config_path)
                         or os.access(config_path, os.W_OK))
        if not file_writable:
            errors.append(
                f"{config_path} itself is not writable by the app user")
        error = None
        if errors:
            error = ("; ".join(errors) +
                     " -- check host ./workspace permissions/ownership "
                     "for apps/Mark-LVIII (the app user must own and "
                     "write the app folder, config folder and "
                     "api_keys.json), then recreate (docker compose up "
                     "--build --force-recreate, never down -v)")
        return dir_writable, file_writable, error

    def _write_api_keys_config(folder, config):
        """Atomically write config/api_keys.json (0600), creating the
        config dir. Hoang: "unable to save config" + an empty file --
        a plain open('w') truncates first, so a failed save leaves an
        empty file and Mark hangs INITIALISING with no setup field.
        Write a temp file in the same dir, fsync, then os.replace, so
        the config is never empty/half-written. A read-only existing
        file in a writable dir is replaced (new file owned by the app
        user, so Mark's own GUI save can write it afterwards); a
        read-only dir falls back to a direct write if the file itself
        is writable. Raises OSError with the path/reason (never a key
        value) when neither works, for a plain setup_config_error."""
        config_dir = os.path.join(folder, "config")
        # chmod u+rwx app+config dirs (entrypoint chown alone left a
        # 0555 dir read-only for its new owner) and probe real
        # writability -- a Windows bind-mount chown can no-op.
        _ensure_app_config_writable(folder)
        config_path = os.path.join(config_dir, "api_keys.json")
        payload = json.dumps(config, indent=2) + "\n"
        tmp = f"{config_path}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, config_path)
        except OSError as atomic_err:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            # Dir not writable for rename/temp, but the existing file
            # may be: direct write as a fallback (still complete
            # payload in one write, then fsync).
            try:
                with open(config_path, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
            except OSError:
                raise OSError(
                    f"cannot write {config_path} ({atomic_err.strerror or atomic_err}); "
                    "the config folder/file is not writable by the app "
                    "user -- check host ./workspace permissions, then "
                    "recreate (docker compose up --build "
                    "--force-recreate, never down -v)") from atomic_err
        try:
            os.chmod(config_path, 0o600)
        except OSError:
            pass
        # Read back what landed: a save is only a save when the file
        # on disk parses as the config we wrote (never claim success
        # from in-memory values on a bind mount that dropped it).
        state, landed = _config_file_state(config_path)
        if state != "ok" or landed != config:
            raise OSError(
                f"wrote {config_path} but reading it back gave "
                f"{state} content that does not match -- the host "
                "./workspace mount may be read-only or stale; check "
                "its permissions, then recreate (docker compose up "
                "--build --force-recreate, never down -v)")
        return config_path

    def _config_file_state(config_path):
        """missing | empty | invalid | ok -- an empty/invalid
        api_keys.json must be repaired to valid JSON before Mark
        starts, or its GUI initialize field never appears and it
        hangs on INITIALISING (Hoang, Dec 25)."""
        if not os.path.isfile(config_path):
            return "missing", {}
        try:
            # utf-8-sig: a config saved by a Windows editor carries a
            # BOM; plain utf-8 + json.loads rejects it, which used to
            # classify a good manual key as "invalid" and repair it
            # away. UTF-16 (also a Windows-editor save) likewise.
            blob = Path(config_path).read_bytes()
            raw = blob.decode("utf-16") if blob[:2] in (b"\xff\xfe", b"\xfe\xff") \
                else blob.decode("utf-8-sig")
        except (OSError, UnicodeDecodeError):
            return "invalid", {}
        if not raw.strip():
            return "empty", {}
        try:
            loaded = json.loads(raw)
        except Exception:
            # Salvage the setup fields from a hand-edited file with a
            # trailing comma/comment instead of repairing the manual
            # key away to an empty template (INITIALISING forever).
            salvaged = {}
            for field in ("gemini_api_key", "google_api_key", "api_key",
                          "GEMINI_API_KEY", "GOOGLE_API_KEY", "os_system"):
                m = re.search(r'"' + field + r'"\s*:\s*"([^"]*)"', raw)
                if m:
                    salvaged[field] = m.group(1)
            m = re.search(r'"local_only"\s*:\s*(true|false)', raw, re.I)
            if m:
                salvaged["local_only"] = m.group(1).lower() == "true"
            return "invalid", salvaged
        if isinstance(loaded, dict) and isinstance(loaded.get("config"), dict) \
                and "gemini_api_key" not in loaded and "os_system" not in loaded:
            loaded = loaded["config"]
        if not isinstance(loaded, dict):
            return "invalid", {}
        return "ok", loaded

    # Engine provider -> (config field, env vars). Mark-LVIII reads
    # gemini_api_key; the other fields are written too so the app
    # config mirrors every provider configured in Engine settings.
    _PROVIDER_KEY_FIELDS = {
        "genai": ("gemini_api_key", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
        "claude": ("anthropic_api_key", ("ANTHROPIC_API_KEY",)),
        "openrouter": ("openrouter_api_key", ("OPENROUTER_API_KEY",)),
        "custom": ("custom_ai_api_key", ("CUSTOM_AI_API_KEY", "CUSTOM_API_KEY")),
    }

    def _engine_provider_keys():
        """{provider: (key, source, env_var)} from Engine settings.

        Precedence matches Engine itself: env/.env > saved
        engine_config.json (Engine Apply) > defaults; the live
        ENGINE_CONFIG (via ctx) already merges those and reflects UI
        Apply immediately, so it overlays last. Values are used only
        to write the app config server-side -- never returned/logged.
        """
        found = {}
        # Saved Engine settings file (fallback / other registrations).
        cfg_path = clean_env("AGENTBENCH_ENGINE_CONFIG") or os.path.join(
            os.path.expanduser("~"), ".agentbench", "engine_config.json")
        try:
            saved = json.loads(Path(cfg_path).read_text())
            for prov, key in ((saved.get("keys") or {}).items()
                              if isinstance(saved, dict) else []):
                key = str(key or "").strip()
                if prov in _PROVIDER_KEY_FIELDS and key \
                        and not _is_placeholder_key(key):
                    found[prov] = (key, "engine", None)
        except Exception:
            pass
        for prov, (_field, env_vars) in _PROVIDER_KEY_FIELDS.items():
            for var in env_vars:
                value = clean_env(var)
                if value and not _is_placeholder_key(value):
                    found[prov] = (value, "env", var)
                    break
        if engine_keys_fn:
            try:
                live = engine_keys_fn() or {}
            except Exception:
                live = {}
            for prov, key in live.items():
                key = str(key or "").strip()
                if prov in _PROVIDER_KEY_FIELDS and key \
                        and not _is_placeholder_key(key):
                    # Keep the env label when the live value is the env
                    # value; a UI-applied value differing from env is
                    # an Engine-setting value.
                    prev = found.get(prov)
                    if prev and prev[0] == key:
                        continue
                    found[prov] = (key, "engine", None)
        return found

    _setup_lock = threading.Lock()

    def initialize_gemini_from_env(folder, exact):
        with _setup_lock:
            return _initialize_gemini_locked(folder, exact)

    def _initialize_gemini_locked(folder, exact):
        """Initialize config/api_keys.json from Engine settings / .env.

        Hoang: the Gemini key should pull from Engine settings, for
        all providers. Every provider key configured in Engine (saved
        engine_config.json via Apply, or its .env var) is written to
        its config field; gemini_api_key comes from the Google GenAI
        slot. os_system is normalized (linux in Docker). A manually
        entered value is never overwritten; a value we wrote from
        Engine/.env refreshes when Engine changes. Returns booleans /
        source / provider names only -- never a key value.
        """
        provider_keys = _engine_provider_keys()
        gemini = provider_keys.get("genai")
        env_key = gemini[0] if gemini and gemini[1] == "env" else ""
        env_var = gemini[2] if gemini else None
        config_path = os.path.join(folder, "config", "api_keys.json")
        config_state, config = _config_file_state(config_path)
        config_exists = config_state != "missing"
        applies = (exact.lower() == "mark-lviii" or
                   (config_exists and "gemini_api_key" in config))
        source_record = _load_setup_source(exact)
        field_hashes = dict(source_record.get("field_hashes") or {})
        # Legacy sidecar: only the gemini hash was recorded.
        if source_record.get("key_sha256") and \
                source_record.get("source") in ("env", "engine"):
            field_hashes.setdefault("gemini_api_key",
                                    source_record["key_sha256"])
        existing = str(config.get("gemini_api_key") or "").strip()
        has_real_key = bool(existing) and not _is_placeholder_key(existing)
        existing_hash = (hashlib.sha256(existing.encode()).hexdigest()
                         if has_real_key else None)
        gemini_managed = bool(existing_hash and
                              field_hashes.get("gemini_api_key") == existing_hash)
        # Upstream Mark-LVIII _check_config(): os_system present AND
        # (gemini_api_key or local_only or providers.mode == pipeline).
        # Mirror that so setup_configured/waiting_for_setup never
        # claim ready when the Qt INITIALISATION REQUIRED overlay is
        # still blocking wait_for_api_key(); confirming in that
        # overlay writes the config and releases the wait in the
        # same process, no restart needed.
        _providers = config.get("providers") if isinstance(
            config.get("providers"), dict) else {}
        result = {"setup_configured": bool(
                      _valid_os_system(config.get("os_system")) and
                      (has_real_key or
                       _config_bool(config.get("local_only")) or
                       str(_providers.get("mode") or "").lower() == "pipeline")),
                  "setup_changed_fields": [],
                  "gemini_config_changed": False,
                  "setup_source": None,
                  "setup_initialized_from_env": False,
                  "setup_initialized_from_engine": False,
                  "gemini_key_from_env": bool(env_key),
                  "gemini_env_var": env_var,
                  "gemini_key_from_engine": bool(gemini),
                  "gemini_key_source": gemini[1] if gemini else None,
                  "engine_providers_configured": sorted(provider_keys),
                  "setup_applies": applies,
                  "setup_config_repaired": False,
                  "setup_config_error": None,
                  "config_file_state": config_state,
                  "config_writable": None,
                  "config_dir_writable": None,
                  "os_system": config.get("os_system"),
                  "gemini_key_present": has_real_key,
                  "os_system_valid": _valid_os_system(config.get("os_system")),
                  "local_only": _config_bool(config.get("local_only")),
                  "providers_mode": str(
                      _providers.get("mode") or "").strip().lower() or None,
                  "config_mtime": None,
                  # Exact path the GUI reads (Hoang: "where is the GUI
                  # looking"): Mark derives it from its own folder
                  # (__file__), i.e. <app>/config/api_keys.json --
                  # /app/workspace/apps/Mark-LVIII/config/api_keys.json
                  # in Docker, workspace/apps/... on the host.
                  "config_path": os.path.abspath(config_path),
                  "config_host_path": "workspace/apps/" + exact +
                      "/config/api_keys.json",
                  "config_workspace_rel": "apps/" + exact +
                      "/config/api_keys.json",
                  "config_exists": os.path.isfile(config_path),
                  "setup_reason": None}
        if not applies or not os.path.isdir(folder):
            return result
        # Repair + prove writability on every Run/status/clone, not
        # only when a field changes: a valid config in a read-only
        # config dir needed no rewrite here, so no error surfaced --
        # then Mark's own GUI save failed with "unable to save
        # config". Clone-after-entrypoint also lands here.
        dir_writable, file_writable, writable_error = \
            _ensure_app_config_writable(folder)
        result["config_dir_writable"] = dir_writable
        result["config_writable"] = bool(dir_writable and file_writable)
        if writable_error:
            result["setup_config_error"] = writable_error
            if writable_error not in _config_error_logged:
                _config_error_logged.add(writable_error)
                log_console("APPS", f"Unable to save config for "
                                    f"{exact}: {writable_error}")
        changed = False
        changed_fields = []
        if config_state != "ok":
            # Empty/invalid/missing api_keys.json: repair to valid
            # JSON (os_system + any Engine keys below) BEFORE Mark
            # starts, so its own GUI initialize field appears instead
            # of hanging INITIALISING on an empty file. Manual entry
            # then happens in the GUI itself; there is no separate
            # external key input.
            changed = True
            changed_fields.append("config_file")
            result["setup_config_repaired"] = True
            log_console("APPS", f"Repaired {exact} config/api_keys.json "
                                f"(was {config_state}); valid JSON written "
                                "so the GUI initialize field can save")
        elif not os.access(config_path, os.W_OK):
            # Existing valid config the app user cannot write: Mark's
            # GUI save would fail ("unable to save config"). Rewrite
            # it atomically (same content) so the file is owned by /
            # writable by the app user; if the dir is not writable
            # either, the write below surfaces a plain error.
            try:
                os.chmod(config_path, 0o600)
            except OSError:
                pass
            if not os.access(config_path, os.W_OK):
                changed = True
                changed_fields.append("config_writable")
        if _normalize_os_system(config):
            changed = True
            changed_fields.append("os_system")
            result["setup_config_repaired"] = True
            log_console("APPS", f"Repaired {exact} config os_system to "
                                f"{config['os_system']} (the OS Mark is "
                                "running on here)")
        shape_changed = _normalize_config_shape(config)
        if shape_changed:
            changed = True
            changed_fields.extend(shape_changed)
            result["setup_config_repaired"] = True
            log_console("APPS", f"Repaired {exact} config shape "
                                f"({', '.join(shape_changed)}; values "
                                "not logged)")
        result["os_system"] = config.get("os_system")
        result["local_only"] = _config_bool(config.get("local_only"))
        _prov = config.get("providers") if isinstance(
            config.get("providers"), dict) else {}
        result["providers_mode"] = str(
            _prov.get("mode") or "").strip().lower() or None
        try:
            result["config_mtime"] = os.path.getmtime(config_path)
        except OSError:
            result["config_mtime"] = None
        result["config_exists"] = os.path.isfile(config_path)
        # Write every Engine provider key into its field, unless that
        # field holds a manually entered value we did not write.
        wrote = []
        for prov, (key, source, _var) in sorted(provider_keys.items()):
            field = _PROVIDER_KEY_FIELDS[prov][0]
            current = str(config.get(field) or "").strip()
            current_hash = (hashlib.sha256(current.encode()).hexdigest()
                            if current and not _is_placeholder_key(current)
                            else None)
            managed = bool(current_hash and
                           field_hashes.get(field) == current_hash)
            if current_hash and not managed:
                continue  # manual override preserved
            if current != key:
                config[field] = key
                changed = True
                changed_fields.append(field)
                wrote.append(prov)
            field_hashes[field] = hashlib.sha256(key.encode()).hexdigest()
        if wrote and _config_bool(config.get("local_only")) and "genai" in wrote:
            config["local_only"] = False
            changed = True
            changed_fields.append("local_only")
        write_error = None
        if changed:
            try:
                _write_api_keys_config(folder, config)
            except OSError as exc:
                write_error = str(exc)
                result["setup_config_error"] = write_error
                log_console("APPS", f"Unable to save config for {exact}: "
                                    f"{write_error}")
        dir_writable, file_writable, writable_error = \
            _ensure_app_config_writable(folder)
        result["config_dir_writable"] = dir_writable
        result["config_writable"] = bool(
            dir_writable and file_writable
            and os.path.isfile(config_path))
        if writable_error and not result["setup_config_error"]:
            result["setup_config_error"] = writable_error
        elif not writable_error and not write_error:
            result["setup_config_error"] = None
        if result["config_writable"]:
            result["config_file_state"] = _config_file_state(config_path)[0]
        if wrote and not write_error:
            gemini_source = gemini[1] if gemini else "engine"
            try:
                _save_setup_source(
                    exact, gemini_source,
                    gemini[0] if gemini else "", field_hashes=field_hashes)
            except OSError:
                pass
            log_console("APPS", f"API keys for {exact} initialized from "
                                f"Engine settings ({', '.join(wrote)}; "
                                "values not logged)")
            result["setup_initialized_from_engine"] = True
            result["setup_initialized_from_env"] = bool(
                gemini and gemini[1] == "env" and "genai" in wrote)
        # Refresh sidecar hashes even when values already matched, so a
        # later Engine change is recognised as ours to update.
        elif provider_keys and field_hashes != \
                (source_record.get("field_hashes") or {}):
            try:
                _save_setup_source(
                    exact, (gemini[1] if gemini else
                            source_record.get("source") or "engine"),
                    gemini[0] if gemini else existing,
                    field_hashes=field_hashes)
            except OSError:
                pass
        existing = str(config.get("gemini_api_key") or "").strip()
        has_real_key = bool(existing) and not _is_placeholder_key(existing)
        _providers = config.get("providers") if isinstance(
            config.get("providers"), dict) else {}
        result["setup_configured"] = bool(
            _valid_os_system(config.get("os_system")) and
            (has_real_key or
             _config_bool(config.get("local_only")) or
             str(_providers.get("mode") or "").lower() == "pipeline"))
        if write_error:
            # Values exist only in memory; nothing was saved, so do
            # not claim setup complete (plain error above instead).
            result["setup_configured"] = False
        result["setup_changed_fields"] = changed_fields
        # Only a Gemini/os_system/local_only change can unblock or
        # reconfigure the running Qt app. Rewriting another provider
        # field (e.g. an older Mark whole-file config save erasing
        # another provider field, re-synced here on every gui/status poll)
        # must NEVER restart Mark -- that was a restart loop:
        # poll -> rewrite field -> setup_restart_needed -> restart ->
        # Mark rewrites config -> poll -> restart, so INITIALISING
        # never cleared and tab switches appeared to restart it.
        result["gemini_config_changed"] = bool(
            not write_error and
            {"gemini_api_key", "os_system", "local_only"} &
            set(changed_fields))
        result["gemini_key_present"] = has_real_key
        result["os_system_valid"] = _valid_os_system(config.get("os_system"))
        # Plain why-stuck-in-setup, never a key value. Setup mode is
        # upstream _check_config(): valid os_system AND (real Gemini
        # key OR local_only OR pipeline). The seeded template has an
        # empty key + local_only=false, so a fresh clone is in setup
        # until Engine/.env supplies a key or the GUI save lands.
        _pipeline = result.get("providers_mode") == "pipeline"
        _pipe_cfg = _prov.get("pipeline") if isinstance(
            _prov.get("pipeline"), dict) else {}
        if result["setup_config_error"]:
            result["setup_reason"] = "config_unwritable"
        elif not result["os_system_valid"]:
            result["setup_reason"] = "invalid_os_system"
        elif _pipeline and not str(_pipe_cfg.get("llm") or "").strip() \
                and (not has_real_key or _config_bool(config.get("local_only"))):
            # Mark passes setup on pipeline mode alone, then finds no
            # local engine and never leaves INITIALISING/SLEEPING.
            # (With a usable Gemini key it falls back to Live instead.)
            result["setup_reason"] = "pipeline_incomplete"
        elif not has_real_key and not _config_bool(config.get("local_only")) \
                and not _pipeline:
            result["setup_reason"] = (
                "engine_key_not_written" if gemini else "missing_gemini_key")
        elif has_real_key and _config_bool(config.get("local_only")) \
                and not (_pipeline and str(_pipe_cfg.get("llm") or "").strip()):
            # Key present but Gemini disabled by local_only and no
            # complete local pipeline: setup passes, no session starts.
            result["setup_reason"] = "local_only_with_key"
        else:
            result["setup_reason"] = None
        if _config_bool(config.get("local_only")) and not has_real_key:
            result["setup_source"] = "local"
        elif has_real_key and not gemini_managed and "genai" not in wrote \
                and existing != (gemini[0] if gemini else None):
            result["setup_source"] = "manual"
        elif has_real_key:
            result["setup_source"] = gemini[1] if gemini else \
                (source_record.get("source")
                 if source_record.get("source") in ("env", "engine")
                 else "manual")
        return result

    def child_env(extra=None, scope_id="workspace"):
        """Environment for terminal/app children: no owner token or API keys."""
        env = {}
        for k in ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "USER", "SHELL",
                  "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"):
            if os.environ.get(k):
                env[k] = os.environ[k]
        if not env.get("HOME") or not (os.path.isdir(env["HOME"]) and os.access(env["HOME"], os.W_OK)):
            env["HOME"] = os.path.join(state_dir, "home")
            try: os.makedirs(env["HOME"], exist_ok=True)
            except Exception: env["HOME"] = workspace
        env.setdefault("TERM", "xterm-256color")
        env["PYTHONUNBUFFERED"] = "1"
        env["WORKSPACE_DIR"] = workspace
        # Persistent wheel cache shared by every scope: a package downloaded
        # for one app (or a previous Run) is reused, not re-fetched.
        try:
            os.makedirs(pip_cache_dir, exist_ok=True)
            env["PIP_CACHE_DIR"] = pip_cache_dir
        except Exception:
            pass
        # Dockerfile once set PIP_NO_CACHE_DIR=1 for the image build;
        # inherited by children it silently defeated PIP_CACHE_DIR, so
        # every install re-downloaded every wheel (>700s for Mark).
        env.pop("PIP_NO_CACHE_DIR", None)
        env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
        env["PIP_NO_INPUT"] = "1"
        # Streamlit first-run welcome prompt reads stdin; backends run
        # with stdin DEVNULL, so it exits 255 before serving. Headless
        # for every app/terminal child, whatever its main.py passes.
        env["STREAMLIT_SERVER_HEADLESS"] = "true"
        env["STREAMLIT_BROWSER_GATHER_USAGE_STATS"] = "false"
        # Native-library cache (plan item 10) if provisioned.
        for cand in (os.path.join(state_dir, "native-libs"),
                     os.path.join(workspace, ".cache", "native-libs")):
            if os.path.isdir(cand):
                env["LD_LIBRARY_PATH"] = cand + os.pathsep + env.get("LD_LIBRARY_PATH", "")
                break
        venv = venv_dir(scope_id)
        if os.path.isfile(os.path.join(venv, "bin", "python")):
            env["VIRTUAL_ENV"] = venv
            env["PATH"] = os.path.join(venv, "bin") + os.pathsep + env.get("PATH", "")
        disp = ensure_display()
        if disp:
            env["DISPLAY"] = disp
            # Xlib.xauth warning fix: always point at a real, readable
            # cookie file (created by ensure_display), never a missing
            # ~/.Xauthority in a HOME the app user cannot read.
            auth = bridge.get("xauthority") or ensure_xauthority()
            if auth:
                env["XAUTHORITY"] = auth
            env.setdefault("QT_QPA_PLATFORM", "xcb")
        else:
            env.setdefault("QT_QPA_PLATFORM", "offscreen")
        runtime = pulse_runtime_dir()
        env["XDG_RUNTIME_DIR"] = runtime
        # Set the audio env UNCONDITIONALLY, even if Pulse is not up yet:
        # the socket path is stable, so an app started before the daemon
        # (or before a daemon restart) can still connect when it appears.
        # Previously a failed first ensure_pulse() left the app with no
        # PULSE_SERVER/ALSA route for its whole lifetime = silent on
        # localhost while the preview (daemon already up) worked.
        ensure_pulse()
        env["PULSE_SERVER"] = f"unix:{runtime}/pulse/native"
        # Pin the bridge devices per-process, not only as server
        # defaults: libpulse (and ALSA's pulse plugin under
        # sounddevice) honours PULSE_SOURCE/PULSE_SINK, so Mark's mic
        # opens agentbench_mic even if the server default source was
        # changed/reset after the app started. Hear worked while Talk
        # did not — the speaker default held, the source is the half
        # that must not drift.
        env["PULSE_SOURCE"] = "agentbench_mic"
        env["PULSE_SINK"] = "agentbench_null"
        env.setdefault("SDL_AUDIODRIVER", "pulseaudio,alsa,dummy")
        # PortAudio/sounddevice goes through ALSA: route ALSA default to
        # Pulse so Mark-LVIII mic/speaker land on the bridge sink/source
        # instead of a nonexistent hardware card. This needs the
        # libasound2-plugins package (pcm type "pulse") in the image --
        # it was missing, so ALSA had NO default device in Docker.
        # ALSA_CONFIG_PATH replaces alsa-lib's top-level file, so list the
        # system alsa.conf FIRST (it hooks the plugin/pcm definitions),
        # then ours overriding the default device.
        try:
            asound = write_asoundrc()
            parts = [c for c in ("/usr/share/alsa/alsa.conf", asound)
                     if os.path.isfile(c)]
            env["ALSA_CONFIG_PATH"] = ":".join(parts)
        except Exception:
            pass
        for k, v in (extra or {}).items():
            if SECRET_ENV_RE.search(k):
                continue
            env[k] = str(v)
        return env

    # -- headless display / audio provisioning (best effort, honest) -------
    def pulse_runtime_dir():
        # The image creates /tmp/agentbench-runtime as root; the
        # entrypoint chowns it, but a stale/root-owned dir (restart,
        # --user run, older image) silently broke Pulse: makedirs
        # succeeded, chmod failed, daemon could not create its socket.
        # Verify writability for THIS user and fall back to a per-uid dir.
        _tmp = tempfile.gettempdir()
        candidates = [os.environ.get("XDG_RUNTIME_DIR"),
                      os.path.join(_tmp, "agentbench-runtime"),
                      os.path.join(_tmp,
                                   f"agentbench-runtime-{os.getuid()}"),
                      os.path.join(state_dir, "xdg-runtime")]
        for runtime in candidates:
            if not runtime:
                continue
            try:
                os.makedirs(runtime, exist_ok=True)
                probe = os.path.join(runtime, ".write-probe")
                with open(probe, "w") as fh:
                    fh.write("ok")
                os.unlink(probe)
                try:
                    os.chmod(runtime, 0o700)
                except Exception:
                    pass
                return runtime
            except Exception:
                continue
        return os.path.join(tempfile.gettempdir(),
                            "agentbench-runtime")

    def pulse_env():
        """Client env (pactl/parec/pacat/app): point at the bridge socket."""
        env = dict(os.environ)
        runtime = pulse_runtime_dir()
        env["XDG_RUNTIME_DIR"] = runtime
        env["PULSE_SERVER"] = f"unix:{runtime}/pulse/native"
        env.setdefault("HOME", os.path.expanduser("~") or workspace)
        return env

    def pulse_daemon_env():
        """Daemon-spawn env: PULSE_SERVER must be ABSENT.

        PulseAudio treats PULSE_SERVER as a user-configured client
        server and refuses to start/autospawn when it is set:
        "User-configured server at unix:.../pulse/native, refusing to
        start/autospawn." The entrypoint exports it for clients, so
        inheriting os.environ here (the old pulse_env() reuse) made
        every backend restart attempt fail that way. Clients keep
        PULSE_SERVER via pulse_env(); only the daemon spawn drops it.
        """
        env = pulse_env()
        env.pop("PULSE_SERVER", None)
        return env

    def _xauth_cookie_file(cand, display_num=None):
        """Create/repair one Xauthority file with a REAL cookie entry.

        An empty touched file still makes python-xlib print
        "Xlib.xauth: warning, no xauthority details available" -- it
        has no entry for the display. Generate a MIT-MAGIC-COOKIE-1
        entry (xauth when available, else write the binary format)
        for :<display_num> and the local hostname, 0600, parent 0700.
        """
        try:
            parent = os.path.dirname(cand) or "."
            os.makedirs(parent, exist_ok=True)
            try: os.chmod(parent, 0o700)
            except Exception: pass
            Path(cand).touch(exist_ok=True)
            os.chmod(cand, 0o600)
            if not os.access(cand, os.R_OK | os.W_OK):
                return None
            num = int(display_num if display_num is not None else 99)
            # Already has an entry for this display?
            if shutil.which("xauth"):
                r = subprocess.run(["xauth", "-f", cand, "list"],
                                   capture_output=True, text=True, timeout=5)
                if r.returncode == 0 and f":{num}" in (r.stdout or ""):
                    return cand
                cookie = secrets.token_hex(16)
                for name in (f":{num}", f"{socket.gethostname()}/unix:{num}"):
                    subprocess.run(["xauth", "-f", cand, "add", name,
                                    "MIT-MAGIC-COOKIE-1", cookie],
                                   capture_output=True, timeout=5)
                os.chmod(cand, 0o600)
                r = subprocess.run(["xauth", "-f", cand, "list"],
                                   capture_output=True, text=True, timeout=5)
                if r.returncode == 0 and f":{num}" in (r.stdout or ""):
                    return cand
            if os.path.getsize(cand) > 0:
                return cand
            # Binary Xauthority fallback: family=256 (local), address=
            # hostname, number="99", name=MIT-MAGIC-COOKIE-1, 16-byte data.
            def field(b):
                return struct.pack(">H", len(b)) + b
            host = socket.gethostname().encode()
            entry = (struct.pack(">H", 256) + field(host) +
                     field(str(num).encode()) +
                     field(b"MIT-MAGIC-COOKIE-1") +
                     field(secrets.token_bytes(16)))
            with open(cand, "ab") as fh:
                fh.write(entry)
            os.chmod(cand, 0o600)
            return cand if os.path.getsize(cand) > 0 else None
        except Exception:
            return None

    def ensure_xauthority(display_num=None):
        """Real Xauthority cookie file, 0600, owned by running user."""
        auth = bridge.get("xauthority")
        if auth and display_num is None and os.path.isfile(auth) and \
                os.path.getsize(auth) > 0 and os.access(auth, os.R_OK | os.W_OK):
            return auth
        candidates = []
        for cand in (os.environ.get("XAUTHORITY"),
                     os.path.join(pulse_runtime_dir(), "Xauthority"),
                     os.path.join(state_dir, "Xauthority"),
                     os.path.join(tempfile.gettempdir(),
                                  "agentbench-Xauthority")):
            if cand and cand not in candidates:
                candidates.append(cand)
        for cand in candidates:
            got = _xauth_cookie_file(cand, display_num)
            if got:
                bridge["xauthority"] = got
                # Some Xlib/Qt paths ignore XAUTHORITY and read
                # $HOME/.Xauthority; mirror the cookie there when HOME
                # is writable so no path warns / hangs on auth.
                try:
                    home = os.environ.get("HOME") or ""
                    if home and os.path.isdir(home) and os.access(home, os.W_OK):
                        dest = os.path.join(home, ".Xauthority")
                        if os.path.realpath(dest) != os.path.realpath(got):
                            shutil.copyfile(got, dest); os.chmod(dest, 0o600)
                except Exception:
                    pass
                return got
        return None

    def _display_num(display):
        m = re.search(r":(\d+)(?:\.\d+)?$", str(display or ""))
        return int(m.group(1)) if m else None

    def _display_socket_ok(num):
        if num is None:
            return False
        path = f"/tmp/.X11-unix/X{num}"
        if not os.path.exists(path):
            return False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.3)
                sock.connect(path)
            return True
        except Exception:
            return False

    def ensure_display():
        """Start/adopt the virtual X display the Qt GUI renders on.

        Root cause of "audio but no GUI, gui/frame 503": the old body
        returned bridge["display"] (None) on the first loop iteration,
        before the Xvfb spawn below it -- unreachable code. With no
        pre-existing X socket, no display ever started, child_env fell
        back to QT_QPA_PLATFORM=offscreen (audio still worked), and
        every frame grab 503'd. Spawn for real here, verify the socket
        accepts, and keep the Xvfb log tail as a plain display_error.
        """
        with bridge["lock"]:
            if bridge["display"]:
                proc = bridge.get("xvfb_proc")
                num = _display_num(bridge["display"])
                if (proc is not None and proc.poll() is None) or \
                        (proc is None and _display_socket_ok(num)):
                    ensure_xauthority(num)
                    bridge["display_ready_at"] = \
                        bridge.get("display_ready_at") or _now()
                    return bridge["display"]
                bridge["display"] = None
                bridge["xvfb_proc"] = None
            env_display = os.environ.get("DISPLAY") or ""
            env_num = _display_num(env_display)
            if env_display and _display_socket_ok(env_num):
                bridge["display"] = env_display
                bridge["xauthority"] = ensure_xauthority(env_num)
                bridge["display_ready_at"] = _now()
                bridge["display_error"] = None
                return bridge["display"]
            xvfb = shutil.which("Xvfb")
            if not xvfb:
                bridge["display_error"] = (
                    "Xvfb is not installed in this container, so no "
                    "virtual display can start and the Qt window renders "
                    "offscreen (audio can still work). Rebuild the image "
                    "(Dockerfile installs xvfb/xauth/xdotool/ffmpeg).")
                return None
            # Xvfb cannot create its socket when /tmp/.X11-unix is
            # missing (fresh container): create it sticky-world-writable
            # like a normal X host.
            try:
                os.makedirs("/tmp/.X11-unix", exist_ok=True)
                os.chmod("/tmp/.X11-unix", 0o1777)
            except Exception:
                pass
            candidates = []
            for num in ([env_num] if env_num is not None else []) + \
                    list(range(99, 120)):
                if num is not None and num not in candidates:
                    candidates.append(num)
            errors = []
            for num in candidates:
                sock = f"/tmp/.X11-unix/X{num}"
                if os.path.exists(sock):
                    if _display_socket_ok(num):
                        bridge["display"] = f":{num}"
                        bridge["xauthority"] = ensure_xauthority(num)
                        bridge["display_ready_at"] = _now()
                        bridge["display_error"] = None
                        log_console("APPS", f"Virtual X display :{num} "
                                            "adopted (existing X socket).")
                        return bridge["display"]
                    # Stale socket from a dead Xvfb: clear it and its
                    # lock (only when the lock pid is gone) and spawn.
                    try:
                        os.unlink(sock)
                    except Exception:
                        continue
                    lock = f"/tmp/.X{num}-lock"
                    try:
                        pid = int(Path(lock).read_text().strip() or 0)
                        os.kill(pid, 0)
                    except Exception:
                        try: os.unlink(lock)
                        except Exception: pass
                auth = ensure_xauthority(num)
                # Cookie auth first; -ac fallback so an auth mismatch
                # never leaves the GUI invisible while audio plays.
                auth_modes = ([["-auth", auth]] if auth else []) + [["-ac"]]
                for auth_argv in auth_modes:
                    argv = [xvfb, f":{num}", "-screen", "0",
                            "1280x800x24", "-nolisten", "tcp"] + auth_argv
                    log_path = os.path.join(state_dir, "xvfb.log")
                    try:
                        log_fh = open(log_path, "ab")
                    except Exception:
                        log_fh = subprocess.DEVNULL
                    try:
                        proc = subprocess.Popen(
                            argv, stdout=log_fh, stderr=log_fh,
                            start_new_session=True)
                    except Exception as exc:
                        errors.append(f":{num} spawn failed: {exc}")
                        continue
                    finally:
                        if log_fh is not subprocess.DEVNULL:
                            try: log_fh.close()
                            except Exception: pass
                    for _ in range(40):
                        if _display_socket_ok(num):
                            bridge["display"] = f":{num}"
                            bridge["xvfb_proc"] = proc
                            bridge["xauthority"] = auth
                            bridge["display_ready_at"] = _now()
                            bridge["display_error"] = None
                            log_console(
                                "APPS",
                                f"Virtual X display :{num} ready (Xvfb "
                                f"{'cookie auth' if auth_argv[0] == '-auth' else '-ac'}).")
                            return bridge["display"]
                        if proc.poll() is not None:
                            break
                        time.sleep(0.1)
                    tail = ""
                    try:
                        tail = Path(log_path).read_bytes()[-400:] \
                            .decode("utf-8", "replace").strip()
                    except Exception:
                        pass
                    errors.append(
                        f":{num} {' '.join(auth_argv[:1])} exited "
                        f"{proc.poll()}" + (f": {tail[-240:]}" if tail else ""))
                    try:
                        if proc.poll() is None:
                            proc.terminate()
                    except Exception:
                        pass
            bridge["display_error"] = (
                "Xvfb could not start a virtual display (" +
                "; ".join(errors[-3:]) + "). The Qt window renders "
                "offscreen until this is fixed; audio can still work.")
            log_console("APPS", "GUI display failed: " +
                        bridge["display_error"])
            return None

    def _pactl(*args, timeout=10):
        return subprocess.run(["pactl", *args], capture_output=True,
                              text=True, timeout=timeout, env=pulse_env())

    def ensure_pulse():
        # GUI status, child_env and speaker capture all call this
        # concurrently; without a lock they raced daemon start and
        # module loads (duplicate sinks, half-built bridge).
        with bridge["pulse_lock"]:
            return _ensure_pulse_locked()

    def _ensure_pulse_locked():
        """Start PulseAudio in-container and build bridge sink/source.

        Root cause of 'PulseAudioService: pa_context_connect() failed':
        no daemon was running (XDG_RUNTIME_DIR unset/unwritable in the
        container, PULSE_SERVER pointing at a socket that never
        existed). Now: private runtime dir 0700, daemon started with
        that env, verified with pactl info, restarted if it died,
        speaker null sink + separate mic sink/virtual source (mic no
        longer monitors the speaker sink), defaults set + unmuted."""
        if bridge["pulse"] and _now() - bridge.get("pulse_checked", 0) < 5:
            return True
        if not (shutil.which("pulseaudio") and shutil.which("pactl")):
            bridge["pulse"] = False
            bridge["pulse_error"] = "pulseaudio/pactl not installed in image"
            return False
        try:
            runtime = pulse_runtime_dir()
            sock = os.path.join(runtime, "pulse", "native")
            # Only probe with pactl (a client carrying PULSE_SERVER)
            # when a socket exists: probing a missing socket makes the
            # client library try to autospawn and log "User-configured
            # server at unix:.../pulse/native, refusing to
            # start/autospawn" -- the exact localhost log Hoang saw.
            info = _pactl("info", timeout=5) if os.path.exists(sock) else None
            if info is None or info.returncode != 0:
                # Stale socket/pid from a dead daemon blocks restart.
                for stale in (os.path.join(runtime, "pulse", "native"),
                              os.path.join(runtime, "pulse", "pid")):
                    try:
                        os.unlink(stale)
                    except Exception:
                        pass
                r = subprocess.run(
                    ["pulseaudio", "--start", "--exit-idle-time=-1",
                     "--daemonize=yes", "--disallow-exit=yes",
                     "--log-target=stderr"],
                    capture_output=True, text=True, timeout=15,
                    env=pulse_daemon_env())
                info = None
                for _ in range(30):
                    if os.path.exists(sock):
                        info = _pactl("info", timeout=5)
                        if info.returncode == 0:
                            break
                    time.sleep(0.2)
                if info is None or info.returncode != 0:
                    bridge["pulse"] = False
                    bridge["pulse_error"] = (
                        "PulseAudio daemon did not start: "
                        + ((r.stderr or r.stdout
                            or (info.stderr if info else "") or "")
                           .strip()[-300:] or "pactl info failed"))
                    log_console("APPS", bridge["pulse_error"])
                    return False
                log_console("APPS", "PulseAudio daemon started "
                                    f"(runtime {runtime}).")
            # EXACT device names, never substrings: the old check
            # `"agentbench_mic" in sources` matched the line for
            # agentbench_mic_sink.monitor, so module-virtual-source
            # was never loaded and agentbench_mic never existed.
            # Hear still worked (speaker sink real); Mark's mic open
            # then died in ALSA's pulse plugin with "Unable to create
            # stream: No such entity" once PULSE_SOURCE pinned it.
            def _names(kind):
                out = _pactl("list", "short", kind).stdout
                return {ln.split()[1] for ln in out.splitlines()
                        if len(ln.split()) > 1}
            load_errors = []
            def _load(*args):
                r = _pactl("load-module", *args)
                if r.returncode != 0:
                    load_errors.append(
                        f"{args[0]}: {(r.stderr or r.stdout or '').strip()[-200:]}")
                return r.returncode == 0
            # Stock default.pa modules move/cork bridge streams:
            # suspend-on-idle starves the virtual source between
            # Talk chunks; rescue-streams relocates pacat to another
            # sink while the process stays alive and written counts
            # advance. The bridge owns its devices; unload both.
            try:
                _mods = {ln.split()[1] for ln in
                         _pactl("list", "short", "modules").stdout.splitlines()
                         if len(ln.split()) > 1}
                for _mod in ("module-suspend-on-idle",
                             "module-rescue-streams"):
                    if _mod in _mods:
                        _pactl("unload-module", _mod)
            except Exception:
                pass
            sinks = _names("sinks")
            if "agentbench_null" not in sinks:
                _load("module-null-sink",
                      "sink_name=agentbench_null",
                      "sink_properties=device.description=AgentBenchSpeaker")
            if "agentbench_mic_sink" not in sinks:
                _load("module-null-sink",
                      "sink_name=agentbench_mic_sink",
                      "sink_properties=device.description=AgentBenchMicFeed")
            sources = _names("sources")
            if "agentbench_mic" in sources:
                # A pre-existing agentbench_mic is NOT proof of correct
                # routing: the first bridge version created it with
                # master=agentbench_null.monitor (the SPEAKER sink), so
                # Mark's own voice fed straight back into his mic with
                # no browser involved. Verify the master every ensure
                # and rebuild the source if it monitors anything but
                # the mic sink. Mark's mic watchdog reopens his stream
                # if the source is recreated under him.
                _master, _owner = None, None
                for _block in _pactl("list", "sources").stdout.split(
                        "Source #"):
                    _fields = {}
                    for _ln in _block.splitlines():
                        if ":" in _ln:
                            _k, _, _v = _ln.partition(":")
                            _fields[_k.strip()] = _v.strip()
                        # A virtual/remap source is NOT itself a monitor:
                        # pactl prints "Monitor of Sink: n/a" for it and
                        # names its real master only in Properties as
                        # device.master_device = "<sink>.monitor". The
                        # old parse read "n/a" as a wrong master and
                        # unloaded + recreated agentbench_mic on EVERY
                        # ensure_pulse (status polls included), killing
                        # Mark's mic stream over and over — mic dead
                        # while every device "existed".
                        if "device.master_device" in _ln and "=" in _ln:
                            _fields["device.master_device"] = (
                                _ln.partition("=")[2].strip()
                                .strip('"').strip("'"))
                    if _fields.get("Name") == "agentbench_mic":
                        _md = _fields.get("device.master_device") or ""
                        if _md.endswith(".monitor"):
                            _master = _md[:-len(".monitor")]
                        elif _md:
                            _master = _md
                        else:
                            _mon = _fields.get("Monitor of Sink")
                            _master = (_mon if _mon and _mon != "n/a"
                                       else None)
                        _owner = _fields.get("Owner Module")
                        break
                bridge["mic_master"] = _master
                # Rebuild ONLY on a known wrong master. Unknown/n/a is
                # not proof of echo routing; rebuilding on it was the
                # mic-killing loop above.
                if _master and _master != "agentbench_mic_sink":
                    log_console(
                        "APPS",
                        f"Echo leak: agentbench_mic monitors {_master} "
                        "(speaker output feeding Mark's mic); rebuilding "
                        "it on agentbench_mic_sink.monitor.")
                    if _owner and _owner.isdigit():
                        _pactl("unload-module", _owner)
                    sources = _names("sources")
            if "agentbench_mic" not in sources:
                _load("module-virtual-source",
                      "source_name=agentbench_mic",
                      "master=agentbench_mic_sink.monitor",
                      "source_properties=device.description=AgentBenchMic")
                bridge["mic_master"] = "agentbench_mic_sink"
            sinks = _names("sinks")
            sources = _names("sources")
            missing = [d for d in ("agentbench_null", "agentbench_mic_sink")
                       if d not in sinks]
            if "agentbench_mic" not in sources:
                missing.append("agentbench_mic (source)")
            if load_errors and missing:
                bridge["pulse"] = False
                bridge["pulse_error"] = (
                    "PulseAudio bridge device load failed: "
                    + "; ".join(load_errors)
                    + " (missing: " + ", ".join(missing) + ")")
                log_console("APPS", bridge["pulse_error"])
                return False
            if missing:
                bridge["pulse"] = False
                bridge["pulse_error"] = (
                    "PulseAudio running but bridge devices missing: "
                    + ", ".join(missing)
                    + " (module-null-sink/virtual-source load failed; "
                      "rebuild the image so pulseaudio is complete)")
                log_console("APPS", bridge["pulse_error"])
                return False
            for _args in (("set-default-sink", "agentbench_null"),
                          ("set-default-source", "agentbench_mic")):
                _r = _pactl(*_args)
                if _r.returncode != 0:
                    bridge["pulse"] = False
                    bridge["pulse_error"] = (
                        f"pactl {' '.join(_args)} failed: "
                        + ((_r.stderr or _r.stdout or "").strip()[-200:]
                           or "device does not exist"))
                    log_console("APPS", bridge["pulse_error"])
                    return False
            for dev in ("agentbench_null", "agentbench_mic_sink"):
                _pactl("set-sink-mute", dev, "0")
                _pactl("set-sink-volume", dev, "100%")
                # A suspended null sink/monitor delivers no frames to
                # the virtual source even though every device exists.
                _pactl("suspend-sink", dev, "0")
            for _src in ("agentbench_mic", "agentbench_mic_sink.monitor",
                         "agentbench_null.monitor"):
                _pactl("set-source-mute", _src, "0")
                _pactl("set-source-volume", _src, "100%")
                _pactl("suspend-source", _src, "0")
            bridge["pulse"] = True
            bridge["pulse_error"] = None
            bridge["pulse_checked"] = _now()
            bridge["pulse_ready_at"] = bridge.get("pulse_ready_at") or _now()
            return True
        except Exception as e:
            bridge["pulse"] = False
            bridge["pulse_error"] = f"PulseAudio setup failed: {e}"
            log_console("APPS", bridge["pulse_error"])
            return False

    # -- per-scope venvs ----------------------------------------------------
    def venv_dir(scope_id):
        key = "workspace" if scope_id == "workspace" else scope_id.split(":", 1)[-1]
        return os.path.join(venvs_dir, re.sub(r"[^A-Za-z0-9._-]", "_", key))

    def venv_python(scope_id):
        p = os.path.join(venv_dir(scope_id), "bin", "python")
        return p if os.path.isfile(p) else sys.executable

    def sanitize_venv(venv, log=None):
        """Isolate an app venv from Agent Bench's own packages.

        Old venvs used --system-site-packages plus an
        agentbench-parent.pth pointing at the server interpreter's
        site-packages. pip then saw e.g. cryptography 51 /
        google-genai 3.12 OUTSIDE the venv, and installing Mark's
        older pinned versions tried to uninstall distributions pip
        does not own ("Can't uninstall 'google-genai'. No files were
        found to uninstall", same for cryptography) -- a 1481s
        install that never cleanly lands. App requirements must
        install into, and only into, the app venv (state volume).
        Existing venv packages are kept; only the leak is removed.
        Broken dist-info (no/empty RECORD) inside the venv is also
        dropped so pip never tries that uninstall either; package
        files stay and are overwritten by the reinstall.
        """
        changed = []
        cfg = Path(venv, "pyvenv.cfg")
        try:
            text = cfg.read_text(encoding="utf-8", errors="replace")
            fixed = re.sub(r"(?im)^(include-system-site-packages\s*=\s*)true\s*$",
                           r"\g<1>false", text)
            if fixed != text:
                cfg.write_text(fixed, encoding="utf-8")
                changed.append("system site-packages disabled")
        except Exception:
            pass
        for lib in Path(venv).glob("lib/python*/site-packages"):
            pth = lib / "agentbench-parent.pth"
            if pth.is_file():
                try:
                    pth.unlink()
                    changed.append("parent site-packages path removed")
                except Exception:
                    pass
            for dist in lib.glob("*.dist-info"):
                record = dist / "RECORD"
                try:
                    broken = (not record.is_file()
                              or record.stat().st_size == 0)
                except Exception:
                    broken = True
                if broken:
                    shutil.rmtree(dist, ignore_errors=True)
                    changed.append(f"broken metadata removed: {dist.name}")
        if changed and log:
            log("App environment isolated from Agent Bench packages ("
                + "; ".join(changed) + ").\n")
        return changed

    def ensure_venv(scope_id, log=None):
        venv = venv_dir(scope_id)
        py = os.path.join(venv, "bin", "python")
        if os.path.isfile(py):
            sanitize_venv(venv, log)
            return py
        if log:
            log(f"Creating Python environment for {scope_id} at {venv} …\n")
        # NO --system-site-packages and no parent .pth: see
        # sanitize_venv. An app that needs FastAPI etc. lists it in
        # its own requirements.txt (import audit appends it).
        r = subprocess.run([sys.executable, "-m", "venv", venv],
                           capture_output=True, text=True, timeout=300,
                           env=child_env(scope_id=scope_id))
        if r.returncode != 0 or not os.path.isfile(py):
            raise RuntimeError(f"venv creation failed: {(r.stderr or r.stdout)[-500:]}")
        sanitize_venv(venv, log)
        return py

    # -- background jobs (terminal / run-file / pip / import) ---------------
    def history_path():
        return os.path.join(state_dir, "ide_history.json")

    def load_history():
        try:
            with open(history_path(), encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def record_history(scope_id, shell, session_id, command):
        try:
            hist = load_history()
            key = f"{scope_id}|{shell}|{session_id}"
            entries = [e for e in hist.get(key, []) if e != command]
            entries.append(command)
            hist[key] = entries[-200:]
            tmp = history_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(hist, f)
            os.replace(tmp, history_path())
        except Exception:
            pass

    def job_view(job, offset=0):
        out = job["output"]
        return {
            "id": job["id"], "kind": job["kind"], "scope": job["scope"],
            "shell": job.get("shell"), "command": job.get("command"),
            "cwd": (rel_of(job["cwd"]) if job.get("cwd") and
                    (job["cwd"] == workspace or
                     job["cwd"].startswith(workspace + os.sep))
                    else job.get("cwd")),
            "cwd_abs": job.get("cwd"),
            "status": job["status"],  # running|done|failed|cancelled|timeout
            "exit_code": job.get("exit_code"),
            "started": job["started"], "finished": job.get("finished"),
            "elapsed": round((job.get("finished") or _now()) - job["started"], 1),
            "timeout": job["timeout"],
            "output": out[offset:], "output_offset": offset,
            "output_total": len(out), "truncated": job.get("truncated", False),
            "attempts": job.get("attempts", 1),
            "resumed": bool(job.get("resumed")),
            "message": job.get("message"),
            "rerun_hint": job.get("message") or (
                f"Timed out after {job['timeout']}s — re-run with "
                f"timeout={INSTALL_TIMEOUT} for install/setup commands."
                if job["status"] == "timeout" and job["timeout"] < INSTALL_TIMEOUT
                else None),
        }

    def _signal_name(code):
        try:
            return signal.Signals(-int(code)).name
        except Exception:
            return f"signal {-int(code)}"

    def _is_interrupted(code, timed_out):
        # Direct child killed by a signal -> negative code. Through a shell
        # (terminal `python -m pip …`) the same death is reported as
        # 128+signal, e.g. 137 for SIGKILL (OOM / runner kill).
        return bool(timed_out or code is None or code < 0
                    or 128 < code <= 128 + 64)

    def _interrupted_reason(code, timed_out, timeout):
        if timed_out:
            return f"timed out after {timeout}s"
        if code is not None and code < 0:
            return f"was killed by {_signal_name(code)} (exit {code})"
        if code is not None and 128 < code <= 128 + 64:
            return (f"was killed by {_signal_name(-(code - 128))} "
                    f"(exit {code})")
        if code is None:
            return "stopped without reporting an exit code"
        return f"failed (exit {code})"

    def _is_resumable_pip(kind, command, argv):
        if kind == "pip-install":
            return True
        text = command or " ".join(str(a) for a in (argv or []))
        return bool(PIP_INSTALL_RE.search(text or ""))

    def _run_streaming(argv, cwd, env, append, job, timeout, on_line=None):
        """Run argv streaming live output; enforce deadline/cancel even
        when the child prints nothing (the old readline() loop only checked
        after a line arrived, so a silent pip download could hang past its
        timeout and then die with no exit code reported).
        Returns (exit_code, timed_out). Timeout -> 124, cancel -> 130,
        signal death keeps its negative code so the caller can say why."""
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            start_new_session=True)
        job["proc"] = proc
        deadline = _now() + timeout
        timed_out = False
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""

        def emit(text):
            nonlocal pending
            if not text:
                return
            append(text)
            if on_line is not None:
                pending += text
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    on_line(line)

        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        os.set_blocking(fd, False)
        sel = selectors.DefaultSelector()
        sel.register(fd, selectors.EVENT_READ)
        try:
            while True:
                if job["status"] == "cancelled":
                    _kill_tree(proc)
                    break
                if _now() > deadline and proc.poll() is None:
                    timed_out = True
                    _kill_tree(proc)
                    break
                events = sel.select(timeout=0.2)
                for _key, _mask in events:
                    try:
                        chunk = os.read(fd, 65536)
                    except BlockingIOError:
                        chunk = b""
                    except OSError:
                        chunk = b""
                    if chunk:
                        emit(decoder.decode(chunk))
                    else:
                        sel.unregister(fd)
                if proc.poll() is not None:
                    # Drain whatever is left, briefly.
                    for _ in range(20):
                        try:
                            chunk = os.read(fd, 65536)
                        except Exception:
                            break
                        if not chunk:
                            break
                        emit(decoder.decode(chunk))
                    break
        finally:
            sel.close()
            try:
                emit(decoder.decode(b"", final=True))
            except Exception:
                pass
            if pending and on_line is not None:
                on_line(pending)
            try:
                proc.stdout.close()
            except Exception:
                pass
        code = proc.wait()
        if job["status"] == "cancelled":
            return JOB_CANCELLED_EXIT, False
        if timed_out:
            return JOB_TIMEOUT_EXIT, True
        return code, False

    def _resume_note(reason):
        return (f"\n[pip install {reason} — resuming automatically "
                f"(attempt 2 of 2) with python -m pip; packages already "
                f"installed stay installed and cached wheels are reused, "
                f"so no manual re-run is needed]\n")

    def start_job(kind, scope_id, cwd, argv=None, fn=None, shell=None,
                  command=None, timeout=None, env_extra=None):
        resumable_pip = _is_resumable_pip(kind, command, argv)
        if command and SERVER_RE.search(command):
            # Server command: ignore Timeout picker, run until Cancel.
            timeout = SERVER_TIMEOUT
        elif timeout is None:
            timeout = INSTALL_TIMEOUT if command and INSTALL_RE.search(command) else DEFAULT_TIMEOUT
        timeout = max(1, min(int(timeout), SERVER_TIMEOUT))
        job = {"id": uuid.uuid4().hex[:16], "kind": kind, "scope": scope_id,
               "shell": shell, "command": command, "cwd": cwd,
               "status": "running", "exit_code": None, "started": _now(),
               "finished": None, "timeout": timeout, "output": "",
               "proc": None, "truncated": False, "attempts": 1,
               "resumed": False, "message": None}
        with jobs_lock:
            jobs[job["id"]] = job
            # Keep the registry bounded; finished jobs go first.
            if len(jobs) > 100:
                for jid in [j for j, v in jobs.items() if v["status"] != "running"][:20]:
                    jobs.pop(jid, None)

        def append(text):
            if not text:
                return
            job["output"] += text
            if len(job["output"]) > MAX_JOB_OUTPUT:
                job["output"] = job["output"][-MAX_JOB_OUTPUT:]
                job["truncated"] = True

        job["append"] = append

        def runner():
            try:
                if fn is not None:
                    code = fn(append, job)
                    code = 0 if code is None else int(code)
                    job["exit_code"] = code
                    if job["status"] == "cancelled":
                        job["exit_code"] = JOB_CANCELLED_EXIT
                        job["message"] = "Cancelled."
                    elif code == 0:
                        job["status"] = "done"
                        if job.get("resumed"):
                            job["message"] = ("pip install resumed automatically "
                                              "and completed.")
                    elif code == -2:
                        job["status"] = "timeout"
                        job["exit_code"] = JOB_TIMEOUT_EXIT
                        job["message"] = (
                            f"Timed out after {timeout}s"
                            + (" even after one automatic resume; packages "
                               "already installed and cached wheels are kept."
                               if job.get("resumed") else "."))
                    else:
                        job["status"] = "failed"
                        job["message"] = _interrupted_reason(code, False, timeout)
                        job["message"] = job["message"][0].upper() + job["message"][1:] + "."
                else:
                    attempt = 0
                    while True:
                        attempt += 1
                        job["attempts"] = attempt
                        code, timed_out = _run_streaming(
                            argv, cwd, child_env(env_extra, scope_id),
                            append, job, timeout)
                        interrupted = _is_interrupted(code, timed_out)
                        if (resumable_pip and interrupted and attempt == 1
                                and job["status"] != "cancelled"):
                            job["resumed"] = True
                            append(_resume_note(_interrupted_reason(
                                code, timed_out, timeout)))
                            log_console("IDE", "pip install interrupted; "
                                               "resuming automatically once")
                            continue
                        break
                    job["exit_code"] = int(code)
                    if job["status"] == "cancelled":
                        job["message"] = "Cancelled."
                    elif timed_out:
                        job["status"] = "timeout"
                        append(f"\n[timed out after {timeout}s"
                               + (" on the resumed attempt" if job["resumed"] else "")
                               + "]\n")
                        job["message"] = (
                            f"Timed out after {timeout}s"
                            + (" even after one automatic resume; packages "
                               "already installed and cached wheels are kept."
                               if job["resumed"] else "."))
                    elif code == 0:
                        job["status"] = "done"
                        if job["resumed"]:
                            append("\n[pip install resumed automatically "
                                   "and completed]\n")
                            job["message"] = ("pip install resumed automatically "
                                              "and completed.")
                    else:
                        job["status"] = "failed"
                        reason = _interrupted_reason(code, False, timeout)
                        job["message"] = reason[0].upper() + reason[1:] + (
                            " after one automatic resume." if job["resumed"]
                            else ".")
                        append(f"\n[{job['message']}]\n")
            except Exception as e:  # plain failure, never a generic shrug
                append(f"\n[error: {e}]\n")
                if job["status"] == "running":
                    job["status"] = "failed"
                    job["exit_code"] = job.get("exit_code") or 1
                    job["message"] = f"Runner error: {e}"
            finally:
                if job["status"] == "running":
                    job["status"] = "failed"
                if job.get("exit_code") is None:
                    job["exit_code"] = (JOB_CANCELLED_EXIT
                                        if job["status"] == "cancelled" else 1)
                job["finished"] = _now()
                job["proc"] = None

        threading.Thread(target=runner, daemon=True,
                         name=f"twelfth-job-{job['id']}").start()
        return job

    def _kill_tree(proc):
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass

    def session_cwd(scope_id, root, shell, session_id, requested=None):
        key = (session_id or "default", shell, scope_id)
        if requested:
            # Frontend stores job.cwd (workspace-relative inside the
            # workspace, absolute outside it) and sends it back. Accept
            # both; the terminal is owner-gated code execution, so cd
            # is not confined to the workspace (cd .., cd /app, cd ~
            # must work like a real shell). A stale stored cwd (folder
            # deleted / from another machine) must NOT reset a live
            # session -- fall through to the session cwd below.
            try:
                cand = os.path.realpath(requested) if os.path.isabs(requested) \
                    else inside(workspace, requested)
                if os.path.isdir(cand):
                    prev = sessions.get(key, {}).get("prev")
                    sessions[key] = {"cwd": cand, "prev": prev}
                    return cand, key
            except ValueError:
                pass
        cur = sessions.get(key, {}).get("cwd")
        if not cur or not os.path.isdir(cur):
            cur = root
            sessions[key] = {"cwd": cur,
                             "prev": sessions.get(key, {}).get("prev")}
        return cur, key

    def _split_shell_segments(command):
        """Split on && / ; outside quotes -> [(segment, separator)]."""
        parts, buf, quote, i = [], [], None, 0
        while i < len(command):
            ch = command[i]
            if quote:
                buf.append(ch)
                if ch == quote:
                    quote = None
                i += 1
            elif ch in ("'", '"'):
                quote = ch; buf.append(ch); i += 1
            elif ch == "\\" and i + 1 < len(command):
                buf.append(command[i:i + 2]); i += 2
            elif command.startswith("&&", i):
                parts.append(("".join(buf).strip(), "&&")); buf = []; i += 2
            elif ch == ";":
                parts.append(("".join(buf).strip(), ";")); buf = []; i += 1
            else:
                buf.append(ch); i += 1
        parts.append(("".join(buf).strip(), ""))
        return [(seg, sep) for seg, sep in parts if seg]

    def shell_argv(shell, command, scope_id):
        sh = (shell or "bash").lower()
        if sh == "powershell":
            sh = "pwsh"
        if sh not in SHELLS:
            raise ValueError(f"Unknown shell {shell!r}; use one of {', '.join(SHELLS)}.")
        # Never bare pip/pip3, and never a stray python3: either may belong
        # to a different interpreter than the app scope. Rewrite both to
        # the scope python's -m pip (Hoang's localhost rule).
        # Hoang's Windows sequence paste-runs (preview parity):
        # .venv\Scripts\python -> .venv/bin/python before bash eats
        # the backslashes; bare `pip install` defaults to
        # -r requirements.txt when present in cwd (handled by caller
        # cwd check via env var-free rewrite below for the common form).
        command = re.sub(r"(\.venv)\\Scripts\\(python(?:\.exe)?)",
                         r"\1/bin/python", command)
        command = re.sub(r"(^|&&|\|\||;)\s*(?:pip3?|python3?\s+-m\s+pip)\s+",
                         r"\1 " + venv_python(scope_id) + " -m pip ",
                         command)
        if sh == "python":
            return sh, [venv_python(scope_id), "-u", "-c", command]
        if sh == "node":
            exe = shutil.which("node")
            if not exe:
                raise ValueError("Node.js is not installed on this server.")
            return sh, [exe, "-e", command]
        if sh == "pwsh":
            exe = shutil.which("pwsh") or shutil.which("powershell")
            if not exe:
                raise ValueError("PowerShell (pwsh) is not installed on this server; "
                                 "provision pwsh 7.7.1 into the cache or install it "
                                 "on the host — .ps1 files cannot run without it.")
            return sh, [exe, "-NoLogo", "-NoProfile", "-Command", command]
        exe = shutil.which(sh) or ("/bin/bash" if sh == "bash" else "/bin/sh")
        return sh, [exe, "--noprofile", "--norc", "-c", command] if sh == "bash" \
            else [exe, "-c", command]

    # ======================================================================
    # Status (ungated, reveals only whether the gate is configured)
    # ======================================================================
    @app.get("/api/twelfth/status")
    def twelfth_status():
        return {"ok": True, "owner_gate_configured": bool(owner_token()),
                "shells": {s: bool(shutil.which("pwsh" if s in ("pwsh", "powershell") else s))
                           for s in SHELLS},
                "xvfb": bool(shutil.which("Xvfb")), "xdotool": bool(shutil.which("xdotool")),
                "pulseaudio": bool(shutil.which("pulseaudio")),
                "app_ports": app_ports,
                "inline_script_apps": sorted(INLINE_SCRIPT_APPS)}

    # ======================================================================
    # Web IDE: scopes + files (plan items 3, 7)
    # ======================================================================
    @app.get("/api/twelfth/ide/scopes")
    def ide_scopes(request: Request):
        if (r := gate(request)) is not None:
            return r
        scopes = [{"id": "workspace", "name": "Workspace", "label": "Workspace", "path": "."}]
        if os.path.isdir(apps_dir):
            for entry in sorted(os.listdir(apps_dir)):
                if os.path.isdir(os.path.join(apps_dir, entry)):
                    scopes.append({"id": f"app:{entry}", "name": entry, "label": entry,
                                   "path": rel_of(os.path.join(apps_dir, entry))})
        return {"ok": True, "scopes": scopes}

    @app.get("/api/twelfth/ide/files")
    def ide_files(request: Request, scope: str = "workspace", path: str = ""):
        if (r := gate(request)) is not None:
            return r
        try:
            root, scope_id = scope_root(scope)
            base = inside(root, path)
        except ValueError as e:
            return _err(400, str(e))
        if not os.path.isdir(base):
            return _err(404, f"Folder not found in scope {scope_id}: {path or '.'}")
        entries = []
        for entry in sorted(os.listdir(base),
                            key=lambda n: (not os.path.isdir(os.path.join(base, n)), n.lower())):
            full = os.path.join(base, entry)
            try:
                st = os.stat(full)
            except OSError:
                continue
            entries.append({
                "name": entry,
                "path": os.path.relpath(full, root).replace(os.sep, "/"),
                "workspace_path": rel_of(full),
                "kind": "dir" if os.path.isdir(full) else "file",
                "size": st.st_size if os.path.isfile(full) else None,
                "modified": st.st_mtime,
                "executable": bool(st.st_mode & 0o111),
            })
        # UI contract (preview parity): recursive `files` list; the
        # one-level `entries` alone left the localhost IDE list empty
        # ("No files in this scope") while preview listed everything.
        files, truncated = [], False
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in
                                 ("node_modules", ".twelfth", ".git",
                                  "__pycache__"))
            rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
            for d in list(dirnames):
                if d in (".venv", "venv"):
                    # Visible like preview, never descended (thousands
                    # of package files would flood the list).
                    files.append({"path": ((rel_dir + "/" + d + "/")
                                           if rel_dir != "." else d + "/"),
                                  "kind": "dir",
                                  "label": "📁 " + d + "/ Python environment"})
                    dirnames.remove(d)
            for fn in sorted(filenames):
                files.append({"path": ((rel_dir + "/" + fn)
                                       if rel_dir != "." else fn),
                              "kind": "file"})
                if len(files) >= 5000:
                    truncated = True
                    break
            if truncated:
                break
        return {"ok": True, "scope": scope_id, "path": path,
                "cwd": rel_of(base), "entries": entries,
                "files": files, "truncated": truncated}

    @app.get("/api/twelfth/ide/file")
    def ide_read(request: Request, scope: str = "workspace", path: str = ""):
        if (r := gate(request)) is not None:
            return r
        try:
            root, scope_id = scope_root(scope)
            full = inside(root, path)
        except ValueError as e:
            return _err(400, str(e))
        if not os.path.isfile(full):
            return _err(404, f"File not found: {path}")
        # gate() above is owner-authenticated: the owner may edit the
        # live workspace secret config here (never served unauthenticated,
        # never via app static/relay routes).
        if os.path.getsize(full) > MAX_TEXT_BYTES:
            return _err(413, f"File is larger than {MAX_TEXT_BYTES // 1024} KB; "
                             "open it from Files/download instead.")
        raw = Path(full).read_bytes()
        if b"\x00" in raw[:8192]:
            return _err(415, "Binary file — the IDE editor only opens text files.")
        return {"ok": True, "scope": scope_id, "path": path,
                "workspace_path": rel_of(full),
                "content": raw.decode("utf-8", errors="replace"),
                "size": len(raw), "modified": os.path.getmtime(full)}

    @app.post("/api/twelfth/ide/file")
    @app.put("/api/twelfth/ide/file")
    def ide_write(request: Request, req: IdeFileWrite):
        if (r := gate(request)) is not None:
            return r
        if len(req.content.encode("utf-8")) > MAX_TEXT_BYTES:
            return _err(413, "Content too large for the IDE editor.")
        try:
            root, scope_id = scope_root(req.scope)
            full = inside(root, req.path)
        except ValueError as e:
            return _err(400, str(e))
        base = os.path.basename(full).lower()
        secret = base in ("api_keys.json", "engine_config.json",
                          "token.json", "client_secrets.json") or \
            base.startswith(".env")
        if secret and base.endswith(".json"):
            try:
                json.loads(req.content)
            except Exception as e:
                return _err(400, f"Refusing to save invalid JSON to "
                                 f"workspace/{rel_of(full)}: {e}. "
                                 "Existing file left unchanged.")
        try:
            os.makedirs(os.path.dirname(full), exist_ok=True)
            for _d in (os.path.dirname(full),):
                try:
                    os.chmod(_d, (os.stat(_d).st_mode & 0o777) | 0o700)
                except OSError:
                    pass
            if os.path.isfile(full):
                try:
                    os.chmod(full, (os.stat(full).st_mode & 0o777) | 0o600)
                except OSError:
                    pass
            tmp = full + f".tmp-{secrets.token_hex(4)}"
            Path(tmp).write_text(req.content, encoding="utf-8")
            try:
                os.chmod(tmp, 0o600 if secret else 0o644)
            except OSError:
                pass
            os.replace(tmp, full)
        except OSError as e:
            return _err(400, f"Could not save workspace/{rel_of(full)}: {e}. "
                             "Check host ./workspace is writable, then recreate "
                             "(never down -v).")
        log_console("IDE", f"Wrote {rel_of(full)} ({len(req.content)} chars)")
        return {"ok": True, "scope": scope_id, "path": req.path,
                "workspace_path": rel_of(full), "size": os.path.getsize(full)}

    @app.post("/api/twelfth/ide/create")
    def ide_create(request: Request, req: IdeCreate):
        if (r := gate(request)) is not None:
            return r
        try:
            root, scope_id = scope_root(req.scope)
            full = inside(root, req.path)
        except ValueError as e:
            return _err(400, str(e))
        if os.path.exists(full):
            return _err(409, f"Already exists: {req.path}")
        if req.kind == "dir":
            os.makedirs(full)
        else:
            os.makedirs(os.path.dirname(full), exist_ok=True)
            Path(full).write_text(req.content or "", encoding="utf-8")
        return {"ok": True, "scope": scope_id, "path": req.path, "kind": req.kind}

    @app.post("/api/twelfth/ide/delete")
    def ide_delete(request: Request, req: IdeDelete):
        if (r := gate(request)) is not None:
            return r
        try:
            root, scope_id = scope_root(req.scope)
            full = inside(root, req.path)
        except ValueError as e:
            return _err(400, str(e))
        if full == root:
            return _err(400, "Refusing to delete the scope root.")
        if not os.path.exists(full):
            return _err(404, f"Not found: {req.path}")
        try:
            try:
                os.chmod(os.path.dirname(full),
                         (os.stat(os.path.dirname(full)).st_mode & 0o777) | 0o700)
                if os.path.isfile(full):
                    os.chmod(full, (os.stat(full).st_mode & 0o777) | 0o600)
            except OSError:
                pass
            if os.path.isdir(full):
                shutil.rmtree(full)
            else:
                os.remove(full)
        except OSError as e:
            return _err(400, f"Could not delete workspace/{rel_of(full)}: {e}")
        log_console("IDE", f"Deleted {rel_of(full)}")
        return {"ok": True, "scope": scope_id, "path": req.path}

    @app.post("/api/twelfth/ide/rename")
    def ide_rename(request: Request, req: IdeRename):
        if (r := gate(request)) is not None:
            return r
        try:
            root, scope_id = scope_root(req.scope)
            src, dst = inside(root, req.path), inside(root, req.new_path)
        except ValueError as e:
            return _err(400, str(e))
        if not os.path.exists(src):
            return _err(404, f"Not found: {req.path}")
        if os.path.exists(dst):
            return _err(409, f"Already exists: {req.new_path}")
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.rename(src, dst)
        except OSError as e:
            return _err(400, f"Could not rename workspace/{rel_of(src)}: {e}")
        return {"ok": True, "scope": scope_id, "path": req.new_path}

    @app.post("/api/twelfth/ide/run-file")
    def ide_run_file(request: Request, req: RunFile):
        if (r := gate(request)) is not None:
            return r
        try:
            root, scope_id = scope_root(req.scope)
            full = inside(root, req.path)
        except ValueError as e:
            return _err(400, str(e))
        if not os.path.isfile(full):
            return _err(404, f"File not found: {req.path}")
        ext = os.path.splitext(full)[1].lower()
        if ext == ".py":
            argv = [venv_python(scope_id), "-u", full] + req.args
        elif ext in (".sh", ".bash"):
            argv = [shutil.which("bash") or "/bin/bash", full] + req.args
        elif ext in (".js", ".mjs", ".cjs"):
            if not shutil.which("node"):
                return _err(503, "Node.js is not installed on this server.")
            argv = [shutil.which("node"), full] + req.args
        elif ext == ".ps1":
            exe = shutil.which("pwsh") or shutil.which("powershell")
            if not exe:
                return _err(503, "PowerShell (pwsh) is not installed on this server.")
            argv = [exe, "-NoLogo", "-NoProfile", "-File", full] + req.args
        elif os.access(full, os.X_OK):
            argv = [full] + req.args
        else:
            return _err(415, f"Don't know how to run {ext or 'this file'}; "
                             "supported: .py .sh .js .ps1 or an executable file.")
        job = start_job("run-file", scope_id, os.path.dirname(full), argv=argv,
                        command=f"run {req.path}", timeout=req.effective_timeout)
        return {"ok": True, "job": job_view(job)}

    # ======================================================================
    # Terminal jobs: cd persistence, history, cancel, polling (items 3-7,11,16)
    # ======================================================================
    @app.post("/api/twelfth/ide/terminal/run")
    def terminal_run(request: Request, req: TerminalRun):
        if (r := gate(request)) is not None:
            return r
        command = (req.command or "").strip()
        if not command:
            return _err(400, "Empty command.")
        try:
            root, scope_id = scope_root(req.scope)
            shell = "pwsh" if (req.shell or "bash").lower() == "powershell" \
                else (req.shell or "bash").lower()
            cwd, key = session_cwd(scope_id, root, shell, req.session_id, req.cwd)
        except ValueError as e:
            return _err(400, str(e))
        record_history(scope_id, shell, req.session_id, command)

        # cd / pwd are handled here so the directory persists per
        # session+scope+shell. Leading cd segments (cd X, cd X && rest,
        # cd X; rest, cd X && cd Y && rest) update the session, then
        # rest runs there. Quoted/escaped spaces via shlex; cd -, cd ~,
        # cd ~/sub, cd .. and absolute paths all work -- the owner-gated
        # terminal is a real shell, not confined to the workspace
        # (previously cd .. at the root / cd /app / cd ~/apps returned
        # "cd would leave the workspace", and cd X; pwd ran in a
        # subshell so nothing persisted: "unable to cd in any
        # directory on localhost").
        rest = command
        segments = _split_shell_segments(command)
        consumed = 0
        while consumed < len(segments):
            seg = segments[consumed][0]
            try:
                words = shlex.split(seg)
            except ValueError:
                words = seg.split()
            if not words or words[0].lower() not in ("cd", "chdir", "set-location"):
                break
            if len(words) > 2:
                break  # not a plain cd; let the shell report it
            arg = words[1] if len(words) == 2 else ""
            if arg == "-":
                target = sessions.get(key, {}).get("prev") or cwd
            elif arg in ("", "~"):
                target = root
            elif arg.startswith("~/"):
                target = os.path.realpath(os.path.join(root, arg[2:]))
            elif arg.startswith("~"):
                target = os.path.realpath(os.path.expanduser(arg))
            else:
                target = os.path.realpath(os.path.join(cwd, arg))
            if not os.path.isdir(target):
                job = start_job("terminal", scope_id, cwd,
                                fn=lambda a, j, t=target, g=arg: (
                                    a(f"cd: no such directory: {g or t}\n"), 1)[1],
                                shell=shell, command=command,
                                timeout=req.effective_timeout)
                return {"ok": True, "job": job_view(job),
                        "cwd": job_view(job)["cwd"]}
            if target != cwd:
                sessions[key] = {"cwd": target, "prev": cwd}
            else:
                sessions[key] = {"cwd": target,
                                 "prev": sessions.get(key, {}).get("prev")}
            cwd = target
            consumed += 1
        if consumed:
            rest = " && ".join(seg for seg, _ in segments[consumed:])
            if not rest:
                job = start_job("terminal", scope_id, cwd,
                                fn=lambda a, j, t=cwd: (a(t + "\n"), 0)[1],
                                shell=shell, command=command,
                                timeout=req.effective_timeout)
                return {"ok": True, "job": job_view(job),
                        "cwd": job_view(job)["cwd"]}
        if rest == "pwd":
            job = start_job("terminal", scope_id, cwd,
                            fn=lambda a, j, t=cwd: (a(t + "\n"), 0)[1],
                            shell=shell, command=command,
                            timeout=req.effective_timeout)
            return {"ok": True, "job": job_view(job),
                    "cwd": job_view(job)["cwd"]}
        if PIP_INSTALL_RE.search(rest):
            # Install into this scope's own environment, creating it first
            # if needed, so packages persist for later commands/app runs.
            try:
                ensure_venv(scope_id)
            except Exception as e:
                return _err(503, f"Could not create the Python environment "
                                 f"for {scope_id}: {e}")
        try:
            shell, argv = shell_argv(shell, rest, scope_id)
        except ValueError as e:
            return _err(503, str(e))
        job = start_job("terminal", scope_id, cwd, argv=argv, shell=shell,
                        command=command, timeout=req.effective_timeout)
        return {"ok": True, "job": job_view(job),
                "cwd": job_view(job)["cwd"]}

    @app.get("/api/twelfth/ide/terminal/jobs")
    def terminal_jobs(request: Request):
        if (r := gate(request)) is not None:
            return r
        with jobs_lock:
            items = sorted(jobs.values(), key=lambda j: -j["started"])[:50]
        return {"ok": True, "jobs": [job_view(j, offset=len(j["output"])) for j in items]}

    @app.get("/api/twelfth/ide/terminal/jobs/latest")
    def terminal_job_latest(request: Request, scope: str = "workspace",
                            shell: str = ""):
        if (r := gate(request)) is not None:
            return r
        with jobs_lock:
            items = [j for j in jobs.values()
                     if j["scope"] == scope
                     and (not shell or j.get("shell") == shell)]
            items.sort(key=lambda j: -j["started"])
        if not items:
            return _err(404, "No terminal job yet for this scope/shell.")
        job = items[0]
        return {"ok": True, "job_id": job["id"], "job": job_view(job)}

    @app.get("/api/twelfth/ide/terminal/jobs/{job_id}")
    def terminal_job(request: Request, job_id: str, offset: int = 0):
        if (r := gate(request)) is not None:
            return r
        job = jobs.get(job_id)
        if not job:
            return _err(404, f"Unknown job {job_id} (it may have been pruned; "
                             "re-run the command).")
        return {"ok": True, "job": job_view(job, offset=max(0, offset))}

    @app.post("/api/twelfth/ide/terminal/jobs/{job_id}/cancel")
    def terminal_cancel(request: Request, job_id: str):
        if (r := gate(request)) is not None:
            return r
        job = jobs.get(job_id)
        if not job:
            return _err(404, f"Unknown job {job_id}.")
        proc = job.get("proc")
        if job["status"] == "running":
            job["status"] = "cancelled"
            if proc is not None:
                threading.Thread(target=_kill_tree, args=(proc,), daemon=True).start()
            job["append"]("\n[cancelled]\n")
        return {"ok": True, "job": job_view(job)}

    @app.get("/api/twelfth/ide/terminal/history")
    def terminal_history(request: Request, scope: str = "workspace",
                         shell: str = "bash", session_id: str = "default"):
        if (r := gate(request)) is not None:
            return r
        try:
            _, scope_id = scope_root(scope)
        except ValueError as e:
            return _err(400, str(e))
        shell = "pwsh" if shell.lower() == "powershell" else shell.lower()
        hist = load_history()
        return {"ok": True, "scope": scope_id, "shell": shell,
                "history": hist.get(f"{scope_id}|{shell}|{session_id}", [])}

    @app.get("/api/twelfth/ide/terminal/complete")
    def terminal_complete_get(request: Request, scope: str = "workspace",
                              cwd: str = "", prefix: str = "",
                              input: str = "", shell: str = "bash"):
        # Frontend Tab completion: GET ?scope=&cwd=&prefix=<word>
        text = input or (("cd " + prefix) if prefix else "")
        return terminal_complete(request, CompleteReq(
            scope=scope, shell=shell, input=text))

    @app.post("/api/twelfth/ide/terminal/complete")
    def terminal_complete(request: Request, req: CompleteReq):
        """Tab completion: paths (cd/scripts) first, then commands + history."""
        if (r := gate(request)) is not None:
            return r
        try:
            root, scope_id = scope_root(req.scope)
            shell = "pwsh" if (req.shell or "bash").lower() == "powershell" \
                else (req.shell or "bash").lower()
            cwd, _ = session_cwd(scope_id, root, shell, req.session_id)
        except ValueError as e:
            return _err(400, str(e))
        text = req.input or ""
        cursor = len(text) if req.cursor is None else max(0, min(req.cursor, len(text)))
        before = text[:cursor]
        token_match = re.search(r"([^\s;|&]*)$", before)
        token = token_match.group(1) if token_match else ""
        start = cursor - len(token)
        words = before[:start].strip().split()
        first_word = not words
        matches, kind = [], "path"
        # Path completion when the token looks like a path or follows a
        # file-taking command (cd, python3, bash, pwsh, ./run …).
        file_cmds = {"cd", "python", "python3", "bash", "sh", "node", "pwsh",
                     "powershell", "cat", "ls", "rm", "cp", "mv", "chmod"}
        want_path = ("/" in token or token.startswith((".", "~"))
                     or (words and words[-1].lower() in file_cmds)
                     or (words and words[0].lower() in file_cmds))
        if want_path:
            dir_part, _, base = token.rpartition("/")
            search_dir = os.path.realpath(os.path.join(
                cwd, os.path.expanduser(dir_part))) if dir_part else cwd
            if not os.path.isdir(search_dir):
                # Fall back to the scope root so `cd apps/De` completes even
                # when the session cwd is already inside an app.
                alt = os.path.realpath(os.path.join(
                    root, os.path.expanduser(dir_part))) if dir_part else root
                if os.path.isdir(alt):
                    search_dir = alt
            if os.path.isdir(search_dir):
                for entry in sorted(os.listdir(search_dir)):
                    if not entry.lower().startswith(base.lower()):
                        continue
                    full = os.path.join(search_dir, entry)
                    suffix = "/" if os.path.isdir(full) else ""
                    matches.append((f"{dir_part}/{entry}{suffix}" if dir_part
                                    else f"{entry}{suffix}"))
                matches = matches[:50]
        if not matches and first_word and token:
            kind = "command"
            seen = set()
            for p in os.environ.get("PATH", "").split(os.pathsep):
                try:
                    for entry in os.listdir(p):
                        if entry.startswith(token) and entry not in seen:
                            seen.add(entry)
                            matches.append(entry)
                except OSError:
                    continue
            matches = sorted(matches)[:50]
        history_matches = []
        if token:
            hist = load_history().get(f"{scope_id}|{shell}|{req.session_id}", [])
            history_matches = [h for h in reversed(hist)
                               if h.startswith(text.strip()) and h != text.strip()][:10]
        common = os.path.commonprefix(matches) if matches else token
        return {"ok": True, "kind": kind, "token": token,
                "replace_start": start, "replace_end": cursor,
                "matches": matches, "common_prefix": common,
                "history_matches": history_matches,
                "cwd": rel_of(cwd)}

    # -- per-scope packages (plan item 4) ------------------------------------
    @app.post("/api/twelfth/ide/pip/install")
    def pip_install(request: Request, req: PipReq):
        if (r := gate(request)) is not None:
            return r
        try:
            root, scope_id = scope_root(req.scope)
        except ValueError as e:
            return _err(400, str(e))

        def work(append, job):
            py = ensure_venv(scope_id, append)
            argv = [py, "-m", "pip", "install", "--disable-pip-version-check",
                    "--no-input", "--prefer-binary", "--progress-bar", "off",
                    "--timeout", "30", "--retries", "3"]
            if req.packages:
                kept = [p for p in req.packages
                        if requirement_applies_here(p)]
                dropped = [p for p in req.packages if p not in kept]
                if dropped:
                    append(f"Skipping Windows-only package(s) on "
                           f"{sys.platform}: " + ", ".join(dropped)
                           + " (no Linux distribution).\n")
                if not kept:
                    append("Nothing to install for this platform.\n")
                    return 0
                argv += kept
            else:
                req_file = inside(root, req.requirements or "requirements.txt")
                if not os.path.isfile(req_file):
                    append(f"No requirements file at {req_file} and no packages given.\n")
                    return 1
                install_file, skipped = filter_requirements_file(req_file)
                if skipped:
                    append(f"Skipping Windows-only requirement(s) on "
                           f"{sys.platform}: " + ", ".join(skipped)
                           + " (requirements.txt unchanged).\n")
                argv += ["-r", install_file]
            append("$ " + " ".join(argv) + "\n")
            # Live output + deadline enforced even while pip is silent;
            # an interrupted attempt resumes once automatically (installed
            # packages stay, wheels are cached) — no manual re-run.
            for attempt in (1, 2):
                job["attempts"] = attempt
                code, timed_out = _run_streaming(
                    argv, root, child_env(scope_id=scope_id), append, job,
                    job["timeout"])
                if code == 0:
                    if attempt == 2:
                        append("\n[pip install resumed automatically "
                               "and completed]\n")
                    return 0
                interrupted = _is_interrupted(code, timed_out)
                if interrupted and attempt == 1 \
                        and job["status"] != "cancelled":
                    job["resumed"] = True
                    append(_resume_note(_interrupted_reason(
                        code, timed_out, job["timeout"])))
                    continue
                if timed_out:
                    append(f"\n[timed out after {job['timeout']}s"
                           " on the resumed attempt]\n")
                    return -2
                return code
            return 1

        job = start_job("pip-install", scope_id, root, fn=work,
                        command="pip install", timeout=req.effective_timeout or INSTALL_TIMEOUT)
        return {"ok": True, "job": job_view(job)}

    @app.post("/api/twelfth/ide/pip/reset")
    def pip_reset(request: Request, req: PipReq):
        if (r := gate(request)) is not None:
            return r
        try:
            _, scope_id = scope_root(req.scope)
        except ValueError as e:
            return _err(400, str(e))
        venv = venv_dir(scope_id)
        if os.path.isdir(venv):
            shutil.rmtree(venv)
        log_console("IDE", f"Reset Python environment for {scope_id}")
        return {"ok": True, "scope": scope_id, "reset": True}

    @app.post("/api/twelfth/ide/clear-python-cache")
    def clear_python_cache(request: Request, req: PipReq):
        if (r := gate(request)) is not None:
            return r
        try:
            root, scope_id = scope_root(req.scope)
        except ValueError as e:
            return _err(400, str(e))
        removed = 0
        for dirpath, dirnames, _files in os.walk(root):
            if "__pycache__" in dirnames:
                shutil.rmtree(os.path.join(dirpath, "__pycache__"),
                              ignore_errors=True)
                dirnames.remove("__pycache__")
                removed += 1
            dirnames[:] = [d for d in dirnames if d not in (".git", "node_modules")]
        log_console("IDE", f"Cleared Python cache for {scope_id}: {removed} __pycache__")
        return {"ok": True, "scope": scope_id, "removed": removed}

    @app.get("/api/twelfth/ide/pip/status")
    def pip_status(request: Request, scope: str = "workspace"):
        if (r := gate(request)) is not None:
            return r
        try:
            _, scope_id = scope_root(scope)
        except ValueError as e:
            return _err(400, str(e))
        py = os.path.join(venv_dir(scope_id), "bin", "python")
        return {"ok": True, "scope": scope_id, "venv": os.path.isfile(py),
                "python": py if os.path.isfile(py) else sys.executable}

    # ======================================================================
    # Apps Import (plan item 2) + folder auto-register/dedupe (items 8, 28)
    # ======================================================================
    def derive_app_name(raw, fallback="imported-app"):
        name = re.sub(r"[^A-Za-z0-9._-]+", "-", (raw or "").strip()).strip("-.")
        name = re.sub(r"\.git$", "", name)
        return name[:80] if APP_NAME_RE.match(name or "") else fallback

    def prune_import_tree(root):
        """Remove binary/oversized files; return (kept, skipped list)."""
        kept, skipped = 0, []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__",
                                                            "node_modules", ".venv")]
            for fn in filenames:
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                try:
                    size = os.path.getsize(full)
                except OSError:
                    continue
                ext = os.path.splitext(fn)[1].lower()
                if size > MAX_IMPORT_FILE_BYTES:
                    skipped.append({"path": rel, "reason": f"oversized ({size} bytes)"})
                    os.remove(full)
                elif ext in BINARY_EXTS:
                    skipped.append({"path": rel, "reason": "binary"})
                    os.remove(full)
                else:
                    kept += 1
        return kept, skipped

    def finish_import(tmp_root, name, replace):
        dest, existing = app_folder(name)
        if os.path.isdir(dest) and os.listdir(dest) and not replace:
            shutil.rmtree(tmp_root, ignore_errors=True)
            return _err(409, f"App '{existing}' already exists; "
                             "send replace=true to overwrite it.")
        kept, skipped = prune_import_tree(tmp_root)
        if os.path.isdir(dest):
            shutil.rmtree(dest)
        os.makedirs(apps_dir, exist_ok=True)
        shutil.move(tmp_root, dest)
        clear_tombstone(existing)
        # Fresh clone (e.g. Mark-LVIII) gets its Gemini key from .env
        # immediately, so first Run needs no initialize-key typing.
        setup = initialize_gemini_from_env(dest, existing)
        kind = "server" if os.path.isfile(os.path.join(dest, "main.py")) else (
            "static" if os.path.isfile(os.path.join(dest, "index.html")) else "folder")
        log_console("APPS", f"Imported {existing} ({kind}, {kept} files, "
                            f"{len(skipped)} skipped)")
        return {"ok": True, "name": existing, "type": kind, "files": kept,
                "skipped": skipped, "path": rel_of(dest),
                "setup_configured": setup["setup_configured"],
                "setup_source": setup["setup_source"],
                "script_delivery": script_delivery(existing)}

    @app.post("/api/twelfth/apps/import/git")
    def import_git(request: Request, req: ImportGit):
        if (r := gate(request)) is not None:
            return r
        url = (req.url or "").strip()
        if not re.match(r"^(https?://|git://|ssh://|git@[\w.-]+:)", url):
            return _err(400, "Git URL must start with https://, git://, ssh:// or git@host:.")
        if not shutil.which("git"):
            return _err(503, "git is not installed on this server.")
        name = derive_app_name(req.name or url.rstrip("/").rsplit("/", 1)[-1]
                               .rsplit(":", 1)[-1])
        tmp = os.path.join(state_dir, f"import-{uuid.uuid4().hex[:12]}")

        def work(append, job):
            argv = ["git", "clone", "--depth", "1"]
            if req.branch:
                argv += ["--branch", req.branch]
            argv += [url, tmp]
            append("$ git clone " + ("--branch " + req.branch + " " if req.branch else "")
                   + url + "\n")
            proc = subprocess.Popen(argv, env=child_env(), stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True,
                                    errors="replace", start_new_session=True)
            job["proc"] = proc
            assert proc.stdout is not None
            for line in proc.stdout:
                append(line)
            code = proc.wait()
            if code != 0:
                shutil.rmtree(tmp, ignore_errors=True)
                return code
            result = finish_import(tmp, name, req.replace)
            job["result"] = result if isinstance(result, dict) else {
                "ok": False, "error": "import conflict"}
            append(json.dumps(job["result"]) + "\n")
            return 0 if job["result"].get("ok") else 1

        job = start_job("import-git", "workspace", workspace, fn=work,
                        command=f"git clone {url}", timeout=INSTALL_TIMEOUT)
        return {"ok": True, "name": name, "job": job_view(job)}

    def extract_zip(data, name, replace):
        if len(data) > MAX_ZIP_BYTES:
            return _err(413, f"ZIP is larger than {MAX_ZIP_BYTES // (1024 * 1024)} MB.")
        tmp = os.path.join(state_dir, f"import-{uuid.uuid4().hex[:12]}")
        os.makedirs(tmp)
        skipped = []
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                infos = [i for i in zf.infolist() if not i.is_dir()]
                # Strip a single shared top folder (GitHub archives).
                tops = {i.filename.split("/")[0] for i in infos if "/" in i.filename}
                top = next(iter(tops)) if len(tops) == 1 else None
                strip = top + "/" if top and all(
                    i.filename.startswith(top + "/") for i in infos) else ""
                for info in infos:
                    rel = info.filename[len(strip):] if strip else info.filename
                    rel = rel.replace("\\", "/").lstrip("/")
                    if not rel or ".." in rel.split("/"):
                        skipped.append({"path": info.filename, "reason": "unsafe path"})
                        continue
                    if info.file_size > MAX_IMPORT_FILE_BYTES:
                        skipped.append({"path": rel, "reason": "oversized"})
                        continue
                    if os.path.splitext(rel)[1].lower() in BINARY_EXTS:
                        skipped.append({"path": rel, "reason": "binary"})
                        continue
                    dest = inside(tmp, rel)
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    with zf.open(info) as src, open(dest, "wb") as out:
                        shutil.copyfileobj(src, out)
        except zipfile.BadZipFile:
            shutil.rmtree(tmp, ignore_errors=True)
            return _err(400, "That file is not a readable ZIP archive.")
        result = finish_import(tmp, name, replace)
        if isinstance(result, dict):
            result["skipped"] = skipped + result.get("skipped", [])
        return result

    @app.post("/api/twelfth/apps/import/zip-url")
    def import_zip_url(request: Request, req: ImportZipUrl):
        if (r := gate(request)) is not None:
            return r
        url = (req.url or "").strip()
        if not url.lower().startswith(("https://", "http://")):
            return _err(400, "ZIP URL must start with https:// (GitHub archive URL).")
        name = derive_app_name(req.name or urllib.parse.urlparse(url).path
                               .rstrip("/").rsplit("/", 1)[-1].removesuffix(".zip"))
        try:
            with httpx.Client(follow_redirects=True, timeout=120) as client:
                resp = client.get(url, headers={"User-Agent": "AgentBench"})
                resp.raise_for_status()
                data = resp.content
        except Exception as e:
            return _err(502, f"Could not download ZIP: {e}")
        return extract_zip(data, name, req.replace)

    @app.post("/api/twelfth/apps/import/zip")
    async def import_zip_upload(request: Request, file: UploadFile = File(...),
                                name: str = Form(""), replace: bool = Form(False)):
        if (r := gate(request)) is not None:
            return r
        data = await file.read()
        app_name = derive_app_name(name or os.path.splitext(file.filename or "")[0])
        return extract_zip(data, app_name, replace)

    # -- registry / tombstones ----------------------------------------------
    def registry_path():
        return os.path.join(state_dir, "apps_registry.json")

    def load_registry():
        try:
            with open(registry_path(), encoding="utf-8") as f:
                data = json.load(f)
            return {"apps": data.get("apps", {}),
                    "tombstones": data.get("tombstones", [])}
        except Exception:
            return {"apps": {}, "tombstones": []}

    def save_registry(reg):
        tmp = registry_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(reg, f, indent=2)
        os.replace(tmp, registry_path())

    def clear_tombstone(name):
        reg = load_registry()
        reg["tombstones"] = [t for t in reg["tombstones"]
                             if t.lower() != name.lower()]
        save_registry(reg)

    def script_delivery(name):
        mode = "inline" if name.lower() in INLINE_SCRIPT_APPS else "external"
        return {"mode": mode,
                "inline_apps": sorted(INLINE_SCRIPT_APPS),
                "note": ("Deliver shim + app scripts + inline handlers all "
                         "inline (no data: script files, no handler bootstrap)."
                         if mode == "inline" else
                         "Deliver as blob document with scripts as separate "
                         "external files; dead-frame banner if delivery blocks.")}

    def scan_apps():
        """Auto-register folder apps, dedupe case-insensitively (items 8, 28)."""
        reg = load_registry()
        tomb = {t.lower() for t in reg["tombstones"]}
        found = {}
        if os.path.isdir(apps_dir):
            for entry in sorted(os.listdir(apps_dir)):
                if entry.startswith("_"):
                    continue  # apps/_core project folder, not an app
                full = os.path.join(apps_dir, entry)
                if not os.path.isdir(full):
                    continue
                files = sum(len(fns) for _, _, fns in os.walk(full))
                if files == 0:
                    continue
                key = entry.lower()
                # One record per name: prefer the running one, then most files.
                prev = found.get(key)
                cand = {"name": entry, "path": full, "files": files}
                if prev is None or (entry in running_apps and prev["name"] not in running_apps) \
                        or files > prev["files"]:
                    found[key] = cand
        apps = []
        changed = False
        for key, cand in sorted(found.items()):
            if key in tomb:
                continue
            name = cand["name"]
            if name not in reg["apps"]:
                reg["apps"][name] = {"name": name, "auto_registered": True,
                                     "registered_at": _now()}
                changed = True
            kind = "server" if os.path.isfile(os.path.join(cand["path"], "main.py")) else (
                "static" if os.path.isfile(os.path.join(cand["path"], "index.html"))
                else "folder")
            status = backend_status(name)
            has_main = os.path.isfile(os.path.join(cand["path"], "main.py"))
            has_front = os.path.isfile(os.path.join(cand["path"], "index.html"))
            apps.append({
                "name": name, "type": kind, "kind": kind,
                "files": cand["files"],
                "path": rel_of(cand["path"]),
                "auto_registered": bool(reg["apps"][name].get("auto_registered")),
                "has_main_py": has_main,
                "has_frontend": has_front,
                # Hybrid: static index.html whose buttons call main.py.
                # Kind is re-derived from the folder on every scan, so
                # adding main.py upgrades static -> hybrid automatically.
                "hybrid": bool(has_main and has_front),
                "frontend_url": f"/apps/{name}/" if has_front else None,
                "viewer_url": (f"/api/apps/{name}/backend/proxy/"
                               if has_main else
                               f"/apps/{name}/" if has_front else None),
                "script_delivery": script_delivery(name),
                "backend": status,
                "backend_status": status.get("status"),
                "running": status.get("status") == "running",
                "port": status.get("port"),
            })
        if changed:
            save_registry(reg)
        return apps

    @app.get("/api/twelfth/apps")
    def twelfth_apps(request: Request):
        if (r := gate(request)) is not None:
            return r
        return {"ok": True, "apps": scan_apps()}

    @app.delete("/api/twelfth/apps/{name}/registration")
    def twelfth_app_unregister(request: Request, name: str,
                               delete_files: bool = False):
        if (r := gate(request)) is not None:
            return r
        folder, exact = app_folder(name)
        reg = load_registry()
        reg["apps"].pop(exact, None)
        if exact.lower() not in {t.lower() for t in reg["tombstones"]}:
            reg["tombstones"].append(exact)  # auto-register must not resurrect it
        save_registry(reg)
        if delete_files and os.path.isdir(folder):
            stop_backend(exact)
            shutil.rmtree(folder)
        return {"ok": True, "name": exact, "deleted_files": bool(delete_files)}

    # ======================================================================
    # Server-app backends (items 9, 10, 16, 17, 27, 28)
    # ======================================================================
    def port_accepts(port):
        # SO_REUSEADDR-aware probe: a TIME_WAIT socket must not read as a
        # live listener, and a genuinely live listener must (item 28).
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.settimeout(0.3)
            return s.connect_ex(("127.0.0.1", int(port))) == 0

    def port_bindable(port):
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", int(port)))
                return True
            except OSError:
                return False

    def backend_log_path(name):
        return os.path.join(state_dir, "logs", f"{name}.log")

    def tail(path, n=6000):
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - n))
                return f.read().decode("utf-8", errors="replace")
        except Exception:
            return ""

    def _redact_log_text(text):
        text = re.sub(r"AIza[0-9A-Za-z_\-]{10,}", "[redacted-key]", text or "")
        text = re.sub(r"(?i)(api[_-]?key|token|secret)(\s*[:=]\s*)\S+",
                      r"\1\2[redacted]", text)
        return text

    _GUI_READY_MARKERS = ("initialised", "initialized", "sys: awake",
                          "listening", "gemini live session",
                          "connected to gemini", "session connected",
                          "online.")

    def gui_log_ready(name):
        """True when THIS run's log shows the GUI app past INITIALISING.

        Mark-LVIII is a Qt window: it never listens on the assigned
        backend port, so port_accepts alone left it 'waiting /
        initializing' forever and the >60s stuck auto-restart fired
        on a healthy app. Ready is the app's own log state instead.
        The log is truncated per backend start, so markers are not
        stale from a previous run."""
        log = tail(backend_log_path(name), 12000).lower()
        return any(m in log for m in _GUI_READY_MARKERS)

    def is_gui_app(folder, exact):
        if exact.lower() == "mark-lviii":
            return True
        try:
            manifest = json.loads(Path(folder, "app.json").read_text())
            if isinstance(manifest, dict) and manifest.get("gui"):
                return True
        except Exception:
            pass
        try:
            req = Path(folder, "requirements.txt").read_text(
                errors="replace").lower()
        except Exception:
            req = ""
        return ("pyqt" in req or "pyside" in req) and os.path.isfile(
            os.path.join(folder, "config", "api_keys.json"))

    def diagnose_waiting(name, state):
        raw = _redact_log_text(tail(backend_log_path(name), 8000))
        log = raw.lower()
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        last = lines[-1][:240] if lines else ""
        last_lines = " | ".join(lines[-3:])[:600]
        if state.get("phase") == "installing":
            return ("Installing requirements — main.py/GUI has not started yet; "
                    "it starts after install finishes, then INITIALISING "
                    "runs until its ready marker.")
        for keys, msg in (
            (("api key not valid", "invalid api key", "api_key_invalid",
              "invalid_argument", "400 bad request"),
             "Gemini rejected the API key/config (check the Google GenAI "
             "key in Engine, then Restart)"),
            (("resource_exhausted", "quota", "429", "rate limit",
              "rate_limit"),
             "Gemini quota/rate limit hit — wait for reset or use another "
             "key in Engine"),
            (("model not found", "not found for api version", "404"),
             "Gemini model not found for this key/API version"),
            (("permission denied", "permission_denied", "403"),
             "Permission refused (key permission, file, or device)"),
            (("no audio", "portaudio", "sounddevice", "no default input",
              "no default output", "invalid sample rate",
              "error querying device"),
             "Audio device failed to open (Pulse/ALSA bridge) — see "
             "Audio diagnostics"),
            (("pulseaudio", "connection to pulseaudio failed"),
             "Backend is waiting on PulseAudio/audio"),
            (("xlib.xauth", "no xauthority", "could not connect to display",
              "cannot connect to x server", "qt.qpa"),
             "GUI display/Xauthority problem — the Qt window cannot open "
             "on the Xvfb display"),
            (("name or service not known", "temporary failure in name",
              "network is unreachable", "connection refused",
              "connection reset", "timed out", "timeout", "ssl",
              "certificate"),
             "Network connection to Gemini failed (DNS/egress/timeout)"),
            (("traceback",), "Backend log shows a traceback"),
            (("wait_for_api_key", "setup overlay", "first-run setup"),
             "Waiting on first-run setup (os_system + Gemini key in "
             "config/api_keys.json)"),
        ):
            if any(k in log for k in keys):
                return (f"{msg}. Last log lines: {last_lines}"
                        if last_lines else msg + ".")
        if any(k in log for k in ("initializing", "initialising", "starting jarvis",
                                  "connecting", "gemini live")):
            return ("App is initializing after setup (connecting to Gemini "
                    "Live/audio; no ready marker in its log yet). "
                    "Last log lines: " + last_lines) if last_lines else \
                   "App is initializing after setup (connecting to Gemini/audio)."
        if any(k in log for k in ("api key", "api_key", "wait_for_api_key", "setup")):
            return ("Process is alive but waiting on first-run setup "
                    "(API-key/config screen) — enter the key in the "
                    "GUI itself and click INITIALISE SYSTEMS there.")
        return ("Process is alive but not ready yet; it may still be "
                "starting, connecting to Gemini Live, opening audio, or "
                "waiting on a GUI/setup screen. "
                + (f"Last log lines: {last_lines}" if last_lines
                   else "See the backend log."))

    def backend_status(name):
        folder, exact = app_folder(name)
        with backends_lock:
            state = dict(backends.get(exact) or {})
        info = running_apps.get(exact) or {}
        proc = info.get("proc") or state.get("proc")
        alive = bool(proc and proc.poll() is None)
        assigned = info.get("port") or state.get("port")
        adopted = state.get("adopted_port")
        effective = adopted or assigned
        accepting = bool(alive and effective and port_accepts(effective))
        gui_app = is_gui_app(folder, exact)
        gui_ready = bool(alive and gui_app and gui_log_ready(exact))
        if accepting or gui_ready:
            status = "running"
        elif state.get("phase") == "stopping":
            status = "stopping"
        elif alive and state.get("phase") == "installing":
            status = "installing"
        elif alive:
            status = "waiting" if _now() - (state.get("started") or _now()) > 8 else "starting"
        elif state.get("phase") in ("installing", "starting", "stopping"):
            status = state["phase"]
        elif state.get("exit_code") is not None:
            status = "failed"
        else:
            status = "stopped"
        return {
            "name": exact, "status": status,
            "badge": ("green" if status == "running" else
                      "amber" if status in ("starting", "installing", "waiting") else
                      "red" if status == "failed" else "gray"),
            "alive": alive, "pid": proc.pid if alive else None,
            "gui_app": gui_app, "gui_ready": gui_ready,
            "assigned_port": assigned, "adopted_port": adopted,
            "port": effective if accepting else None,
            "port_accepts": accepting,
            "started": state.get("started") or info.get("started"),
            "elapsed_sec": (round(_now() - (state.get("started") or info.get("started")), 1)
                            if (state.get("started") or info.get("started")) else None),
            "phase": state.get("phase"),
            "installing": state.get("phase") == "installing",
            "gui_started": state.get("gui_started"),
            "exit_code": state.get("exit_code"),
            "diagnosis": diagnose_waiting(exact, state) if status == "waiting" else None,
            "bridge_at_start": state.get("bridge_at_start"),
            "needs_restart_for_bridge": needs_bridge_restart(state, alive),
            "pre_bridge": needs_bridge_restart(state, alive),
            "relay_base": f"/api/twelfth/apps/{exact}/relay/",
            "relay_ws": f"/api/twelfth/apps/{exact}/relay-ws/",
            "log_tail": _redact_log_text(tail(backend_log_path(exact), 6000)),
            "log": _redact_log_text(tail(backend_log_path(exact), 6000)),
            "install": {
                "phase": state.get("phase"),
                "started": state.get("install_started"),
                "elapsed": (round(_now() - state["install_started"], 1)
                            if state.get("install_started") else None),
                "message": state.get("install_message"),
                "skipped": bool(state.get("install_skipped")),
            },
        }

    def requirements_marker(scope_id, req_file):
        digest = hashlib.sha256(Path(req_file).read_bytes()).hexdigest()
        return os.path.join(venv_dir(scope_id), ".requirements.sha256"), digest

    def requirements_satisfied(py, req_file):
        """True when every requirement is already installed in the venv.

        Lets Run skip pip entirely even when the hash stamp is missing
        (packages preinstalled by an earlier clone/setup), instead of a
        full reinstall that only re-checks each package over the network.
        """
        script = (
            "import re,sys\n"
            "from importlib.metadata import version,PackageNotFoundError\n"
            "try:\n from packaging.requirements import Requirement\n"
            "except Exception:\n Requirement=None\n"
            # Windows-only dists (pywin32 in Mark-LVIII) and false
            # environment markers are not 'missing' on Linux: pip
            # cannot install them here, so counting them missing
            # re-ran a doomed install on every Run.
            f"WINONLY={sorted(WINDOWS_ONLY_DISTS)!r}\n"
            "missing=[]\n"
            "for raw in open(sys.argv[1]):\n"
            " line=raw.split('#',1)[0].strip()\n"
            " if not line or line.startswith('-'): continue\n"
            " name=re.sub(r'[-_.]+','-',re.split(r'[<>=!~\\[ ;]',line)[0]).lower()\n"
            " if sys.platform!='win32' and name in WINONLY: continue\n"
            " if name in ('core','gui'): continue\n"
            " if ';' in line:\n"
            "  marker=line.split(';',1)[1].strip()\n"
            "  try:\n"
            "   from packaging.markers import Marker\n"
            "   if not Marker(marker).evaluate(): continue\n"
            "  except Exception:\n"
            "   if sys.platform!='win32' and re.search(r\"(sys_platform|platform_system|os_name)\\s*==\\s*['\\\"](win32|Windows|nt)['\\\"]\",marker): continue\n"
            " line=line.split(';',1)[0].strip()\n"
            " try:\n"
            "  if Requirement:\n"
            "   r=Requirement(line); v=version(r.name)\n"
            "   if r.specifier and v not in r.specifier: missing.append(line)\n"
            "  else:\n"
            "   name=re.split(r'[<>=!~\\[ ]',line)[0]; version(name)\n"
            " except Exception:\n  missing.append(line)\n"
            "print('\\n'.join(missing))\n"
            "sys.exit(1 if missing else 0)\n")
        try:
            r = subprocess.run([py, "-c", script, req_file],
                               capture_output=True, text=True, timeout=60)
            return r.returncode == 0, (r.stdout or "").strip()
        except Exception:
            return False, ""

    def run_pip_install(py, req_file, folder, scope_id, append, logf, state, job, missing=None):
        """pip install with live output tee'd to job + backend log.

        Network stalls fail plainly (--timeout/--retries) instead of
        hanging forever; wheels come from the shared PIP_CACHE_DIR and
        binaries are preferred so nothing builds from source needlessly.
        An interrupted attempt (timeout / killed runner / signal) resumes
        once automatically: packages already installed stay installed,
        cached wheels are reused, and if everything is in fact satisfied
        the resumed attempt is skipped entirely.
        Returns exit code, or -2 on install timeout.
        """
        # Install only what is actually missing when we know it: a full
        # -r resolve re-checks/downloads metadata for every requirement
        # (37 for Mark) even when one package is absent. Fall back to
        # -r when the file uses pip options/includes we cannot split.
        specs = []
        if missing:
            try:
                raw_lines = Path(req_file).read_text(errors="replace").splitlines()
            except Exception:
                raw_lines = []
            if not any(l.strip().startswith("-") for l in raw_lines):
                specs = [l.strip() for l in missing.splitlines() if l.strip()]
        # Windows-only requirements (Mark-LVIII's pywin32) have no
        # Linux distribution: filter them out before pip sees them,
        # in both the missing-only specs and the full -r file.
        install_file, skipped = filter_requirements_file(req_file)
        if specs:
            kept = [s for s in specs if requirement_applies_here(s)]
            skipped = skipped or [s for s in specs if s not in kept]
            specs = kept
            if not specs:
                append("Only Windows-only requirements were missing ("
                       + ", ".join(skipped)
                       + f") — skipped on {sys.platform}, nothing to "
                         "install.\n")
                return 0
        if skipped:
            append(f"Skipping Windows-only requirement(s) on "
                   f"{sys.platform}: " + ", ".join(skipped)
                   + " (no Linux distribution; the app's "
                     "requirements.txt is unchanged).\n")
        argv = [py, "-m", "pip", "install", "--disable-pip-version-check",
                "--no-input", "--prefer-binary", "--progress-bar", "off",
                "--timeout", "30", "--retries", "3"] + (specs or ["-r", install_file])
        if specs:
            append(f"Installing only missing requirements ({len(specs)}): "
                   + ", ".join(specs) + "\n")
        append("$ python " + " ".join(argv[2:]) + "\n")

        output_tail = []

        def tee(text):
            append(text)
            logf.write(text.encode(errors="replace"))
            logf.flush()
            output_tail.append(text)
            del output_tail[:-200]

        def on_line(line):
            if line.strip():
                state["install_message"] = line.strip()[:200]

        for attempt in (1, 2):
            job["attempts"] = attempt
            code, timed_out = _run_streaming(
                argv, folder, child_env(scope_id=scope_id), tee, job,
                INSTALL_TIMEOUT, on_line=on_line)
            if code == 0:
                if attempt == 2:
                    tee("\n[pip install resumed automatically and completed]\n")
                return 0
            # Broken/foreign metadata pip cannot uninstall (google-genai,
            # cryptography): never fail or loop on it -- retry once with
            # --ignore-installed so the pinned version lands in the venv
            # without touching anything outside it.
            if (attempt == 1 and job["status"] != "cancelled"
                    and "--ignore-installed" not in argv
                    and "can't uninstall" in "".join(output_tail).lower()):
                argv = argv[:4] + ["--ignore-installed"] + argv[4:]
                job["resumed"] = True
                tee("\n[pip could not uninstall a broken/foreign package; "
                    "retrying with --ignore-installed]\n")
                state["install_message"] = (
                    "Broken package metadata — retrying install…")
                continue
            interrupted = _is_interrupted(code, timed_out)
            if interrupted and attempt == 1 and job["status"] != "cancelled":
                job["resumed"] = True
                note = _resume_note(_interrupted_reason(
                    code, timed_out, INSTALL_TIMEOUT))
                tee(note)
                state["install_message"] = (
                    "pip install interrupted — resuming automatically…")
                log_console("APPS", "Requirements install interrupted; "
                                    "resuming automatically once")
                satisfied, _missing = requirements_satisfied(py, req_file)
                if satisfied:
                    tee("All requirements already installed after the "
                        "interrupted attempt — skipping the resumed "
                        "pip install.\n")
                    return 0
                continue
            if timed_out:
                tee(f"\nRequirements install timed out after "
                    f"{INSTALL_TIMEOUT}s even after one automatic resume "
                    f"— check network/PyPI access. Packages already "
                    f"installed and downloaded wheels are kept.\n")
                return -2
            return code
        return 1

    def start_backend(name, install=True):
        with backends_lock:
            _lock = backend_start_locks.setdefault(name, threading.Lock())
        with _lock:
            return _start_backend_locked(name, install=install)

    def _start_backend_locked(name, install=True):
        folder, exact = app_folder(name)
        if not os.path.isdir(folder):
            return _err(404, f"apps/{exact}/ does not exist.")
        if not os.path.isfile(os.path.join(folder, "main.py")):
            return _err(400, f"'{exact}' has no root main.py, so it is not a "
                             "server app; static apps are served as pages.")
        setup = initialize_gemini_from_env(folder, exact)
        current = backend_status(exact)
        if current["alive"]:
            note = "Already running."
            if setup["setup_initialized_from_env"]:
                note = ("Already running; Gemini key initialized from .env "
                        "-- restart the app to pick it up.")
            return {"ok": True, "backend": current, "note": note,
                    "setup_configured": setup["setup_configured"],
                    "setup_source": setup["setup_source"],
                    "setup_initialized_from_env":
                        setup["setup_initialized_from_env"]}
        used = {i.get("port") for i in running_apps.values() if i.get("port")}
        # Declared port first (e.g. youtube_ai_console main.py defaults
        # PORT to 8000): honour it when free, else next free assigned.
        declared = None
        try:
            _main = Path(folder, "main.py").read_text(encoding="utf-8", errors="ignore")
            _m = re.search(r"""environ\.get\(\s*['"]PORT['"]\s*,\s*['"]?(\d{4,5})""", _main)
            if _m:
                declared = int(_m.group(1))
        except Exception:
            pass
        candidates = ([declared] if declared else []) + list(app_ports)
        port = next((p for p in candidates
                     if p not in used and not port_accepts(p) and port_bindable(p)), None)
        if port is None:
            return _err(409, f"No free port in {app_ports[0]}-{app_ports[-1]}; "
                             "stop another app first.")
        scope_id = f"app:{exact}"
        state = {"phase": "starting", "port": port, "adopted_port": None,
                 "started": _now(), "exit_code": None, "proc": None}
        with backends_lock:
            backends[exact] = state
        log_path = backend_log_path(exact)

        def work(append, job):
            # Fresh log per run: ready/diagnosis markers must belong to
            # this process, not a previous INITIALISING run.
            logf = open(log_path, "wb")
            try:
                req_file = os.path.join(folder, "requirements.txt")
                if install:
                    # Import audit + existing-workspace migration: an app
                    # importing e.g. plotly with no plotly in
                    # requirements.txt crashed on start (blank Streamlit
                    # page). Append the missing distributions so this
                    # Run installs them into the app scope.
                    try:
                        added = ensure_requirements_cover_imports(folder)
                    except Exception as e:
                        added = []
                        append(f"Import audit failed ({e}); continuing "
                               "with existing requirements.\n")
                    if added:
                        append("Import audit: app imports "
                               + ", ".join(added)
                               + " but requirements.txt did not list "
                               "them — added and installing now.\n")
                        log_console("APPS", f"{exact}: import audit added "
                                            + ", ".join(added)
                                            + " to requirements.txt")
                    _missing_local = missing_local_packages(folder)
                    if _missing_local:
                        append("⚠ This app imports its own package(s) "
                               + ", ".join(_missing_local)
                               + " but no such folder is in the app — "
                               "pip cannot install them. Add the "
                               "missing folder(s) to the app (e.g. "
                               "git add workspace/apps/" + exact + "/"
                               + _missing_local[0] + ") or the app "
                               "will fail to start.\n")
                if install and os.path.isfile(req_file):
                    marker, digest = requirements_marker(scope_id, req_file)
                    installed = ""
                    try:
                        installed = Path(marker).read_text().strip()
                    except Exception:
                        pass
                    # A matching hash stamp is not proof the packages are
                    # in the venv (venv pruned/recreated, stamp copied):
                    # verify before skipping, or Run starts an app that
                    # dies on ModuleNotFoundError.
                    py = ensure_venv(scope_id, append)
                    satisfied, _missing = requirements_satisfied(py, req_file)
                    if installed == digest and satisfied:
                        state["install_skipped"] = True
                        append("Requirements unchanged (hash stamp matches, "
                               "all installed) — skipping pip install.\n")
                    else:
                        if installed == digest and not satisfied:
                            append("Requirements hash matches but missing "
                                   "in the app environment: "
                                   + (_missing.replace("\n", ", ")
                                      or "unknown")
                                   + " — installing now.\n")
                        if satisfied:
                            state["install_skipped"] = True
                            Path(marker).write_text(digest)
                            append("All requirements already installed "
                                   "— skipping pip install.\n")
                        else:
                            state["phase"] = "installing"
                            state["install_started"] = _now()
                            state["install_skipped"] = False
                            append("Installing requirements into the app "
                                   f"environment at {venv_dir(scope_id)} "
                                   "(state volume, not the workspace; "
                                   "live pip output below; wheels cached "
                                   "for next Run)…\n")
                            logf.write(b"[agentbench] installing requirements... "
                                       b"(install-filter v3: core/gui + Windows-only "
                                       b"lines never reach pip)\n")
                            logf.flush()
                            code = run_pip_install(py, req_file, folder,
                                                   scope_id, append, logf,
                                                   state, job, missing=_missing)
                            state["install_message"] = None
                            if job["status"] == "cancelled":
                                state["phase"] = "stopped"
                                return 1
                            if code != 0:
                                state.update(phase="failed", exit_code=code)
                                append("Requirements install "
                                       + ("timed out" if code == -2 else
                                          _interrupted_reason(code, False,
                                                              INSTALL_TIMEOUT))
                                       + (" after one automatic resume"
                                          if job.get("resumed") else "")
                                       + "; see live pip output in the "
                                         "backend log above. Packages already "
                                         "installed and cached wheels are kept.\n")
                                return code if code > 0 else 1
                            Path(marker).write_text(digest)
                            append("Requirements installed; hash stamp saved "
                                   "so the next Run skips pip.\n")
                state["phase"] = "starting"
                # Re-pull Engine/.env keys after a long install: a key
                # applied while pip ran must be in config before
                # main.py reads it, else Mark opens in setup mode
                # despite Engine having the key.
                _setup_now = initialize_gemini_from_env(folder, exact)
                env = child_env({"PORT": port, "HOST": "127.0.0.1",
                                 "AGENTBENCH_APP": exact}, scope_id)
                state["gui_started"] = _now()
                append("Install finished/skipped — starting main.py now; "
                       "INITIALISING runs from here until the app's "
                       "ready marker.\n")
                logf.write(f"[agentbench] starting main.py on assigned port {port}\n".encode())
                _cfg_path = os.path.join(folder, "config", "api_keys.json")
                if os.path.isfile(_cfg_path):
                    logf.write(("[agentbench] GUI config path: " +
                                os.path.abspath(_cfg_path) +
                                " (host: workspace/apps/" + exact +
                                "/config/api_keys.json)\n").encode())
                    # Shape only, never a key value: still-INITIALISING
                    # pastes then name os/key/local/providers exactly.
                    logf.write(("[agentbench] GUI setup: configured=" +
                                str(bool(_setup_now.get("setup_configured"))) +
                                " reason=" + str(_setup_now.get("setup_reason")) +
                                " os_system=" + str(_setup_now.get("os_system")) +
                                " key_present=" +
                                str(bool(_setup_now.get("gemini_key_present"))) +
                                " local_only=" +
                                str(bool(_setup_now.get("local_only"))) +
                                " providers_mode=" +
                                str(_setup_now.get("providers_mode")) +
                                "\n").encode())
                    logf.flush()
                logf.flush()
                state["bridge_at_start"] = bridge_snapshot()
                proc = subprocess.Popen(
                    [venv_python(scope_id), "-u", "main.py"], cwd=folder, env=env,
                    stdout=logf, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, start_new_session=True)
                state["proc"] = proc
                job["proc"] = proc
                running_apps[exact] = {"proc": proc, "port": port,
                                       "started": state["started"]}
                try:
                    ensure_speaker_capture(exact)
                except Exception:
                    pass
                log_console("APPS", f"Started backend {exact} (assigned port {port})")
                # Watch: adopt a hardcoded port the app actually listens on
                # (e.g. a dashboard on 8000 ignoring $PORT), item 27.
                # GUI apps (Mark-LVIII Qt window) never listen on a port:
                # ready is their own log marker, monitored for the whole
                # process life so phase leaves waiting/initializing when
                # Gemini Live connects, however long that takes. No
                # timeout kills or restarts a live GUI backend.
                gui_app = is_gui_app(folder, exact)
                announced_waiting = False
                while proc.poll() is None:
                    if port_accepts(port):
                        if state["phase"] != "running":
                            append(f"Backend accepting on assigned port {port}.\n")
                        state["phase"] = "running"
                    elif gui_app and gui_log_ready(exact):
                        if state["phase"] != "running":
                            append("GUI app ready (past INITIALISING; "
                                   "log marker seen).\n")
                        state["phase"] = "running"
                    else:
                        log_text = tail(log_path, 8000)
                        for m in re.finditer(r"(?:port|listening|dashboard)[^\d]{0,30}(\d{4,5})",
                                             log_text, re.I):
                            cand = int(m.group(1))
                            if cand != port and 1024 <= cand <= 65535 and port_accepts(cand):
                                state["adopted_port"] = cand
                                state["phase"] = "running"
                                append(f"App ignored $PORT; adopted its listening "
                                       f"port {cand} for the relay.\n")
                                break
                        if state["phase"] != "running" and \
                                _now() - (state.get("gui_started") or state["started"]) > 120 and \
                                not announced_waiting:
                            announced_waiting = True
                            state["phase"] = "waiting"
                            append(diagnose_waiting(exact, state) + "\n")
                    time.sleep(1)
                code = proc.wait()
                state.update(phase="failed" if code else "stopped", exit_code=code)
                if running_apps.get(exact, {}).get("proc") is proc:
                    running_apps.pop(exact, None)
                append(f"Backend exited with code {code}.\n")
                return code
            except Exception as _we:
                # Never leave phase installing/starting forever.
                state.update(phase="failed", exit_code=1)
                append(f"Backend start failed plainly: {_we}\n")
                return 1
            finally:
                logf.close()

        job = start_job("backend", scope_id, folder, fn=work,
                        command=f"run backend {exact}", timeout=MAX_TIMEOUT)
        state["job_id"] = job["id"]
        # Prompt return as "starting backend…" (item 16); poll status.
        return {"ok": True, "backend": backend_status(exact), "job_id": job["id"],
                "setup_configured": setup["setup_configured"],
                "setup_source": setup["setup_source"],
                "setup_initialized_from_env":
                    setup["setup_initialized_from_env"]}

    def stop_backend(name):
        folder, exact = app_folder(name)
        info = running_apps.pop(exact, None)
        with backends_lock:
            state = backends.get(exact) or {}
            proc = (info or {}).get("proc") or state.get("proc")
            if state:
                state.update(phase="stopping", adopted_port=None, exit_code=None)
        job = jobs.get(state.get("job_id") or "")
        if job and job["status"] == "running":
            job["status"] = "cancelled"
        if proc and proc.poll() is None:
            _kill_tree(proc)
            log_console("APPS", f"Stopped backend {exact}")
            stopped = True
        else:
            stopped = False
        with backends_lock:
            state = backends.get(exact) or {}
            state.update(phase="stopped", adopted_port=None, exit_code=None)
            backends[exact] = state
        return stopped

    @app.post("/api/twelfth/apps/{name}/backend/start")
    def backend_start(request: Request, name: str, install: bool = True):
        if (r := gate(request)) is not None:
            return r
        return with_owner_cookie(start_backend(name, install=install))

    @app.post("/api/twelfth/apps/{name}/backend/stop")
    def backend_stop(request: Request, name: str):
        if (r := gate(request)) is not None:
            return r
        stopped = stop_backend(name)
        return with_owner_cookie(
            {"ok": True, "stopped": stopped, "backend": backend_status(name)})

    @app.post("/api/twelfth/apps/{name}/backend/restart")
    def backend_restart(request: Request, name: str):
        if (r := gate(request)) is not None:
            return r
        stop_backend(name)
        result = start_backend(name)
        # A dying GUI process can still read alive for a moment; retry
        # instead of returning "Already running" for the old process
        # (which never picks up the just-saved API key).
        for _ in range(20):
            if not (isinstance(result, dict) and
                    str(result.get("note") or "").startswith("Already running")):
                break
            time.sleep(0.5)
            result = start_backend(name)
        return with_owner_cookie(result)

    @app.get("/api/twelfth/apps/{name}/backend/status")
    def backend_status_ep(request: Request, name: str):
        if (r := gate(request)) is not None:
            return r
        return with_owner_cookie({"ok": True, "backend": backend_status(name)})

    @app.get("/api/twelfth/apps/{name}/backend/logs")
    def backend_logs(request: Request, name: str, chars: int = 6000):
        if (r := gate(request)) is not None:
            return r
        _, exact = app_folder(name)
        return {"ok": True, "name": exact,
                "log": tail(backend_log_path(exact), max(0, min(chars, 100000)))}

    # ======================================================================
    # Relay to the running backend: HTTP + WebSocket (items 9, 27)
    # ======================================================================
    def relay_target(name):
        status = backend_status(name)
        port = status["adopted_port"] or status["assigned_port"]
        if not status["alive"] or not port:
            return None, _err(503, f"Backend for '{status['name']}' is not running "
                                   f"(status: {status['status']}). "
                                   + (status["diagnosis"] or "Start it first."),
                              backend=status)
        return port, None

    # Hybrid apps (static index.html + main.py just added): the page must
    # be served same-origin THROUGH this relay, not as a standalone
    # static file, or its buttons' fetch('/api/...') hits Agent Bench's
    # own API (404/422) and fetch('api/...') hits the static folder.
    # The shim below rewrites absolute-path fetch/XHR/WebSocket/form
    # targets to the proxy base; relative URLs already resolve under it.
    _SECRET_FILES = {"api_keys.json", "engine_config.json",
                     "token.json", "client_secrets.json"}

    def _is_secret_rel(rel):
        base = os.path.basename(rel or "").lower()
        return base in _SECRET_FILES or base.startswith(".env")

    def _proxy_base(name):
        return f"/api/apps/{urllib.parse.quote(name)}/backend/proxy"

    def _normalize_relay_path(name, path):
        """Strip a duplicated relay prefix from a relayed path.

        Framework frontends (Streamlit) build their socket URL from the
        page URL, which already ends in .../backend/proxy/, so the shim
        used to prepend proxy-ws to the whole pathname and the backend
        received /api/apps/<name>/backend/proxy/_stcore/stream — not a
        route it serves, so it refused the upgrade and uvicorn logged
        a bare 403. Normalise here too so a cached page/shim cannot
        re-create the nested path."""
        p = (path or "").lstrip("/")
        prefixes = []
        for n in {name, urllib.parse.quote(name)}:
            prefixes += [f"api/apps/{n}/backend/proxy-ws/",
                         f"api/apps/{n}/backend/proxy/",
                         f"api/twelfth/apps/{n}/relay-ws/",
                         f"api/twelfth/apps/{n}/relay/"]
        changed = True
        while changed:
            changed = False
            for pre in prefixes:
                if p.startswith(pre):
                    p = p[len(pre):]
                    changed = True
        return p

    def _forward_cookie(raw):
        """Cookies for the backend, minus our owner relay cookie.

        Streamlit's XSRF cookie must round-trip or its stream socket
        is refused; the owner token cookie must never reach app code."""
        parts = []
        for chunk in (raw or "").split(";"):
            chunk = chunk.strip()
            if chunk and not chunk.lower().startswith("agentbench_owner="):
                parts.append(chunk)
        return "; ".join(parts)

    def _hybrid_shim(name):
        base = _proxy_base(name)
        ws_base = f"/api/apps/{urllib.parse.quote(name)}/backend/proxy-ws"
        return ("<script>(function(){var B=" + json.dumps(base) +
                ",W=" + json.dumps(ws_base) + ";"
                "function rw(u){try{if(typeof u!=='string')return u;"
                "if(u.startsWith(B+'/')||u===B)return u;"
                "if(u.startsWith('/')&&!u.startsWith('//'))return B+u;"
                "var a=new URL(u,location.href);"
                "if(a.origin===location.origin&&!a.pathname.startsWith(B+'/'))"
                "return B+a.pathname+a.search+a.hash;return u;}"
                "catch(e){return u;}}"
                "var f=window.fetch;if(f)window.fetch=function(u,o){"
                "if(u&&typeof u==='object'&&u.url)u=new Request(rw(u.url),u);"
                "else u=rw(u);return f.call(this,u,o);};"
                "var xo=XMLHttpRequest.prototype.open;"
                "XMLHttpRequest.prototype.open=function(m,u){"
                "arguments[1]=rw(u);return xo.apply(this,arguments);};"
                "var WS=window.WebSocket;if(WS){var NW=function(u,p){"
                "try{var a=new URL(u,location.href);"
                "if(a.host===location.host&&a.pathname!==W&&"
                "!a.pathname.startsWith(W+'/')){var pn=a.pathname;"
                # Streamlit derives _stcore/stream from the page URL, so
                # pn already starts with B (…/backend/proxy/_stcore/…).
                # Strip it instead of nesting proxy-ws in front of it.
                "if(pn===B)pn='/';else if(pn.startsWith(B+'/'))"
                "pn=pn.slice(B.length);"
                "u=(location.protocol==='https:'?'wss://':'ws://')"
                "+location.host+W+pn+a.search;}}catch(e){}"
                "return p?new WS(u,p):new WS(u);};NW.prototype=WS.prototype;"
                "NW.CONNECTING=WS.CONNECTING;NW.OPEN=WS.OPEN;"
                "NW.CLOSING=WS.CLOSING;NW.CLOSED=WS.CLOSED;"
                "window.WebSocket=NW;}"
                "document.addEventListener('submit',function(e){"
                "var fm=e.target;if(fm&&fm.action)fm.action=rw(fm.action);"
                "},true);})();</script>")

    def _rewrite_html(html, name):
        base = _proxy_base(name)
        # Absolute asset/link/form paths in backend- or static-served
        # HTML would escape the proxy and 404 on Agent Bench itself.
        html = re.sub(r'((?:src|href|action)\s*=\s*["\'])/(?!/|api/apps/)',
                      r"\1" + base + "/", html, flags=re.I)
        shim = _hybrid_shim(name)
        if "</head>" in html.lower():
            i = html.lower().index("</head>")
            return html[:i] + shim + html[i:]
        return shim + html

    def _static_fallback(name, path):
        """Serve the app's own static file for a relay GET, or None.

        API-only main.py (no static mount) 404s on / and /app.js; the
        hybrid page/assets live in the app folder, so serve them here
        same-origin with the API shim injected into HTML."""
        folder, exact = app_folder(name)
        rel = urllib.parse.unquote(path or "").lstrip("/") or "index.html"
        if _is_secret_rel(rel):
            return None
        try:
            full = inside(folder, rel)
        except ValueError:
            return None
        if os.path.isdir(full):
            full = os.path.join(full, "index.html")
        if not os.path.isfile(full):
            return None
        import mimetypes
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/html"):
            with open(full, encoding="utf-8", errors="replace") as fh:
                return Response(_rewrite_html(fh.read(), exact),
                                media_type="text/html",
                                headers={"Cache-Control": "no-store"})
        with open(full, "rb") as fh:
            return Response(fh.read(), media_type=ctype,
                            headers={"Cache-Control": "no-store"})

    @app.api_route("/api/twelfth/apps/{name}/relay/{path:path}",
                   methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    @app.api_route("/api/twelfth/apps/{name}/relay",
                   methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    @app.api_route("/api/apps/{name}/backend/proxy/{path:path}",
                   methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    @app.api_route("/api/apps/{name}/backend/proxy",
                   methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    async def relay_http(request: Request, name: str, path: str = ""):
        path = _normalize_relay_path(name, path)
        if path.strip("/") == \
                ".well-known/appspecific/com.chrome.devtools.json":
            # Chrome DevTools workspace discovery, probed through the
            # relay against the app dashboard origin. Harmless: answer
            # 200 {} here instead of forwarding a dashboard 404.
            return JSONResponse({})
        if (r := gate(request)) is not None:
            return r
        folder, exact = app_folder(name)
        has_main = os.path.isfile(os.path.join(folder, "main.py"))
        port, err = relay_target(name)
        if err is not None:
            # Backend starting/stopped: still serve the hybrid page and
            # its assets so the viewer is not blank; API calls get the
            # plain 503 naming the backend state.
            if request.method in ("GET", "HEAD") and has_main:
                fb = _static_fallback(exact, path)
                if fb is not None:
                    return fb
            return err
        url = f"http://127.0.0.1:{port}/{path}"
        if request.url.query:
            url += "?" + request.url.query
        headers = {k: v for k, v in request.headers.items()
                   if k.lower() not in ("host", "content-length",
                                        "x-agentbench-owner-token", "authorization",
                                        "connection", "cookie", "origin",
                                        "referer")}
        # App cookies (e.g. Streamlit XSRF) round-trip; owner cookie
        # never reaches app code. Origin/Referer are rewritten to the
        # backend's own origin so its same-origin checks pass.
        fwd_cookie = _forward_cookie(request.headers.get("cookie"))
        if fwd_cookie:
            headers["cookie"] = fwd_cookie
        if request.headers.get("origin"):
            headers["origin"] = f"http://127.0.0.1:{port}"
        if request.headers.get("referer"):
            headers["referer"] = f"http://127.0.0.1:{port}/"
        body = await request.body()
        try:
            async with httpx.AsyncClient(timeout=60, trust_env=False) as client:  # localhost relay must never go via HTTP(S)_PROXY
                resp = await client.request(request.method, url, headers=headers,
                                            content=body)
        except Exception as e:
            if request.method in ("GET", "HEAD") and has_main:
                fb = _static_fallback(exact, path)
                if fb is not None:
                    return fb
            return _err(502, f"Relay to backend on port {port} failed: {e}",
                        backend=backend_status(exact))
        if resp.status_code == 404 and request.method in ("GET", "HEAD") and has_main:
            fb = _static_fallback(exact, path)
            if fb is not None:
                return fb
        out_headers = {k: v for k, v in resp.headers.items()
                       if k.lower() not in ("content-length", "transfer-encoding",
                                            "connection", "content-encoding")}
        loc = out_headers.get("location") or out_headers.get("Location")
        if loc and loc.startswith("/") and not loc.startswith("//"):
            out_headers["location"] = _proxy_base(exact) + loc
        ctype = (resp.headers.get("content-type") or "").lower()
        if has_main and "text/html" in ctype and resp.content:
            return Response(
                _rewrite_html(resp.content.decode("utf-8", "replace"), exact),
                status_code=resp.status_code, headers=out_headers,
                media_type="text/html")
        return Response(resp.content, status_code=resp.status_code,
                        headers=out_headers)

    async def _ws_read_frame(reader):
        head = await reader.readexactly(2)
        fin_op, b2 = head[0], head[1]
        opcode = fin_op & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack(">H", await reader.readexactly(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", await reader.readexactly(8))[0]
        mask = await reader.readexactly(4) if masked else b""
        payload = await reader.readexactly(length) if length else b""
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return opcode, payload

    def _ws_frame(opcode, payload, mask=False):
        head = bytes([0x80 | opcode])
        length = len(payload)
        mask_bit = 0x80 if mask else 0
        if length < 126:
            head += bytes([mask_bit | length])
        elif length < 65536:
            head += bytes([mask_bit | 126]) + struct.pack(">H", length)
        else:
            head += bytes([mask_bit | 127]) + struct.pack(">Q", length)
        if mask:
            key = secrets.token_bytes(4)
            payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
            return head + key + payload
        return head + payload

    @app.websocket("/api/twelfth/apps/{name}/relay-ws/{path:path}")
    @app.websocket("/api/apps/{name}/backend/proxy-ws/{path:path}")
    async def relay_ws(websocket: WebSocket, name: str, path: str):
        if not gate_ws(websocket):
            print(f"[relay-ws] {name}: owner gate rejected socket "
                  f"(no/invalid relay cookie)", flush=True)
            await websocket.close(code=4403)
            return
        path = _normalize_relay_path(name, path)
        port, err = relay_target(name)
        if err is not None:
            print(f"[relay-ws] {name}: backend not running for /{path}",
                  flush=True)
            await websocket.close(code=4503)
            return
        query = websocket.url.query
        # Strip our token from the forwarded query.
        params = [(k, v) for k, v in urllib.parse.parse_qsl(query) if k != "token"]
        target = "/" + path + (("?" + urllib.parse.urlencode(params)) if params else "")
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except Exception:
            await websocket.close(code=4502)
            return
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        # Forward what a framework socket checks: its own cookies
        # (Streamlit XSRF; never our owner cookie), an Origin matching
        # the backend host, and any requested subprotocols.
        extra = [f"Origin: http://127.0.0.1:{port}"]
        fwd_cookie = _forward_cookie(websocket.headers.get("cookie"))
        if fwd_cookie:
            extra.append(f"Cookie: {fwd_cookie}")
        subprotocols = websocket.headers.get("sec-websocket-protocol")
        if subprotocols:
            extra.append(f"Sec-WebSocket-Protocol: {subprotocols}")
        if websocket.headers.get("user-agent"):
            extra.append(f"User-Agent: {websocket.headers['user-agent']}")
        writer.write((
            f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
            + "\r\n".join(extra) + "\r\n\r\n"
        ).encode())
        await writer.drain()
        selected_protocol = None
        try:
            status_line = await asyncio.wait_for(reader.readline(), timeout=10)
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=10)
                if line in (b"\r\n", b"", b"\n"):
                    break
                if line.lower().startswith(b"sec-websocket-protocol:"):
                    selected_protocol = line.split(b":", 1)[1].strip().decode(
                        "latin-1") or None
        except Exception:
            writer.close()
            await websocket.close(code=4502)
            return
        if b"101" not in status_line:
            # Name the real upstream refusal instead of a bare 403.
            print(f"[relay-ws] {name}: backend refused upgrade for "
                  f"{target}: {status_line.decode('latin-1').strip()}",
                  flush=True)
            writer.close()
            await websocket.close(code=4502)
            return
        await websocket.accept(subprotocol=selected_protocol)

        async def client_to_backend():
            try:
                while True:
                    msg = await websocket.receive()
                    if msg["type"] == "websocket.disconnect":
                        break
                    if msg.get("bytes") is not None:
                        writer.write(_ws_frame(2, msg["bytes"], mask=True))
                    elif msg.get("text") is not None:
                        writer.write(_ws_frame(1, msg["text"].encode(), mask=True))
                    await writer.drain()
            except Exception:
                pass
            finally:
                try:
                    writer.write(_ws_frame(8, b"", mask=True))
                    writer.close()
                except Exception:
                    pass

        async def backend_to_client():
            try:
                while True:
                    opcode, payload = await _ws_read_frame(reader)
                    if opcode == 8:
                        break
                    if opcode == 9:  # ping -> pong
                        writer.write(_ws_frame(10, payload, mask=True))
                        await writer.drain()
                        continue
                    if opcode == 1:
                        await websocket.send_text(payload.decode("utf-8", "replace"))
                    elif opcode == 2:
                        await websocket.send_bytes(payload)
            except Exception:
                pass
            finally:
                try:
                    await websocket.close()
                except Exception:
                    pass

        await asyncio.gather(client_to_backend(), backend_to_client(),
                             return_exceptions=True)

    @app.get("/api/twelfth/apps/{name}/relay-info")
    def relay_info(request: Request, name: str):
        if (r := gate(request)) is not None:
            return r
        status = backend_status(name)
        return {"ok": True, "backend": status,
                "http_relay": status["relay_base"] + "<path>",
                "websocket_relay": status["relay_ws"] + "<path>",
                "auth": "Owner token header (or ?token= for WebSocket only)."}

    # ======================================================================
    # Headless GUI bridge (items 27-29): screenshot, input, audio PCM,
    # pairing + first-run setup. Plain errors when a tool is missing —
    # never a fake frame.
    # ======================================================================
    def gui_env():
        env = child_env()
        return env

    _setup_pending = {}

    def _setup_restart_pending(exact, setup, backend, gui_started,
                               installing, gui_ready=False):
        # A GUI still WAITING for setup re-reads its config file and
        # releases itself (Mark polls _check_config while not ready),
        # so restarting it would only re-enter INITIALISING. Restart
        # is only for a process already past setup whose live session
        # must pick up a changed key/os. Keep pending until a backend
        # started after the change time.
        if setup.get("gemini_config_changed") and gui_ready:
            _setup_pending[exact] = _now()
        since = _setup_pending.get(exact)
        if not since:
            return False
        started = gui_started or backend.get("started") or 0
        if started > since or not gui_ready:
            _setup_pending.pop(exact, None)
            return False
        return bool(backend.get("alive") and gui_started and not installing)

    def _pairing_state(exact):
        try:
            record = json.loads(Path(os.path.join(
                state_dir, f"pairing-{exact}.json")).read_text())
        except Exception:
            return {"supported": True, "minted": False, "paired": False,
                    "attempts": 0}
        return {"supported": True, "minted": True,
                "paired": bool(record.get("paired_at")),
                "attempts": record.get("attempts", 0)}

    @app.post("/api/twelfth/apps/{name}/gui/setup-fallback")
    def gui_setup_fallback(request: Request, name: str,
                           req: GuiSetupFallbackReq):
        """Fallback setup when the GUI itself does not release.

        GUI-first (Hoang): Mark's own INITIALISATION REQUIRED overlay
        is the normal manual entry, and config already set means it
        never asks. This endpoint is only the viewer's fallback panel,
        shown after setup has waited without releasing (overlay not
        visible/reachable in the streamed frame, or config set but
        the wait never cleared). It writes the same
        config/api_keys.json the GUI would (atomic, 0600, other
        fields preserved, os_system = host OS), so Mark's 1s config
        poll releases INITIALISING in the same process -- no restart.
        Owner-gated like every GUI-bridge route; the key is never
        echoed, logged or returned."""
        if (r := gate(request)) is not None:
            return r
        try:
            folder, exact = app_folder(name)
        except ValueError as exc:
            return _err(400, str(exc))
        if not os.path.isdir(folder):
            return _err(404, f"App folder not found: {exact}")
        key = (req.gemini_api_key or "").strip().strip('"').strip("'").strip()
        local = bool(req.local_only)
        if not local and _is_placeholder_key(key):
            return _err(400, "Enter a real Gemini API key, or choose "
                             "'No key — use a local model'.")
        with _setup_lock:
            config_path = os.path.join(folder, "config", "api_keys.json")
            _state, config = _config_file_state(config_path)
            if not isinstance(config, dict):
                config = {}
            _normalize_os_system(config)
            _normalize_config_shape(config)
            if local:
                config["local_only"] = True
                # Keep any existing real key; local_only wins in Mark.
            else:
                config["gemini_api_key"] = key
                config["local_only"] = False
                # Choosing a Gemini key here must actually release to
                # Gemini: an incomplete pipeline mode passes Mark's
                # setup check but has no engine to start.
                prov = config.get("providers")
                if isinstance(prov, dict) and \
                        str(prov.get("mode") or "").lower() == "pipeline":
                    pipe = prov.get("pipeline") if isinstance(
                        prov.get("pipeline"), dict) else {}
                    if not str(pipe.get("llm") or "").strip():
                        prov["mode"] = "gemini"
            try:
                _write_api_keys_config(folder, config)
            except OSError as exc:
                return _err(500, f"Unable to save config: {exc}")
            # Manual entry: clear our Engine/.env hash for the Gemini
            # field so a later Engine sync never overwrites it.
            try:
                record = _load_setup_source(exact)
                hashes = dict(record.get("field_hashes") or {})
                hashes.pop("gemini_api_key", None)
                _save_setup_source(exact, "manual", "", field_hashes=hashes)
            except OSError:
                pass
        setup = initialize_gemini_from_env(folder, exact)
        log_console("APPS", f"Fallback setup saved for {exact} "
                            f"({'local model' if local else 'Gemini key'}; "
                            "value not logged) -- GUI config poll "
                            "releases INITIALISING in-process")
        return {"ok": True, "name": exact,
                "setup_configured": bool(setup.get("setup_configured")),
                "setup_reason": setup.get("setup_reason"),
                "local_only": local,
                "gemini_key_present": bool(
                    setup.get("gemini_key_present")),
                "message": ("Config saved. Mark re-reads it within "
                            "~1s and leaves INITIALISING without a "
                            "restart; if it does not, use Restart app.")}

    @app.get("/api/twelfth/apps/{name}/gui/status")
    def gui_status(request: Request, name: str):
        if (r := gate(request)) is not None:
            return r
        folder, exact = app_folder(name)
        display = ensure_display()
        backend = backend_status(exact)
        setup = initialize_gemini_from_env(folder, exact)
        setup_configured = setup["setup_configured"]
        installing = bool(backend.get("installing")
                          or backend.get("phase") == "installing")
        # Install blocks GUI init by design: start_backend installs
        # requirements BEFORE Popen(main.py), so during a long install
        # (Mark 1481s) there is no GUI process to initialise yet.
        # Say that plainly instead of a silent/stale INITIALISING.
        gui_started = backend.get("gui_started")
        elapsed = (round(_now() - gui_started, 1) if gui_started
                   else backend.get("elapsed_sec") or 0)
        gui_ready = bool(backend.get("gui_ready") or
                         backend.get("port_accepts"))
        # setup_configured mirrors Mark's _check_config, but pipeline
        # mode alone / local_only+key pass that check with no engine
        # to start: INITIALISING with the fallback panel hidden
        # because waiting_for_setup was false. Those reasons wait too.
        waiting_for_setup = bool(
            backend.get("alive") and not installing and not gui_ready and
            (not setup_configured or setup.get("setup_reason") in
             ("pipeline_incomplete", "local_only_with_key")))
        # A Qt GUI app never accepts on the assigned port; initializing
        # ends at its log ready marker (or speaker audio flowing),
        # not at a port that will never open.
        audio_live = bool(audio_status(exact).get("speaker_bytes"))
        initializing = bool(setup_configured and not waiting_for_setup and
                            backend.get("alive") and
                            not installing and
                            not gui_ready and not audio_live)
        phase_plain = ("installing" if installing else
                       "waiting_for_setup" if waiting_for_setup else
                       "ready" if gui_ready or audio_live else
                       "initializing" if initializing else
                       backend.get("status") or "stopped")
        initializing_stuck = bool(initializing and elapsed > 60)
        stale_bridge = bool(backend.get("needs_restart_for_bridge"))
        return {"ok": True, "name": exact, "display": display,
                "waiting_for_setup": waiting_for_setup,
                "setup_waiting_elapsed_sec": elapsed if waiting_for_setup else None,
                "installing": installing,
                "install": backend.get("install") or {},
                "phase": phase_plain,
                "gui_started": gui_started,
                "gui_ready": gui_ready,
                "initializing": initializing,
                "initializing_elapsed_sec": elapsed if initializing else None,
                "initializing_stuck": initializing_stuck,
                # backend diagnosis is only filled for status "waiting";
                # an INITIALISING GUI in its first seconds (status
                # "starting") still deserves the log diagnosis.
                "initializing_diagnosis": (
                    (backend.get("diagnosis")
                     or diagnose_waiting(exact, backend))
                    if initializing else None),
                "needs_restart_for_bridge": stale_bridge,
                "pre_bridge": stale_bridge,
                "bridge_at_start": backend.get("bridge_at_start"),
                # Auto-restart ONLY for a stale pre-bridge backend.
                # INITIALISING stuck is surfaced with its diagnosis and
                # a manual Restart button, never auto-restarted: a
                # Gemini/audio failure would just loop INITIALISING,
                # and a healthy GUI app was being restarted at 60s
                # because it has no listening port.
                "auto_restart_recommended": bool(stale_bridge),
                "setup_config_repaired": setup.get("setup_config_repaired", False),
                "setup_config_error": setup.get("setup_config_error"),
                "config_file_state": setup.get("config_file_state"),
                "config_writable": setup.get("config_writable"),
                "config_dir_writable": setup.get("config_dir_writable"),
                "os_system": setup.get("os_system"),
                "setup_configured": setup_configured,
                "setup_reason": setup.get("setup_reason"),
                "gemini_key_present": setup.get("gemini_key_present"),
                "os_system_valid": setup.get("os_system_valid"),
                "local_only": setup.get("local_only"),
                "providers_mode": setup.get("providers_mode"),
                "config_mtime": setup.get("config_mtime"),
                "config_path": setup.get("config_path"),
                "config_host_path": setup.get("config_host_path"),
                "config_workspace_rel": setup.get("config_workspace_rel"),
                "config_exists": setup.get("config_exists"),
                "config_newer_than_gui": bool(
                    setup.get("config_mtime") and gui_started and
                    setup["config_mtime"] > gui_started),
                "setup_source": setup["setup_source"],
                "setup_initialized_from_env":
                    setup["setup_initialized_from_env"],
                "setup_initialized_from_engine":
                    setup.get("setup_initialized_from_engine", False),
                "setup_changed_fields": setup.get("setup_changed_fields", []),
                # Only a Gemini/os_system change in THIS poll, while
                # the old process is alive, needs one restart to pick
                # it up. Other provider-field re-syncs never restart.
                "setup_restart_needed": _setup_restart_pending(
                    exact, setup, backend, gui_started, installing,
                    gui_ready=bool(gui_ready or audio_live)),
                "gemini_key_from_env": setup["gemini_key_from_env"],
                "gemini_env_var": setup["gemini_env_var"],
                "gemini_key_from_engine":
                    setup.get("gemini_key_from_engine", False),
                "gemini_key_source": setup.get("gemini_key_source"),
                "engine_providers_configured":
                    setup.get("engine_providers_configured", []),
                "xauthority": bridge.get("xauthority"),
                "xauthority_ready": bool(bridge.get("xauthority") and
                    os.path.isfile(bridge["xauthority"]) and
                    os.path.getsize(bridge["xauthority"]) > 0 and
                    os.access(bridge["xauthority"], os.R_OK)),
                "xvfb": bool(shutil.which("Xvfb")),
                "display_error": bridge.get("display_error"),
                "frame_error": bridge.get("frame_error"),
                "frame_ready": bool(bridge.get("last_frame")),
                # Viewer pairing state (never the key/hash): the GUI
                # watchdog re-arms pairing when no frame has loaded,
                # so status must say whether a pairing record exists.
                "pairing": _pairing_state(exact),
                "xdotool": bool(shutil.which("xdotool")),
                "screenshot_tools": [t for t in ("ffmpeg", "scrot", "import", "xwd")
                                     if shutil.which(t)],
                "pulseaudio": ensure_pulse(),
                "backend": backend,
                "audio": audio_status(exact)}

    @app.get("/api/twelfth/apps/{name}/gui/screenshot")
    def gui_screenshot(request: Request, name: str):
        if (r := gate(request)) is not None:
            return r
        display = ensure_display()
        if not display:
            return _err(503, "No GUI frame: " +
                             (bridge.get("display_error") or
                              "no X display and Xvfb could not start, so "
                              "the window renders offscreen and cannot be "
                              "grabbed.") +
                             " Audio/backend may still be running. "
                             "Recreate the container "
                             "(docker compose up --build --force-recreate), "
                             "then Run the app again; tap ↻ GUI to retry.",
                        display=None,
                        display_error=bridge.get("display_error"),
                        backend=backend_status(name))
        env = gui_env()
        env["DISPLAY"] = display
        if bridge.get("xauthority"):
            env["XAUTHORITY"] = bridge["xauthority"]
        attempts = []
        if shutil.which("ffmpeg"):
            attempts.append(("ffmpeg x11grab",
                             ["ffmpeg", "-y", "-loglevel", "error",
                              "-f", "x11grab", "-draw_mouse", "1",
                              "-video_size", "1280x800", "-i", display,
                              "-frames:v", "1", "-f", "image2pipe",
                              "-vcodec", "png", "-"]))
        if shutil.which("scrot"):
            attempts.append(("scrot", ["scrot", "-o", "-"]))
        if shutil.which("import"):
            attempts.append(("ImageMagick import",
                             ["import", "-window", "root", "png:-"]))
        errors = []
        for label, argv in attempts:
            try:
                r = subprocess.run(argv, capture_output=True, timeout=8,
                                   env=env)
                if r.returncode == 0 and r.stdout[:8] == b"\x89PNG\r\n\x1a\n":
                    bridge["last_frame"] = r.stdout
                    bridge["last_frame_at"] = _now()
                    bridge["frame_error"] = None
                    return Response(r.stdout, media_type="image/png",
                                    headers={"Cache-Control": "no-store",
                                             "X-GUI-Display": display})
                tail = (r.stderr or b"").decode("utf-8", "replace") \
                    .strip()[-240:]
                errors.append(f"{label} exit {r.returncode}" +
                              (f": {tail}" if tail else " (no PNG output)"))
            except Exception as exc:
                errors.append(f"{label}: {exc}")
        if not attempts:
            errors.append("no screenshot tool installed "
                          "(ffmpeg/scrot/ImageMagick import)")
        bridge["frame_error"] = "; ".join(errors)
        # Transient grab failure: keep the last good frame on screen
        # (marked stale) instead of blanking the img with a 503.
        if bridge.get("last_frame") and \
                _now() - (bridge.get("last_frame_at") or 0) < 30:
            return Response(bridge["last_frame"], media_type="image/png",
                            headers={"Cache-Control": "no-store",
                                     "X-GUI-Display": display,
                                     "X-GUI-Frame-Stale": "1"})
        return _err(503, f"GUI frame grab failed on display {display}: " +
                         bridge["frame_error"] +
                         ". The app/audio may still be running — tap "
                         "↻ GUI to retry; if it persists, restart the "
                         "backend so it renders on this display.",
                    display=display, frame_error=bridge["frame_error"],
                    backend=backend_status(name))

    @app.post("/api/twelfth/apps/{name}/gui/input")
    def gui_input(request: Request, name: str, req: GuiInput):
        if (r := gate(request)) is not None:
            return r
        a = (req.action or req.type or "").lower()
        btn_map = {"left": 1, "middle": 2, "right": 3}
        button = btn_map.get(str(req.button).lower(), req.button)
        try:
            button = int(button or 1)
        except (TypeError, ValueError):
            button = 1
        xi = int(req.x) if req.x is not None else None
        yi = int(req.y) if req.y is not None else 0
        delta_y = req.deltaY if req.deltaY is not None else req.delta_y
        cmds = []
        if a in ("move", "hover", "drag") and xi is not None:
            # drag arrives as press -> drag moves -> release; a bare move
            # with the button held is exactly what xdotool needs.
            cmds = [["mousemove", str(xi), str(yi)]]
            if a == "drag" and req.x2 is not None:
                cmds = [["mousemove", str(xi), str(yi)],
                        ["mousedown", str(button)],
                        ["mousemove", str(int(req.x2)), str(int(req.y2 or 0))],
                        ["mouseup", str(button)]]
        elif a in ("click", "dblclick"):
            if xi is not None:
                cmds.append(["mousemove", str(xi), str(yi)])
            cmds.append(["click", "--repeat", "2" if a == "dblclick" else "1",
                         str(button)])
        elif a in ("press", "mousedown"):
            if xi is not None:
                cmds.append(["mousemove", str(xi), str(yi)])
            cmds.append(["mousedown", str(button)])
        elif a in ("release", "mouseup"):
            if xi is not None:
                cmds.append(["mousemove", str(xi), str(yi)])
            cmds.append(["mouseup", str(button)])
        elif a in ("wheel", "scroll"):
            if xi is not None:
                cmds.append(["mousemove", str(xi), str(yi)])
            if delta_y:
                btn = "5" if delta_y > 0 else "4"
                cmds.append(["click", "--repeat",
                             str(max(1, int(abs(delta_y) // 40) or 1)), btn])
            if req.delta_x:
                btn = "7" if req.delta_x > 0 else "6"
                cmds.append(["click", "--repeat",
                             str(max(1, int(abs(req.delta_x) // 40) or 1)), btn])
            if not cmds:
                cmds = [["mousemove", str(xi or 0), str(yi)]]
        elif a == "key" and req.key:
            key_map = {"Enter": "Return", "Escape": "Escape", " ": "space",
                       "Spacebar": "space", "ArrowUp": "Up", "ArrowDown": "Down",
                       "ArrowLeft": "Left", "ArrowRight": "Right",
                       "Backspace": "BackSpace", "Delete": "Delete",
                       "Tab": "Tab", "Home": "Home", "End": "End",
                       "PageUp": "Prior", "PageDown": "Next"}
            key = key_map.get(req.key, req.key)
            mods = [m for m, on in (("ctrl", req.ctrl), ("alt", req.alt),
                                    ("shift", req.shift)) if on]
            cmds = [["key", "--", "+".join(mods + [key])]]
        elif a in ("type", "text") and req.text is not None:
            cmds = [["type", "--delay", "5", "--", req.text]]
        elif a == "command" and req.text is not None:
            cmds = [["type", "--delay", "5", "--", req.text],
                    ["key", "--", "Return"]]
        else:
            return _err(400, f"Unknown or incomplete GUI action: {a!r}. "
                             "Use click/dblclick/press/release/move/hover/wheel/"
                             "drag/key/text/command with x/y, key, or text.")
        display = ensure_display()
        xdotool = shutil.which("xdotool")
        if not display or not xdotool:
            return _err(503, "Input injection needs an X display (Xvfb) and "
                             "xdotool; one of them is missing on this host.")
        env = gui_env()
        for cmd in cmds:
            r = subprocess.run([xdotool] + cmd, capture_output=True, text=True,
                               timeout=15, env=env)
            if r.returncode != 0:
                return _err(502, f"xdotool {' '.join(cmd[:1])} failed: "
                                 f"{(r.stderr or r.stdout).strip()[-300:]}")
        return {"ok": True, "action": a}

    # -- speaker capture / mic feed (GUI bridge audio) ---------------------
    # Speaker: parec records the Pulse null-sink monitor into the bucket;
    # viewer streams it. (Before: bucket only filled if the app itself
    # POSTed PCM — nothing captured the sink, so Hear was always silent.)
    # Mic: viewer sends raw s16le 16k PCM; pacat plays it into the mic
    # sink whose monitor is the app's virtual source. (Before: browser
    # sent WebM form-data played as raw PCM into the wrong device, so
    # the app heard garbage/silence and stayed in listening mode.)
    def audio_bucket(name):
        with audio_lock:
            return audio.setdefault(name, {
                "speaker": bytearray(), "speaker_seq": 0,
                "mic": bytearray(), "mic_seq": 0,
                "sample_rate": 24000, "mic_rate": 16000,
                "channels": 1, "format": "s16le",
                "capture_proc": None, "play_proc": None,
                "speaker_level": 0.0, "mic_level": 0.0,
                "last_speaker_at": 0, "last_mic_at": 0,
                "capture_error": None, "capture_stderr": "",
                "mic_error": None, "last_capture_try": 0,
                "last_capture_at": 0, "capture_restarts": 0,
                "mic_feed_buf": bytearray(), "mic_feed_written": 0,
                "mic_feed_dropped": 0, "mic_writer": None,
                "mic_rms": 0.0, "mic_spawn_lock": threading.Lock(),
                "mic_written_seen": 0, "mic_written_seen_at": 0,
                "mic_gated_bytes": 0, "mic_gated_chunks": 0,
                "mic_gated_at": 0})

    # Half-duplex echo gate: Hear plays Mark through the browser
    # speakers and Talk's mic picks that back up (browser AEC alone
    # did not stop it on Windows speakers), and the echo reaches the
    # server AFTER Mark's own speaking gate + ~335ms tail has opened
    # because Hear playback lags capture. So mic PCM is replaced with
    # silence while speaker audio is flowing and for this tail after
    # the last loud speaker chunk, then the mic reopens by itself.
    _ECHO_GATE_TAIL = 0.6

    def _echo_gate_active(b, now=None):
        now = _now() if now is None else now
        return bool(b.get("last_speaker_at")) and \
            now - b["last_speaker_at"] < _ECHO_GATE_TAIL

    def _pcm_rms(data):
        if len(data) < 2:
            return 0.0
        vals = [v for (v,) in struct.iter_unpack(
            "<h", data[:len(data) - len(data) % 2])]
        if not vals:
            return 0.0
        return round((sum(v * v for v in vals) / len(vals)) ** 0.5 / 32768, 4)

    def _pcm_level(data):
        if len(data) < 2:
            return 0.0
        peak = 0
        for (v,) in struct.iter_unpack("<h", data[:len(data) - len(data) % 2]):
            if abs(v) > peak:
                peak = abs(v)
        return round(peak / 32768, 3)

    def audio_status(name):
        b = audio_bucket(name)
        now = _now()
        speaking = now - b["last_speaker_at"] < 2 and b["speaker_level"] > 0.01
        mic_live = now - b["last_mic_at"] < 2 and b["mic_level"] > 0.01
        mic_gated = _echo_gate_active(b, now)
        if mic_gated:
            state, hint = "speaking", (
                "Mic gated while the app speaks (echo guard) so it "
                "cannot hear itself — speak after it finishes, or type "
                "in the GUI command field.")
        elif speaking:
            state, hint = "speaking", "App audio is flowing to Hear."
        elif mic_live:
            state, hint = "mic-live", "Your mic is reaching the app."
        elif not bridge["pulse"]:
            state, hint = "no-pulse", (
                "PulseAudio is not running in the container"
                + (f" ({bridge.get('pulse_error')})" if bridge.get("pulse_error") else "")
                + " — app audio cannot flow. Recreate the container; "
                  "see Console log.")
        else:
            state, hint = "listening", (
                "Listening — no mic input yet. Tap Talk and allow the "
                "microphone, or type in the GUI command field (typing "
                "bypasses listening). If it stays listening after Talk, check "
                "the mic level meter moves when you speak.")
        return {"sample_rate": b["sample_rate"], "mic_rate": b["mic_rate"],
                "channels": b["channels"], "format": b["format"],
                "speaker_bytes": len(b["speaker"]),
                "speaker_seq": b["speaker_seq"], "mic_bytes": len(b["mic"]),
                "mic_seq": b["mic_seq"], "pulseaudio": bridge["pulse"],
                "pulse_error": bridge.get("pulse_error"),
                "capture_running": bool(b.get("capture_proc")
                                        and b["capture_proc"].poll() is None),
                "capture_age_sec": (round(now - b["last_capture_at"], 1)
                                    if b.get("last_capture_at") else None),
                "capture_restarts": b.get("capture_restarts", 0),
                "capture_error": b.get("capture_error"),
                "mic_error": b.get("mic_error"),
                "mic_feed_running": bool(b.get("play_proc")
                                         and b["play_proc"].poll() is None),
                "mic_age_sec": (round(now - b["last_mic_at"], 1)
                                if b["last_mic_at"] else None),
                "mic_feed_written": b.get("mic_feed_written", 0),
                "mic_feed_dropped": b.get("mic_feed_dropped", 0),
                "mic_feed_buffered": len(b.get("mic_feed_buf") or b""),
                "speaker_level": b["speaker_level"],
                "mic_level": b["mic_level"],
                "mic_rms": b.get("mic_rms", 0.0),
                "mic_too_quiet": bool(
                    b["mic_level"] > 0.01 and b.get("mic_rms", 0) < 0.005
                    and now - b["last_mic_at"] < 2),
                "mic_gated": mic_gated,
                "mic_gated_bytes": b.get("mic_gated_bytes", 0),
                "mic_gated_chunks": b.get("mic_gated_chunks", 0),
                "mic_master": bridge.get("mic_master"),
                "state": state, "hint": hint}

    def _append_pcm(bucket, kind, data):
        if not data:
            return
        with audio_lock:
            bucket[kind] += data
            bucket[kind + "_seq"] += len(data)
            if len(bucket[kind]) > 4 * 1024 * 1024:
                del bucket[kind][:len(bucket[kind]) - 4 * 1024 * 1024]
            level = _pcm_level(data)
            if kind == "mic":
                bucket["mic_rms"] = _pcm_rms(data)
            if level > 0.01:
                bucket[kind + "_level"] = level
                bucket["last_" + kind + "_at"] = _now()
            elif _now() - bucket["last_" + kind + "_at"] > 2:
                bucket[kind + "_level"] = level

    def ensure_speaker_capture(name):
        """parec the speaker sink monitor into this app's bucket."""
        b = audio_bucket(name)
        proc = b.get("capture_proc")
        if proc is not None and proc.poll() is None:
            # Alive is not capturing: a parec bound to a suspended /
            # recreated monitor delivers no frames at all (not even
            # silence), so Hear streams keepalive silence while Mark
            # visibly speaks. The monitor normally yields continuous
            # silence frames; >6s with no chunk = stalled capture.
            # Kill and respawn instead of trusting poll().
            _age = _now() - b.get("last_capture_at", 0)
            if b.get("last_capture_at") and _age > 6:
                log_console(
                    "APPS",
                    f"Speaker capture stalled for {name} (parec alive, "
                    f"no frames for {_age:.0f}s); restarting capture.")
                try:
                    proc.kill()
                except Exception:
                    pass
                b["capture_proc"] = None
                b["capture_restarts"] = b.get("capture_restarts", 0) + 1
                b["last_capture_try"] = 0
                b["last_capture_at"] = 0
            else:
                return True
        if proc is not None and b.get("capture_stderr"):
            b["capture_error"] = ("speaker capture exited: "
                                  + b["capture_stderr"].strip()[-300:])
        # Backoff: status polls every 3s; a parec that dies instantly
        # must not respawn in a tight loop hiding its own error.
        if _now() - b.get("last_capture_try", 0) < 5:
            return False
        b["last_capture_try"] = _now()
        if not ensure_pulse():
            b["capture_error"] = bridge.get("pulse_error")
            return False
        parec = shutil.which("parec")
        if parec:
            argv = [parec, "--device=agentbench_null.monitor",
                    f"--rate={b['sample_rate']}", "--channels=1",
                    "--format=s16le", "--latency-msec=50"]
        elif shutil.which("ffmpeg"):
            argv = ["ffmpeg", "-nostdin", "-f", "pulse", "-i",
                    "agentbench_null.monitor", "-ac", "1",
                    "-ar", str(b["sample_rate"]), "-f", "s16le", "-"]
        else:
            b["capture_error"] = "parec/ffmpeg missing; cannot capture speaker"
            return False
        try:
            proc = subprocess.Popen(argv, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE,
                                    env=pulse_env(), start_new_session=True)
        except Exception as e:
            b["capture_error"] = f"speaker capture failed: {e}"
            return False
        b["capture_proc"] = proc
        b["capture_error"] = None
        b["last_capture_at"] = _now()  # grace for first frames
        bridge["capture_app"] = name

        def pump():
            try:
                while True:
                    chunk = proc.stdout.read(4096)
                    if not chunk:
                        break
                    b["last_capture_at"] = _now()
                    _append_pcm(b, "speaker", chunk)
            except Exception:
                pass
        def pump_err():
            try:
                for line in proc.stderr:
                    b["capture_stderr"] = (b.get("capture_stderr", "")
                                           + line.decode("utf-8", "replace"))[-1000:]
            except Exception:
                pass
            if proc.poll() not in (None, 0) and b.get("capture_stderr"):
                b["capture_error"] = ("speaker capture exited: "
                                      + b["capture_stderr"].strip()[-300:])
        threading.Thread(target=pump, daemon=True,
                         name=f"speaker-capture-{name}").start()
        threading.Thread(target=pump_err, daemon=True,
                         name=f"speaker-capture-err-{name}").start()
        log_console("APPS", f"Speaker capture started for {name} "
                            "(Pulse null-sink monitor -> Hear stream).")
        return True

    @app.post("/api/twelfth/apps/{name}/gui/audio/speaker")
    async def speaker_push(request: Request, name: str):
        """Bridge/app tees raw speaker PCM here; viewer polls it back."""
        if (r := gate(request)) is not None:
            return r
        _, exact = app_folder(name)
        data = await request.body()
        _append_pcm(audio_bucket(exact), "speaker", data)
        return {"ok": True, "audio": audio_status(exact)}

    @app.get("/api/twelfth/apps/{name}/gui/audio/speaker.pcm")
    def speaker_pull(request: Request, name: str, since: int = 0):
        if (r := gate(request)) is not None:
            return r
        _, exact = app_folder(name)
        ensure_speaker_capture(exact)
        b = audio_bucket(exact)
        with audio_lock:
            start = max(0, len(b["speaker"]) - (b["speaker_seq"] - since)) \
                if since else 0
            data = bytes(b["speaker"][start:])
            seq = b["speaker_seq"]
        return Response(data, media_type="application/octet-stream", headers={
            "X-Audio-Seq": str(seq), "X-Audio-Sample-Rate": str(b["sample_rate"]),
            "X-Sample-Rate": str(b["sample_rate"]),
            "X-Audio-Channels": str(b["channels"]), "X-Audio-Format": b["format"],
            "Cache-Control": "no-store"})

    @app.get("/api/twelfth/apps/{name}/gui/audio/stream")
    async def speaker_stream(request: Request, name: str, replay: int = 0):
        """Live speaker PCM stream for Hear (not a one-shot snapshot)."""
        if (r := gate(request)) is not None:
            return r
        _, exact = app_folder(name)
        ensure_speaker_capture(exact)
        b = audio_bucket(exact)

        async def gen():
            seq = b["speaker_seq"]
            # Replay is for a startup briefing missed before Hear
            # opened — never while Mark is speaking NOW, and never
            # raw buffered silence: parec fills the bucket with
            # continuous silence, so replaying 90s verbatim queued
            # live speech behind ~90s of scheduled silence in the
            # browser (GUI speaking, no sound). Cap the window, skip
            # it entirely while loud audio is flowing, and start at
            # the first loud sample in the window (0.25s pre-roll);
            # a window with no loud sample replays nothing.
            if replay and _now() - b.get("last_speaker_at", 0) > 2:
                back = min(int(replay), 20) * b["sample_rate"] * 2
                with audio_lock:
                    start = max(0, len(b["speaker"]) - back)
                    window = bytes(b["speaker"][start:])
                    base_seq = b["speaker_seq"] - len(b["speaker"]) + start
                loud_at = None
                for _i in range(0, len(window) - 1, 2):
                    _v = window[_i] | (window[_i + 1] << 8)
                    if _v >= 32768:
                        _v -= 65536
                    if abs(_v) > 328:  # ~0.01 peak, as _pcm_level
                        loud_at = _i
                        break
                if loud_at is not None:
                    preroll = b["sample_rate"] * 2 // 4
                    seq = base_seq + max(0, loud_at - preroll)
            idle = 0
            while True:
                if await request.is_disconnected():
                    break
                with audio_lock:
                    start = max(0, len(b["speaker"])
                                - (b["speaker_seq"] - seq))
                    data = bytes(b["speaker"][start:])
                    seq = b["speaker_seq"]
                if data:
                    idle = 0
                    yield data
                else:
                    idle += 1
                    if idle % 20 == 0:
                        yield b"\x00\x00" * 240  # keepalive silence
                    await asyncio.sleep(0.05)
        return StreamingResponse(gen(), media_type="application/octet-stream",
                                 headers={
            "X-Audio-Sample-Rate": str(b["sample_rate"]),
            "X-Sample-Rate": str(b["sample_rate"]),
            "X-Audio-Channels": "1", "X-Audio-Format": "s16le",
            "Cache-Control": "no-store"})

    @app.get("/api/twelfth/apps/{name}/gui/audio/status")
    def gui_audio_status(request: Request, name: str):
        if (r := gate(request)) is not None:
            return r
        _, exact = app_folder(name)
        ensure_pulse()
        ensure_speaker_capture(exact)
        return {"ok": True, "audio": audio_status(exact)}

    def audio_diagnostics(name):
        """Plain-language audio stack report for the GUI panel.

        Answers, in order: are the tools in the image, is the daemon
        up, do the bridge sink/source exist and are defaults, is ALSA
        routed to Pulse (plugin present), is capture running, and what
        exactly to fix. No key/secret values are included."""
        import glob as _glob
        failures, checks = [], []
        def check(label, ok, detail="", fix=""):
            checks.append({"label": label, "ok": bool(ok),
                           "detail": str(detail)[:500]})
            if not ok:
                failures.append(f"{label}: {detail}" + (f" Fix: {fix}" if fix else ""))
            return ok
        tools = {t: shutil.which(t) for t in
                 ("pulseaudio", "pactl", "parec", "pacat", "ffmpeg",
                  "aplay", "arecord", "Xvfb", "xdotool")}
        for t in ("pulseaudio", "pactl", "parec", "pacat"):
            check(f"tool {t}", tools[t], tools[t] or "not in image",
                  "rebuild: docker compose up --build --force-recreate")
        runtime = pulse_runtime_dir()
        check("runtime dir writable", os.access(runtime, os.W_OK),
              f"{runtime} uid={os.getuid()}",
              "recreate container; entrypoint chowns the runtime dir")
        home = os.environ.get("HOME") or os.path.expanduser("~")
        check("HOME writable", os.access(home, os.W_OK), home,
              "recreate container (HOME must be writable for Pulse)")
        pulse_ok = ensure_pulse()
        check("PulseAudio daemon", pulse_ok,
              bridge.get("pulse_error") or "pactl info ok",
              "see Console log; recreate after rebuild")
        info = sinks = sources = ""
        defaults = {}
        if pulse_ok:
            info = _pactl("info").stdout
            sinks = _pactl("list", "short", "sinks").stdout
            sources = _pactl("list", "short", "sources").stdout
            for line in info.splitlines():
                if "Default Sink" in line or "Default Source" in line:
                    k, _, v = line.partition(":")
                    defaults[k.strip()] = v.strip()
            check("speaker sink agentbench_null",
                  "agentbench_null" in {ln.split()[1] for ln in sinks.splitlines() if len(ln.split()) > 1}, sinks.strip()[-300:],
                  "module-null-sink failed to load; rebuild image")
            check("mic source agentbench_mic",
                  "agentbench_mic" in {ln.split()[1] for ln in sources.splitlines() if len(ln.split()) > 1}, sources.strip()[-300:],
                  "module-virtual-source failed; rebuild image")
            check("default sink is bridge",
                  defaults.get("Default Sink") == "agentbench_null",
                  defaults.get("Default Sink", "?"))
            check("default source is bridge mic",
                  defaults.get("Default Source") == "agentbench_mic",
                  defaults.get("Default Source", "?"))
            # Echo routing proof: the mic source must monitor the mic
            # sink, never the speaker sink (that feeds Mark's voice
            # straight back into his mic). ensure_pulse rebuilds a
            # wrong-master source; this names the live master.
            check("mic source monitors mic sink (not speaker)",
                  bridge.get("mic_master") in (None, "agentbench_mic_sink"),
                  f"agentbench_mic master={bridge.get('mic_master')} "
                  "(from device.master_device; Monitor of Sink is n/a "
                  "for a virtual source and must not trigger rebuild)",
                  "recreate after rebuild; ensure_pulse rebuilds a "
                  "speaker-monitored mic source")
        plugin = (_glob.glob("/usr/lib/*/alsa-lib/libasound_module_pcm_pulse.so")
                  + _glob.glob("/usr/lib/alsa-lib/libasound_module_pcm_pulse.so"))
        check("ALSA pulse plugin (sounddevice route)", plugin,
              plugin[0] if plugin else "libasound2-plugins missing",
              "rebuild image (Dockerfile now installs libasound2-plugins); "
              "without it Mark-LVIII has no audio device in Docker")
        # Content, not existence: an /etc/asound.conf from an older
        # image (or a stale state asoundrc) passed the old isfile
        # check while routing ALSA somewhere else. Rewrite the state
        # copy every diagnostics run and verify both files name the
        # explicit Pulse default + named bridge devices.
        try:
            asound = write_asoundrc()
        except Exception:
            asound = os.path.join(state_dir, "asoundrc")
        def _asound_ok(path):
            try:
                txt = Path(path).read_text()
            except Exception:
                return False
            return ("pcm.!default" in txt and "type pulse" in txt
                    and "agentbench_speaker" in txt
                    and "agentbench_mic" in txt)
        _etc_ok = _asound_ok("/etc/asound.conf")
        _state_ok = _asound_ok(asound)
        check("ALSA config explicit Pulse default + named bridge devices",
              _state_ok,
              f"state asoundrc {'ok' if _state_ok else 'WRONG'} ({asound}); "
              f"/etc/asound.conf {'ok' if _etc_ok else 'missing/old image'} "
              "(child ALSA_CONFIG_PATH uses the state copy, so an old "
              "/etc copy alone does not break Mark; rebuild to refresh it)",
              "recreate after rebuild; state asoundrc is rewritten on "
              "every app start and diagnostics run")
        b = audio_bucket(name)
        capture_ok = ensure_speaker_capture(name)
        check("speaker capture (parec monitor)", capture_ok,
              b.get("capture_error") or "running",
              "check Pulse sink above; capture restarts with backoff")
        # Talk half, named separately: Hear working proves none of it.
        st = audio_status(name)
        check("mic feed (pacat into agentbench_mic_sink)",
              st["mic_feed_running"] or not st["mic_bytes"],
              ("running" if st["mic_feed_running"] else
               (b.get("mic_error") or "not started — tap Talk and speak")),
              "tap Talk, allow the microphone, watch the Mic meter")
        check("mic audio received from browser",
              bool(st["mic_bytes"]),
              f"mic_bytes={st['mic_bytes']} mic_level={st['mic_level']} "
              f"age={st['mic_age_sec']}",
              "no bytes = browser mic/Talk button path; bytes but Mark "
              "silent = virtual source/default source above")
        check("echo gate (mic muted while app speaks)", True,
              f"gated now={st.get('mic_gated')} "
              f"blocked chunks={st.get('mic_gated_chunks', 0)} "
              f"bytes={st.get('mic_gated_bytes', 0)} "
              "(non-silent mic PCM replaced with silence during app "
              "speech + 600ms tail so Mark cannot hear himself)")
        check("speaker capture frames fresh (Hear source)",
              bool(st.get("capture_running"))
              and st.get("capture_age_sec") is not None
              and st["capture_age_sec"] < 6,
              f"capture_running={st.get('capture_running')} "
              f"last frame {st.get('capture_age_sec')}s ago "
              f"restarts={st.get('capture_restarts', 0)} "
              f"speaker_level={st.get('speaker_level')}",
              "stalled parec auto-restarts on status/stream; if this "
              "keeps failing, recreate and paste diagnostics")
        # End-to-end virtual-source proof (the layer Hear cannot
        # prove): tone into agentbench_mic_sink, capture it back from
        # agentbench_mic. Skipped while Talk is feeding real speech.
        if pulse_ok and shutil.which("pacat") and shutil.which("parec"):
            if st["mic_feed_running"] and st["mic_bytes"]:
                check("mic virtual source loopback", True,
                      f"Talk feed running, written={st.get('mic_feed_written')} "
                      f"dropped={st.get('mic_feed_dropped')}")
            else:
                loop_level, loop_detail = 0.0, ""
                cap = None
                try:
                    cap = subprocess.Popen(
                        ["parec", "--record", "--device=agentbench_mic",
                         "--rate=16000", "--channels=1",
                         "--format=s16le", "--latency-msec=50"],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        env=pulse_env())
                    time.sleep(0.3)
                    tone = b"".join(struct.pack(
                        "<h", int(12000 * math.sin(
                            2 * math.pi * 660 * i / 16000)))
                        for i in range(8000))
                    play = subprocess.Popen(
                        ["pacat", "--playback",
                         "--device=agentbench_mic_sink", "--rate=16000",
                         "--channels=1", "--format=s16le",
                         "--latency-msec=50"],
                        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE, env=pulse_env())
                    play.communicate(tone, timeout=5)
                    import select as _select
                    deadline = time.time() + 2.5
                    got = b""
                    while time.time() < deadline and len(got) < 32000:
                        ready, _, _ = _select.select(
                            [cap.stdout], [], [], 0.25)
                        if ready:
                            part = os.read(cap.stdout.fileno(), 8192)
                            if not part:
                                break
                            got += part
                            loop_level = max(loop_level, _pcm_level(got))
                            if loop_level > 0.05:
                                break
                    loop_detail = (f"captured {len(got)} bytes "
                                   f"level={loop_level}")
                except Exception as e:
                    loop_detail = f"loopback failed: {e}"
                finally:
                    if cap is not None:
                        try:
                            cap.terminate()
                            cap.wait(timeout=2)
                        except Exception:
                            try: cap.kill()
                            except Exception: pass
                check("mic virtual source loopback", loop_level > 0.05,
                      loop_detail,
                      "virtual source/monitor suspended or muted; "
                      "recreate, then tap Talk")
        # Persisted Mark gates from the bind-mounted config: shape
        # only, never key values. Bridge sessions ignore wake/PTT,
        # but diagnostics must name them instead of passing silently.
        try:
            _cfg_path = os.path.join(workspace, "apps", name,
                                     "config", "api_keys.json")
            _cfg = {}
            if os.path.isfile(_cfg_path):
                _cfg = json.loads(Path(_cfg_path).read_text(
                    encoding="utf-8-sig")) or {}
            _gates = []
            if _cfg.get("wake_word_enabled"):
                _gates.append("wake_word_enabled")
            if _cfg.get("push_to_talk_enabled"):
                _gates.append("push_to_talk_enabled")
            if str(_cfg.get("input_device") or "").strip():
                _gates.append("input_device=" +
                              str(_cfg.get("input_device")).strip()[:60])
            check("Mark mic gates (config)", True,
                  ("persisted " + ", ".join(_gates) +
                   " — wake/PTT ignored in bridge session; named "
                   "input falls back to bridge default if absent"
                   if _gates else "none set"))
        except Exception as e:
            check("Mark mic gates (config)", True,
                  f"config unreadable for gate check: {e}")
        if pulse_ok:
            try:
                _si = _pactl("list", "short", "sink-inputs").stdout
                _so = _pactl("list", "short", "source-outputs").stdout
                check("Pulse stream placement", True,
                      "sink-inputs: " + (_si.strip()[-300:] or "none") +
                      " | source-outputs: " + (_so.strip()[-300:] or "none"))
            except Exception:
                pass
        backend = backend_status(name)
        return {"ok": not failures, "app": name, "checks": checks,
                "failures": failures, "tools": tools,
                "runtime_dir": runtime, "home": home,
                "pulse_info": info[-1500:], "sinks": sinks,
                "sources": sources, "defaults": defaults,
                "alsa_plugin": plugin[0] if plugin else None,
                "backend_status": backend.get("status"),
                "audio": audio_status(name),
                "summary": ("Audio stack OK — if still silent, tap Hear "
                            "audio (autoplay), check Volume, then Test "
                            "sound; speaker meter should move."
                            if not failures else
                            "Audio stack has failures listed above — "
                            "rebuild/recreate, then re-run diagnostics.")}

    @app.get("/api/twelfth/apps/{name}/gui/audio/diagnostics")
    def gui_audio_diagnostics(request: Request, name: str):
        if (r := gate(request)) is not None:
            return r
        _, exact = app_folder(name)
        return {"ok": True, "diagnostics": audio_diagnostics(exact)}

    @app.post("/api/twelfth/apps/{name}/gui/audio/test-tone")
    def speaker_test_tone(request: Request, name: str):
        if (r := gate(request)) is not None:
            return r
        _, exact = app_folder(name)
        ensure_speaker_capture(exact)
        b = audio_bucket(exact)
        rate = b["sample_rate"]
        frames = b"".join(struct.pack(
            "<h", int(12000 * math.sin(2 * math.pi * 440 * i / rate)))
            for i in range(rate // 2))
        # Honest end-to-end proof: play into the Pulse speaker sink and
        # require parec capture to pick it back up. Direct-append is
        # only a labelled fallback when Pulse/pacat is unavailable --
        # before, direct-append masked a dead capture path.
        mode, detail = "direct-fallback", ""
        if ensure_pulse() and shutil.which("pacat"):
            before_seq, before_level = b["speaker_seq"], b["speaker_level"]
            try:
                proc = subprocess.Popen(
                    ["pacat", "--playback", "--device=agentbench_null",
                     f"--rate={rate}", "--channels=1", "--format=s16le"],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE, env=pulse_env())
                _, err = proc.communicate(frames, timeout=5)
                deadline = _now() + 2
                while _now() < deadline:
                    if (b["speaker_seq"] > before_seq
                            and b["speaker_level"] > 0.01):
                        mode = "pulse-capture"
                        break
                    time.sleep(0.1)
                if mode != "pulse-capture":
                    detail = ("tone played into Pulse sink but capture "
                              "did not pick it up"
                              + (f": {err.decode('utf-8','replace').strip()[-200:]}"
                                 if err else "")
                              + " — run Audio diagnostics")
                    _append_pcm(b, "speaker", frames)
            except Exception as e:
                detail = f"pacat test tone failed: {e}"
                _append_pcm(b, "speaker", frames)
        else:
            detail = (bridge.get("pulse_error")
                      or "pacat missing; tone sent direct to Hear only")
            _append_pcm(b, "speaker", frames)
        return {"ok": mode == "pulse-capture", "mode": mode,
                "detail": detail, "audio": audio_status(exact)}

    @app.post("/api/twelfth/apps/{name}/gui/audio/mic")
    async def mic_push(request: Request, name: str):
        """Viewer Talk: raw s16le PCM (16k mono) in; played into the
        mic sink so the app's virtual source hears the user."""
        if (r := gate(request)) is not None:
            return r
        _, exact = app_folder(name)
        ctype = (request.headers.get("content-type") or "").lower()
        if "multipart" in ctype:
            form = await request.form()
            upload = form.get("chunk")
            data = await upload.read() if upload is not None else b""
            # Legacy WebM chunks cannot be played as raw PCM; decode
            # with ffmpeg to s16le 16k before feeding Pulse.
            if data[:4] == b"\x1aE\xdf\xa3" and shutil.which("ffmpeg"):
                try:
                    dec = subprocess.run(
                        ["ffmpeg", "-nostdin", "-i", "pipe:0", "-ac", "1",
                         "-ar", "16000", "-f", "s16le", "pipe:1"],
                        input=data, capture_output=True, timeout=10)
                    data = dec.stdout
                except Exception:
                    data = b""
        else:
            data = await request.body()
        # s16 alignment: an odd byte shifts every later sample.
        if len(data) % 2:
            data = data[:-1]
        _rate_hdr = request.headers.get("x-audio-sample-rate")
        if _rate_hdr and _rate_hdr.strip() not in ("16000", "16k"):
            return _err(400, f"mic PCM must be s16le 16000Hz mono, "
                             f"got sample-rate {_rate_hdr}")
        b = audio_bucket(exact)
        # Echo gate (half-duplex): while the app is speaking — plus a
        # short tail for Hear playback lag — browser mic PCM is the
        # app's own voice coming back through the speakers, so feed
        # silence of the same length instead (stream pacing and
        # Mark's mic callbacks stay continuous; he just cannot hear
        # himself). Reopens automatically once speaker audio stops;
        # typed GUI commands are never gated. Only non-silent gated
        # chunks are counted, so the counters name echo actually
        # blocked, not silence replaced with silence.
        if data and _echo_gate_active(b):
            if _pcm_level(data) > 0.01:
                with audio_lock:
                    b["mic_gated_bytes"] = \
                        b.get("mic_gated_bytes", 0) + len(data)
                    b["mic_gated_chunks"] = \
                        b.get("mic_gated_chunks", 0) + 1
                    b["mic_gated_at"] = _now()
            data = b"\x00" * len(data)
        _append_pcm(b, "mic", data)
        if not data:
            return {"ok": True, "audio": audio_status(exact)}
        # Honest failure: this used to return ok=True even when Pulse
        # or pacat was missing/dead, so the viewer claimed
        # "Microphone live" while Mark heard silence. ensure_pulse is
        # only re-run when the feed process needs (re)starting —
        # calling it per ~85ms chunk blocked the event loop on pactl.
        # Per-bucket spawn lock: concurrent first chunks must not
        # spawn two pacat/writers splitting PCM between streams.
        with b.setdefault("mic_spawn_lock", threading.Lock()):
            proc = b.get("play_proc")
            writer = b.get("mic_writer")
            if proc is not None and proc.poll() is None and writer is not None \
                    and not writer.is_alive():
                # Writer died (pacat stdin error) while pacat lingered:
                # queued PCM would never reach Mark. Restart the feed.
                try:
                    proc.kill()
                except Exception:
                    pass
                proc = None
                b["play_proc"] = None
            if proc is not None and proc.poll() is None \
                    and _now() - bridge.get("pulse_checked", 0) > 10:
                # Re-assert bridge devices/unmute while Talk feeds; a
                # suspended/muted monitor source is silent Mark input.
                ensure_pulse()
            if proc is None or proc.poll() is not None:
                if not ensure_pulse():
                    b["mic_error"] = ("PulseAudio not running: "
                                      + (bridge.get("pulse_error") or "unknown"))
                    return _err(503, b["mic_error"],
                                audio=audio_status(exact))
                if not shutil.which("pacat"):
                    b["mic_error"] = "pacat not installed in image"
                    return _err(503, b["mic_error"],
                                audio=audio_status(exact))
                try:
                    proc = subprocess.Popen(
                        ["pacat", "--playback",
                         "--device=agentbench_mic_sink",
                         f"--rate={b['mic_rate']}", "--channels=1",
                         "--format=s16le", "--latency-msec=50"],
                        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE, env=pulse_env())
                except Exception as e:
                    b["mic_error"] = f"mic feed failed to start: {e}"
                    b["play_proc"] = None
                    return _err(503, b["mic_error"],
                                audio=audio_status(exact))
                b["play_proc"] = proc
                b["mic_error"] = None
                with audio_lock:
                    # Drop stale queued speech from a dead feed; replaying
                    # seconds-old audio into a fresh pacat confuses Mark.
                    b["mic_feed_buf"] = bytearray()
                log_console("APPS", f"Mic feed started for {exact} "
                                    "(pacat -> agentbench_mic_sink -> "
                                    "agentbench_mic source).")

                def _mic_stderr(p=proc, bucket=b):
                    try:
                        tail = p.stderr.read().decode("utf-8", "replace")
                    except Exception:
                        tail = ""
                    if p.poll() not in (None, 0) or tail.strip():
                        bucket["mic_error"] = (
                            "mic feed (pacat) exited"
                            + (f" {p.poll()}" if p.poll() is not None else "")
                            + (f": {tail.strip()[-300:]}" if tail.strip()
                               else ""))
                threading.Thread(target=_mic_stderr, daemon=True,
                                 name=f"mic-feed-err-{exact}").start()

                def _mic_writer(p=proc, bucket=b):
                    # Blocking full writes on a thread: the old single
                    # non-blocking os.write silently dropped the tail of
                    # every partial write (and whole chunks on
                    # BlockingIOError), corrupting/starving the PCM Mark
                    # heard while the browser meter moved normally.
                    while p.poll() is None:
                        with audio_lock:
                            chunk = bytes(bucket["mic_feed_buf"][:65536])
                            del bucket["mic_feed_buf"][:len(chunk)]
                        if not chunk:
                            # Silence keepalive pacing: without it the
                            # feed starves between Talk chunks, the sink
                            # idle-suspends, the virtual source stops
                            # delivering frames and Mark's callback stalls;
                            # the next utterance head is clipped on uncork.
                            chunk = b"\x00\x00" * 320  # 20ms at 16k
                            try:
                                p.stdin.write(chunk)
                                p.stdin.flush()
                            except Exception as e:
                                bucket["mic_error"] = f"mic feed write failed: {e}"
                                if bucket.get("play_proc") is p:
                                    bucket["play_proc"] = None
                                return
                            time.sleep(0.02)
                            continue
                        try:
                            view = memoryview(chunk)
                            while view:
                                written = p.stdin.write(view)
                                if not written:
                                    raise BrokenPipeError("pacat stdin closed")
                                view = view[written:]
                            p.stdin.flush()
                            bucket["mic_feed_written"] += len(chunk)
                        except Exception as e:
                            bucket["mic_error"] = f"mic feed write failed: {e}"
                            if bucket.get("play_proc") is p:
                                bucket["play_proc"] = None
                            return
                writer = threading.Thread(target=_mic_writer, daemon=True,
                                          name=f"mic-feed-write-{exact}")
                b["mic_writer"] = writer
                writer.start()
            with audio_lock:
                b["mic_feed_buf"] += data
                # Bound latency ~1s: queued speech older than that is
                # dropped by Mark's speaking/echo gates anyway. Drop an
                # EVEN byte count or s16 alignment shifts permanently.
                cap = b["mic_rate"] * 2
                if len(b["mic_feed_buf"]) > cap:
                    drop = len(b["mic_feed_buf"]) - cap // 2
                    drop -= drop % 2
                    del b["mic_feed_buf"][:drop]
                    b["mic_feed_dropped"] += drop
        return {"ok": True, "audio": audio_status(exact)}

    @app.get("/api/twelfth/apps/{name}/gui/audio/mic.pcm")
    def mic_pull(request: Request, name: str, since: int = 0):
        if (r := gate(request)) is not None:
            return r
        _, exact = app_folder(name)
        b = audio_bucket(exact)
        with audio_lock:
            start = max(0, len(b["mic"]) - (b["mic_seq"] - since)) if since else 0
            data = bytes(b["mic"][start:])
            seq = b["mic_seq"]
        return Response(data, media_type="application/octet-stream", headers={
            "X-Audio-Seq": str(seq), "Cache-Control": "no-store"})

    # -- pairing + first-run setup (items 27, 28) ----------------------------
    def pairing_path(name):
        return os.path.join(state_dir, f"pairing-{name}.json")

    @app.post("/api/twelfth/apps/{name}/gui/pairing/mint")
    def pairing_mint(request: Request, name: str):
        if (r := gate(request)) is not None:
            return r
        _, exact = app_folder(name)
        key = secrets.token_urlsafe(24)
        record = {"sha256": hashlib.sha256(key.encode()).hexdigest(),
                  "minted": _now(), "attempts": 0}
        Path(pairing_path(exact)).write_text(json.dumps(record))
        os.chmod(pairing_path(exact), 0o600)
        return {"ok": True, "pairing_key": key,
                "note": "Shown once; only its hash is stored. At most 3 "
                        "failed verify attempts, then mint again."}

    @app.post("/api/twelfth/apps/{name}/gui/pairing/verify")
    def pairing_verify(request: Request, name: str, req: PairReq):
        if (r := gate(request)) is not None:
            return r
        _, exact = app_folder(name)
        try:
            record = json.loads(Path(pairing_path(exact)).read_text())
        except Exception:
            return _err(404, "No pairing key minted for this app; mint one first.")
        if record.get("attempts", 0) >= 3:
            return _err(429, "Pairing failed 3 times — use 'Pair dashboard "
                             "again' to mint a fresh key.")
        ok = hmac.compare_digest(
            hashlib.sha256((req.key or "").encode()).hexdigest(),
            record.get("sha256", ""))
        if not ok:
            record["attempts"] = record.get("attempts", 0) + 1
            Path(pairing_path(exact)).write_text(json.dumps(record))
            return _err(403, "Pairing key does not match.")
        record["paired_at"] = _now()
        record["attempts"] = 0
        Path(pairing_path(exact)).write_text(json.dumps(record))
        os.chmod(pairing_path(exact), 0o600)
        return {"ok": True, "paired": True}

    # ======================================================================
    # Per-app data folder (item 31) + script delivery (item 32)
    # ======================================================================
    def strip_credentials(value, path="", skipped=None):
        skipped = skipped if skipped is not None else []
        if isinstance(value, dict):
            out = {}
            for k, v in value.items():
                child = f"{path}.{k}" if path else str(k)
                if CREDENTIAL_KEY_RE.search(str(k)):
                    skipped.append(child)
                    continue
                out[k] = strip_credentials(v, child, skipped)
            return out
        if isinstance(value, list):
            return [strip_credentials(v, f"{path}[{i}]", skipped)
                    for i, v in enumerate(value)]
        return value

    def app_data_path(name):
        # Per-app data lives inside the project folder
        # (apps/<app>/data/app-data.json); a legacy
        # data/<app>/app-data.json is adopted copy-if-newer and kept.
        _, exact = app_folder(name)
        folder = os.path.join(workspace, "apps", exact, "data")
        path = os.path.join(folder, "app-data.json")
        legacy = os.path.join(workspace, "data", exact, "app-data.json")
        try:
            if os.path.isfile(legacy) and (not os.path.isfile(path) or
                    os.path.getmtime(legacy) > os.path.getmtime(path)):
                os.makedirs(folder, exist_ok=True)
                shutil.copy2(legacy, path)
        except OSError:
            pass
        return exact, path

    @app.get("/api/twelfth/apps/{name}/app-data")
    def app_data_load(request: Request, name: str):
        if (r := gate(request)) is not None:
            return r
        exact, path = app_data_path(name)
        if not os.path.isfile(path):
            return {"ok": True, "name": exact, "data": {},
                    "path": rel_of(path), "exists": False}
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception as e:
            return _err(500, f"app-data.json is not valid JSON: {e}")
        return {"ok": True, "name": exact, "data": data,
                "path": rel_of(path), "exists": True,
                "modified": os.path.getmtime(path)}

    @app.put("/api/twelfth/apps/{name}/app-data")
    @app.post("/api/twelfth/apps/{name}/app-data")
    def app_data_save(request: Request, name: str, req: AppDataReq):
        if (r := gate(request)) is not None:
            return r
        exact, path = app_data_path(name)
        skipped = []
        clean = strip_credentials(req.data or {}, skipped=skipped)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        Path(tmp).write_text(json.dumps(clean, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        return {"ok": True, "name": exact, "path": rel_of(path),
                "skipped_credential_keys": skipped,
                "modified": os.path.getmtime(path)}

    @app.delete("/api/twelfth/apps/{name}/app-data")
    def app_data_delete(request: Request, name: str):
        if (r := gate(request)) is not None:
            return r
        exact, path = app_data_path(name)
        if os.path.isfile(path):
            os.remove(path)
        return {"ok": True, "name": exact, "deleted": True}

    @app.get("/api/twelfth/apps/{name}/script-delivery")
    def script_delivery_ep(request: Request, name: str):
        if (r := gate(request)) is not None:
            return r
        _, exact = app_folder(name)
        return {"ok": True, "name": exact, **script_delivery(exact)}

    log_console("APPS", "Twelfth-batch backend registered "
                        f"(owner gate {'configured' if owner_token() else 'DISABLED — set ' + TOKEN_ENV}).")
    return {"registered": True, "owner_gate_configured": bool(owner_token()),
            "prefix": "/api/twelfth"}
