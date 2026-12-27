"""Twelfth-batch backend chunk B: Story mode, voice profiles/cloning,
Maya1 voice design, generation restore, auto-assigned sessions, and the
git_deployer assessment/deploy endpoints (plan items 13-26).

Integration
-----------
    from twelfth_voice_story import register_voice_story
    helpers = register_voice_story(app, ctx)

``ctx`` may be a dict or an object.  Recognised keys/attributes:

  WORKSPACE_DIR (str, required-ish; defaults to ./workspace)
  safe_path(rel) -> abs path inside the workspace (raises ValueError)
  log_console(source, message)
  clean_env(key, default="") -> str
  load_voice_profiles() -> list[dict]
  save_voice_profiles(list[dict])
  require_owner(request) -> None/True to allow; False/str/JSONResponse to
      deny; may also raise HTTPException.  REQUIRED for git_deployer and
      model provisioning: without it those endpoints fail closed (503),
      because the repo app has no owner gate of its own and cloning/
      running repos or downloading model binaries must never be an
      unauthenticated endpoint (plan: token-gated, disabled unless set).
  create_chat_session(mode, folder_id=None) / resolve_chat_session /
  append_session_message / get_chat_session  (optional delegation)
  llm_call(prompt) -> str  (optional Story text generation hook)
  zipvoice_runner(text, sample_path, out_dir, takes) -> list[take dicts]
  maya1_runner(text, description, emotion_tags, out_path) -> path/dict
  MEDIA_FOLDERS / MEDIA_ASSIGNMENTS / save_media_folders() (optional,
      for the pinned Voice Profile folder in Files -> Audio)

CHAT_SESSION_MODES handling note: agent_web.py currently has
``CHAT_SESSION_MODES = ("general", "image", "video", "audio")`` -- no
"story".  Until the integrator adds "story" there (and to
``_mode_for_media_mode``), create_chat_session("story") would silently
coerce to "general", so this module keeps Story sessions in its own
store (data/story_sessions.json) and NEVER writes a story into a
general session.  ``validate_session_mode`` below is the helper the
integrator can use once "story" is added; pass
``ctx["story_in_chat_sessions"]=True`` plus the session callables to
delegate Story storage to chat sessions instead.

Clone semantics (items 24-25): a voice profile IS its original sample.
There are no "speaks with" preset dropdowns here; preset fields
(voice_id / voice_label / speaks_with) are stripped on save and hidden
in this module's views.  NOTE: agent_web._normalize_voice_profile
re-adds voice_id/voice_label on load -- the integrator should remove
that for clone profiles, or old preset semantics creep back in.
Synthesis with a profile clones the exact sample via full ZipVoice or
fails plainly; a default/preset voice is NEVER substituted.  Maya1
(item 26) designs a voice from a description and cannot clone a
sample, so it never replaces a profile either.

No secrets are read, stored, or returned by this module.  Subprocesses
(git deployer) get a minimal environment with no inherited API keys.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timedelta

from fastapi import File, Form, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Constants (plan items 13-26)
# ---------------------------------------------------------------------------

TWELFTH_SESSION_MODES = ("general", "image", "video", "audio", "story")

# Windows-only distributions (Mark-LVIII lists plain `pywin32` with no
# marker): no Linux build exists, so pip install -r dies on Linux.
# Skip those lines via a filtered copy; requirements.txt untouched.
# Keep in sync with twelfth_backend.WINDOWS_ONLY_DISTS.
WINDOWS_ONLY_DISTS = {
    "pywin32", "pypiwin32", "pywin32-ctypes", "pywinpty", "winpty",
    "windows-curses", "comtypes", "pywinauto", "win32-setctime",
    "win32ctypes", "pywin32-system32", "pycaw", "win10toast", "wmi",
}


def filter_requirements_file(req_file):
    """(path_to_install, skipped) -- see twelfth_backend twin."""
    if sys.platform == "win32":
        return req_file, []
    try:
        with open(req_file, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except Exception:
        # Never fall back to the original (skipped lines still in it);
        # temp copy instead, relative -r/-e rewritten absolute.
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
    skipped, out = [], []
    for raw in lines:
        s = raw.strip()
        name = re.sub(r"[-_.]+", "-",
                      re.split(r"[<>=!~\[ ;]", s)[0]).lower() if s else ""
        if s and not s.startswith(("#", "-")) \
                and (name in WINDOWS_ONLY_DISTS or name in ("core", "gui")):
            skipped.append(s)
            out.append(f"# skipped on {sys.platform} (Windows-only): {s}")
        else:
            out.append(raw)
    if not skipped:
        return req_file, []
    filtered = os.path.join(os.path.dirname(os.path.abspath(req_file)),
                            ".agentbench-requirements.filtered.txt")
    try:
        with open(filtered, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
        return filtered, skipped
    except Exception:
        # Never fall back to the original (skipped lines still in it);
        # temp copy instead, relative -r/-e rewritten absolute.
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

VOICE_IMPORT_EXTS = (".mp3", ".wav", ".m4a", ".ogg", ".webm", ".flac", ".aac")
VOICE_IMPORT_MAX_BYTES = 6 * 1024 * 1024  # item 18: <= 6 MB
VOICE_SAMPLES_REL = "data/voice-profiles"
PINNED_VOICE_FOLDER_ID = "voice-profile-folder"
PINNED_VOICE_FOLDER_NAME = "📁 Voice Profile"

STORY_LENGTHS = {"short": 3, "medium": 5, "long": 8}  # scenes
STORY_TEXT_ONLY_NOTICE = (
    "Story is text-only: dialogue is attributed to the chosen voice "
    "profile / mapped profile-sheet voices, but no audio is synthesised "
    "here and no default voice is substituted."
)

RESTORE_KINDS = ("audio", "image", "video", "story", "files")
RESTORE_TTL_SECONDS = 6 * 3600

# Full ZipVoice (item 25).  The plan/memory record no pinned URL or
# SHA-256 for the full model, so none is invented here: provisioning
# needs ZIPVOICE_MODEL_URL (+ ZIPVOICE_MODEL_SHA256 to verify) in the
# environment or ctx, and reports "unverified" plainly without a hash.
ZIPVOICE = {
    "name": "ZipVoice (full model, not distilled/int8)",
    "cache_rel": "data/models/zipvoice",
    "url_env": "ZIPVOICE_MODEL_URL",
    "sha256_env": "ZIPVOICE_MODEL_SHA256",
    "pinned_sha256": None,  # not recorded in plan/memory -- unverified
    "note": ("Several takes per sentence are scored on voice/pitch/"
             "expression and the kept take must verify word-for-word "
             "against the requested text (item 25). A 10-30s sample "
             "clones closer than a ~3s one."),
}

# Maya1 on CPU (item 26): Q4 GGUF ~2.3 GB + SNAC codec, cached once.
# Exact byte sizes / SHA-256 are not recorded in plan/memory, so only
# the approximate size from the plan is stated; hashes are unverified
# until pinned via env/ctx.
MAYA1 = {
    "name": "Maya1 expressive voice design (CPU, Q4 GGUF + SNAC)",
    "cache_rel": "data/models/maya1",
    "url_env": "MAYA1_MODEL_URL",
    "sha256_env": "MAYA1_MODEL_SHA256",
    "approx_size": "~2.3 GB (Q4 GGUF) + SNAC codec, per plan item 26",
    "pinned_sha256": None,  # not recorded in plan/memory -- unverified
    "note": ("Designs a voice from a description; cannot clone a "
             "sample, so it never replaces a voice profile."),
}
MAYA1_PRESETS = [
    {"id": "warm-narrator", "label": "Warm narrator",
     "description": "Warm, friendly adult narrator, clear diction, gentle pace"},
    {"id": "deep-cinematic", "label": "Deep cinematic",
     "description": "Deep, resonant cinematic voice, slow and deliberate"},
    {"id": "bright-host", "label": "Bright host",
     "description": "Bright, upbeat presenter voice, energetic and smiling"},
    {"id": "calm-guide", "label": "Calm guide",
     "description": "Calm, reassuring guide voice, soft and steady"},
    {"id": "storyteller", "label": "Storyteller",
     "description": "Expressive storyteller, varied pitch, dramatic pauses"},
]
MAYA1_EMOTION_TAGS = ["happy", "sad", "angry", "excited", "calm",
                      "whispering", "laughing", "serious", "gentle", "dramatic"]

# System dependencies an assessed repo may need provisioned (item 13:
# Mark-LVIII needed PulseAudio/pactl, brightnessctl, espeak-ng, plus
# PortAudio/EGL from item 10).  Detected, reported -- never silently
# installed by assess.
EXTRA_DEP_HINTS = {
    "pulseaudio": "PulseAudio (pactl) -- headless null sink/source for voice apps",
    "pactl": "PulseAudio (pactl) -- headless null sink/source for voice apps",
    "brightnessctl": "brightnessctl",
    "espeak": "espeak-ng",
    "sounddevice": "PortAudio library (sounddevice)",
    "pyaudio": "PortAudio library (PyAudio)",
    "pyqt": "Qt runtime + EGL/offscreen platform (PyQt)",
    "pyside": "Qt runtime + EGL/offscreen platform (PySide)",
    "opencv": "OpenCV native libraries (libGL)",
    "cv2": "OpenCV native libraries (libGL)",
    "ffmpeg": "ffmpeg",
    "playwright": "Playwright browsers (playwright install)",
}


def validate_session_mode(mode, allowed=TWELFTH_SESSION_MODES):
    """Return the mode if valid (incl. 'story'), else None.

    Unlike agent_web.create_chat_session this never coerces an unknown
    or story mode to 'general' -- a send must land in its own mode."""
    m = (mode or "").strip().lower()
    return m if m in allowed else None


def _normalize_words(text):
    return re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower()).split()


def verify_transcript(requested, transcript):
    """Word-for-word check (item 25): exact normalised word sequence.
    The old >=30%-overlap acceptance is explicitly not used."""
    return _normalize_words(requested) == _normalize_words(transcript)


def score_take(take, requested_text=""):
    """Score one synthesis take.  Runner-supplied voice/pitch/expression
    scores (0..1) are combined; a take whose transcript is not
    word-for-word is disqualified (score -1) when a transcript is given."""
    if take.get("transcript") is not None and requested_text:
        if not verify_transcript(requested_text, take.get("transcript")):
            return -1.0
    parts = [float(take[k]) for k in ("voice_score", "pitch_score",
                                      "expression_score", "score")
             if isinstance(take.get(k), (int, float))]
    return sum(parts) / len(parts) if parts else 0.0


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class StoryReq(BaseModel):
    prompt: str = ""
    message: str = ""                 # alias for prompt
    session_id: str | None = ""       # null/empty = fresh story session
    length: str = "short"             # short|medium|long
    scenes: int = 0                   # explicit scene count (1-12)
    voice_profile_id: str | None = ""  # narration voice; null/""=None
    reference_images: list = []       # [{path, name}] or [path]
    profile_sheets: list = []         # [{path|id, name, audio_profile_id}]
    video_clips: list = []            # [{path, name}] or [path]
    projects: list = []               # [{id, name, folder_id, clips:[...]}]
    sources: dict = {}
    profile_sheet_ids: list = []
    video_clip_ids: list = []
    video_project_ids: list = []
    folder_id: str = ""       # pending folder on first submit
    fresh_session: bool = False
    voice_id: str = ""        # country/server voice pick (alternative)
    uploaded_reference_images: list = []                # alternative grouped form


class SheetAudioReq(BaseModel):
    sheet_id: str = ""
    sheet_path: str = ""
    audio_profile_id: str | None = None   # None/"" clears -> default None
    profile_id: str | None = None         # frontend alias for audio_profile_id


class ProfileManageReq(BaseModel):
    name: str = ""


class CloneProfileReq(BaseModel):
    name: str = ""


class CloneSpeakReq(BaseModel):
    profile_id: str
    text: str
    takes: int = 3
    session_id: str = ""
    folder_id: str = ""
    fresh_session: bool = False
    # Avatar country/language selection: target accent/pronunciation
    # for the cloned exact sample. Empty = profile language.
    locale: str = ""
    accent_locale: str = ""


class Maya1Req(BaseModel):
    profile_id: str = ""  # saved voice style (kind=style)
    text: str
    session_id: str = ""
    folder_id: str = ""
    fresh_session: bool = False
    description: str = ""
    preset: str = ""
    emotion_tags: list = []
    locale: str = ""
    accent_locale: str = ""


class ClipToProfileReq(BaseModel):
    audio_path: str = ""    # existing workspace audio clip (voice style clip)
    name: str = ""          # new clone profile name
    style_id: str = ""      # originating voice style, if known
    sample_text: str = ""   # text the clip speaks, if known


class StyleToProfileReq(BaseModel):
    name: str = ""          # new clone profile name (default: style name)
    sample_text: str = ""   # text Maya1 speaks for the profile sample
    keep_style: bool = True  # keep original style as well as new profile


class RestoreReq(BaseModel):
    action: str = "pin"               # pin|refresh|clear
    kind: str = ""                    # audio|image|video|story|files
    section: str = ""
    session_id: str = ""
    job_id: str = ""
    draft: str = ""
    detail: dict = {}


class AutoSessionReq(BaseModel):
    mode: str = "general"
    folder_id: str = ""


class DeployerReq(BaseModel):
    repo_url: str = ""
    local_path: str = ""              # workspace-relative, e.g. apps/Foo
    name: str = ""
    install: bool = True
    run: bool = True
    port: int = 0


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def register_voice_story(app, ctx):
    """Register all chunk-B routes on ``app``.  Returns a helpers dict
    (unmap_on_profile_delete, validate_session_mode, status fns)."""

    def C(key, default=None):
        if isinstance(ctx, dict):
            return ctx.get(key, default)
        return getattr(ctx, key, default)

    workspace = C("WORKSPACE_DIR") or os.path.join(os.getcwd(), "workspace")
    _safe = C("safe_path")
    _log = C("log_console") or (lambda src, msg: None)
    _clean_env = C("clean_env") or (
        lambda k, d="": (os.environ.get(k) or d).strip().strip('"').strip("'"))
    _load_profiles = C("load_voice_profiles") or (lambda: [])
    _save_profiles = C("save_voice_profiles") or (lambda profiles: None)
    require_owner = C("require_owner")

    def safe_path(rel):
        if _safe:
            return _safe(rel)
        rel = (rel or "").replace("\\", "/").lstrip("/")
        root = os.path.realpath(workspace)
        full = os.path.realpath(os.path.join(root, rel))
        if full != root and not full.startswith(root + os.sep):
            raise ValueError("Path escapes the workspace.")
        return full

    lock = threading.Lock()

    def read_json(rel, default):
        try:
            full = safe_path(rel)
            if os.path.isfile(full):
                with open(full, "r", encoding="utf-8") as f:
                    return json.load(f)
        except Exception as e:
            _log("TWELFTH", f"Could not read {rel}: {e}")
        return default

    def write_json(rel, data):
        full = safe_path(rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = full + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, full)

    def now_iso():
        return datetime.now().isoformat(timespec="seconds")

    def err(message, status=400, **extra):
        return JSONResponse({"error": message, **extra}, status_code=status)

    def accent_locale(req, fallback=""):
        """Canonical selected country/language locale, '' if invalid."""
        raw = (getattr(req, "accent_locale", "")
               or getattr(req, "locale", "") or fallback or "")
        loc = str(raw).replace("_", "-").strip()
        if not loc:
            return ""
        if not re.match(r"^[A-Za-z]{2,3}(?:-[A-Za-z]{4})?"
                        r"(?:-(?:[A-Za-z]{2}|\d{3}))?"
                        r"(?:-[A-Za-z0-9]{5,8}|-\d[A-Za-z0-9]{3})*$", loc):
            return None
        parts = loc.split("-")
        out = [parts[0].lower()]
        for part in parts[1:]:
            if len(part) == 4 and part.isalpha():
                out.append(part.title())
            elif len(part) == 2 and part.isalpha():
                out.append(part.upper())
            else:
                out.append(part)
        return "-".join(out)

    def owner_gate(request):
        """None if allowed, else a JSONResponse.  Fails closed when no
        require_owner was supplied (repo app has no owner gate)."""
        if not callable(require_owner):
            # Fall back to the same token convention as chunk A
            # (twelfth_backend): AGENTBENCH_OWNER_TOKEN env, presented as
            # X-AgentBench-Owner-Token or Authorization: Bearer.
            import hmac
            expected = _clean_env("AGENTBENCH_OWNER_TOKEN")
            if not expected:
                return err("This endpoint is disabled: no owner/token gate "
                           "is configured (ctx require_owner or "
                           "AGENTBENCH_OWNER_TOKEN). Cloning/running repos "
                           "and provisioning model binaries are never "
                           "exposed unauthenticated.", 503)
            presented = (request.headers.get("x-agentbench-owner-token") or "").strip()
            if not presented:
                auth = request.headers.get("authorization") or ""
                if auth.lower().startswith("bearer "):
                    presented = auth[7:].strip()
            if not presented or not hmac.compare_digest(presented, expected):
                return err("Forbidden: a valid owner token is required "
                           "(X-AgentBench-Owner-Token or Authorization: "
                           "Bearer).", 403)
            return None
        try:
            try:
                verdict = require_owner(request)
            except TypeError:
                verdict = require_owner()
        except Exception as e:  # HTTPException etc. from the gate
            status = getattr(e, "status_code", 403)
            return err(str(getattr(e, "detail", e) or "Owner check failed."),
                       status if isinstance(status, int) else 403)
        if verdict is None or verdict is True:
            return None
        if isinstance(verdict, JSONResponse):
            return verdict
        return err(str(verdict) if isinstance(verdict, str) and verdict
                   else "Owner/token required for this endpoint.", 403)

    # -- voice profiles: clone semantics ------------------------------------

    def profile_sample(p):
        return p.get("sample_path") or p.get("recording_path") or None

    def public_profile(p, folder_id=None):
        sample = profile_sample(p)
        exists = False
        if sample:
            try:
                exists = os.path.isfile(safe_path(sample))
            except ValueError:
                exists = False
        is_style = p.get("kind") == "style" or p.get("source") == "maya1-design"
        return {
            "id": p.get("id"), "name": p.get("name", ""),
            "kind": "style" if is_style else "clone",
            "source": p.get("source"),
            "description": (p.get("description", "") if is_style else
                            p.get("style_description", "")),
            "emotion_tags": p.get("emotion_tags", []) if is_style else [],
            "converted_from_style_id": p.get("converted_from_style_id"),
            "converted_from_style_name": p.get("converted_from_style_name"),
            "sample_text": p.get("sample_text", ""),
            "voice_id": "maya1" if is_style else "clone",
            "voice_label": ("🎭 Voice style — designed from description (Maya1)"
                            if is_style else
                            "Cloned from your original sample"),
            # Clone semantics: the profile IS the original sample.
            # No preset "speaks with" voice is exposed or used.
            "clone_source": None if is_style else
                            ("original_sample" if sample else None),
            "sample_path": sample,
            "recording_path": sample,
            "recording_url": f"/api/preview/{sample}" if sample else None,
            "sample_exists": exists,
            "language": p.get("language", "en-US"),
            "duration_ms": p.get("duration_ms", 0),
            "size": p.get("size", 0),
            "created_at": p.get("created_at", ""),
            "folder_id": folder_id,
            "speaks_with": None,
        }

    def save_profiles_clone_semantics(profiles):
        cleaned = []
        for p in profiles:
            q = dict(p)
            sample = profile_sample(q)
            if sample:
                q["sample_path"] = sample
                q["recording_path"] = sample
            # Strip preset-voice fields: never a substitute voice.
            # Designed styles keep kind/description/tags (Maya1 design).
            for k in ("speaks_with", "preset_voice"):
                q.pop(k, None)
            if q.get("kind") == "style" or q.get("source") == "maya1-design":
                q["kind"] = "style"; q["source"] = "maya1-design"
                q["voice_id"] = "maya1"
                q["sample_path"] = None; q["recording_path"] = None
            else:
                q.pop("voice_id", None); q.pop("voice_label", None)
            cleaned.append(q)
        _save_profiles(cleaned)
        return cleaned

    # -- pinned Voice Profile folder (item 18) -------------------------------
    # Own assignment store, mirrored into ctx media folders when given.
    FOLDER_REL = "data/voice_profile_folder.json"

    def folder_store():
        data = read_json(FOLDER_REL, {})
        if not isinstance(data, dict):
            data = {}
        data.setdefault("folder", {
            "id": PINNED_VOICE_FOLDER_ID, "name": PINNED_VOICE_FOLDER_NAME,
            "kind": "audio", "pinned": True, "can_rename": False,
            "can_delete": False})
        data.setdefault("assignments", {})  # profile_id -> folder_id
        return data

    def assign_profile_folder(profile_id, folder_id):
        """Assign a profile to a folder.  'No folder' (None/'') files it
        back into the pinned Voice Profile folder (item 18); another
        Audio folder is allowed."""
        target = folder_id or PINNED_VOICE_FOLDER_ID
        with lock:
            data = folder_store()
            data["assignments"][profile_id] = target
            write_json(FOLDER_REL, data)
        # Mirror into Files media folders if the integrator supplied them.
        folders, assignments = C("MEDIA_FOLDERS"), C("MEDIA_ASSIGNMENTS")
        if isinstance(folders, list) and isinstance(assignments, dict):
            if not any(f.get("id") == PINNED_VOICE_FOLDER_ID for f in folders):
                folders.append({**folder_store()["folder"],
                                "created_at": now_iso(), "updated_at": now_iso()})
            assignments[f"audio:voice_profile:{profile_id}"] = target
            save_mf = C("save_media_folders") or C("_save_media_folders_locked")
            if callable(save_mf):
                try:
                    save_mf()
                except Exception as e:
                    _log("AUDIO", f"Could not mirror voice folder: {e}")
        return target

    def profile_folder_id(profile_id):
        return folder_store()["assignments"].get(
            profile_id, PINNED_VOICE_FOLDER_ID)

    def gather_unfiled_profiles(profiles):
        """Older unfiled profiles are gathered into the pinned folder."""
        data = folder_store()
        changed = False
        for p in profiles:
            if p.get("id") and p["id"] not in data["assignments"]:
                data["assignments"][p["id"]] = PINNED_VOICE_FOLDER_ID
                changed = True
        if changed:
            with lock:
                write_json(FOLDER_REL, data)
        return data["assignments"]

    # -- profile-sheet audio mapping (item 15) -------------------------------
    SHEET_REL = "data/profile_sheet_audio.json"

    def sheet_mappings():
        data = read_json(SHEET_REL, {})
        return data if isinstance(data, dict) else {}

    def unmap_on_profile_delete(profile_id):
        """Deleting a voice profile unmaps every profile sheet using it
        (back to the default: None).  Returns sheets unmapped."""
        with lock:
            data = sheet_mappings()
            hits = [k for k, v in data.items() if v == profile_id]
            for k in hits:
                data.pop(k, None)
            if hits:
                write_json(SHEET_REL, data)
        if hits:
            _log("AUDIO", f"Unmapped {len(hits)} profile sheet(s) from "
                          f"deleted voice profile {profile_id}")
        return hits

    @app.get("/api/profile-sheets/audio-mapping")
    def api_sheet_audio_list():
        profiles = {p.get("id"): p.get("name", "")
                    for p in _load_profiles()}
        return {"mappings": [
            {"sheet_id": k, "audio_profile_id": v,
             "audio_profile_name": profiles.get(v)}
            for k, v in sorted(sheet_mappings().items())],
            "default": None}

    @app.post("/api/profile-sheets/audio-mapping")
    def api_sheet_audio_set(req: SheetAudioReq):
        sheet = (req.sheet_id or req.sheet_path or "").strip()
        if not sheet:
            return err("sheet_id (or sheet_path) is required.")
        raw_profile = req.profile_id if "profile_id" in req.model_fields_set \
            else req.audio_profile_id
        profile_id = (raw_profile or "").strip() or None
        if profile_id and not any(p.get("id") == profile_id
                                  for p in _load_profiles()):
            return err(f"Voice profile '{profile_id}' no longer exists — "
                       "pick another, or None.", 404)
        with lock:
            data = sheet_mappings()
            if profile_id is None:
                data.pop(sheet, None)   # cleared -> default None
            else:
                data[sheet] = profile_id
            write_json(SHEET_REL, data)
        _log("AUDIO", f"Profile sheet {sheet} audio profile -> {profile_id}")
        return {"sheet_id": sheet, "audio_profile_id": profile_id,
                "default": None}

    # -- voice profile import + management (items 18-19, 24) -----------------

    async def read_import(file: UploadFile):
        ext = os.path.splitext(file.filename or "")[1].lower()
        if ext not in VOICE_IMPORT_EXTS:
            return None, err(
                f"Unsupported audio file '{ext or file.filename}'. Import "
                f"one of: {', '.join(e[1:] for e in VOICE_IMPORT_EXTS)}.")
        data = await file.read()
        if not data:
            return None, err("The imported audio file was empty.")
        if len(data) > VOICE_IMPORT_MAX_BYTES:
            return None, err("The imported audio file is larger than 6 MB.")
        return (ext, data), None

    @app.post("/api/voice-profiles/import")
    async def api_import_voice_profile(name: str = Form(""),
                                       language: str = Form("en-US"),
                                       file: UploadFile = File(...)):
        """Import an audio file as a voice profile (item 18).  The file
        becomes the profile's original sample (clone source, item 24);
        no preset voice is attached.  Saved in the pinned Voice
        Profile folder and immediately selectable (auto_selected)."""
        name = (name or "").strip()
        if not name:
            return err("A profile name is required.")
        got, problem = await read_import(file)
        if problem:
            return problem
        ext, data = got
        profile_id = uuid.uuid4().hex[:10]
        rel = f"{VOICE_SAMPLES_REL}/{profile_id}{ext}"
        dest = safe_path(rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(data)
        profile = {"id": profile_id, "name": name[:120],
                   "sample_path": rel, "recording_path": rel,
                   "language": language or "en-US",
                   "duration_ms": 0, "size": len(data),
                   "created_at": now_iso(), "source": "import"}
        profiles = _load_profiles()
        profiles.append(profile)
        save_profiles_clone_semantics(profiles)
        folder_id = assign_profile_folder(profile_id, PINNED_VOICE_FOLDER_ID)
        _log("AUDIO", f"Voice profile imported: {name} ({profile_id})")
        return {"profile": public_profile(profile, folder_id),
                "auto_selected": True,
                "folder": folder_store()["folder"]}

    @app.get("/api/voice-profiles/manage")
    def api_manage_voice_profiles():
        profiles = _load_profiles()
        assignments = gather_unfiled_profiles(profiles)
        out = [public_profile(p, assignments.get(p.get("id"),
                                                 PINNED_VOICE_FOLDER_ID))
               for p in profiles]
        # Created profiles list first in Speak with / Story (item 19);
        # the client auto-selects the remembered/first profile.
        return {"profiles": out, "folder": folder_store()["folder"],
                "clone_semantics": "profile = original sample; no preset "
                                   "voice is ever substituted"}

    @app.get("/api/voice-profiles/folder")
    def api_voice_profile_folder():
        data = folder_store()
        return {"folder": data["folder"], "assignments": data["assignments"]}

    class FolderAssignReq(BaseModel):
        profile_id: str
        folder_id: str = ""   # "" = No folder -> back to pinned folder

    @app.post("/api/voice-profiles/folder")
    def api_assign_voice_folder(req: FolderAssignReq):
        if not any(p.get("id") == req.profile_id for p in _load_profiles()):
            return err("Voice profile not found.", 404)
        folder_id = (req.folder_id or "").strip() or None
        if folder_id and folder_id != PINNED_VOICE_FOLDER_ID:
            folders = C("MEDIA_FOLDERS")
            if isinstance(folders, list):
                folder = next((f for f in folders
                               if f.get("id") == folder_id), None)
                if not folder:
                    return err("That folder no longer exists.", 404)
                if folder.get("kind") != "audio":
                    return err("A voice profile can only go in an Audio "
                               "folder.", 400)
        target = assign_profile_folder(req.profile_id, folder_id)
        return {"profile_id": req.profile_id, "folder_id": target}

    @app.post("/api/voice-profiles/{profile_id}/manage")
    def api_rename_profile_manage(profile_id: str, req: ProfileManageReq):
        name = (req.name or "").strip()
        if not name:
            return err("A profile name is required.")
        profiles = _load_profiles()
        prof = next((p for p in profiles if p.get("id") == profile_id), None)
        if not prof:
            return err("Voice profile not found.", 404)
        prof["name"] = name[:120]     # id and sample unchanged
        save_profiles_clone_semantics(profiles)
        return {"profile": public_profile(prof, profile_folder_id(profile_id))}

    @app.post("/api/voice-profiles/{profile_id}/update-sample")
    async def api_update_profile_sample(profile_id: str,
                                        file: UploadFile = File(...)):
        """Replace a profile's original sample by import; id is kept,
        so every dropdown/mapping pointing at it follows (item 18)."""
        profiles = _load_profiles()
        prof = next((p for p in profiles if p.get("id") == profile_id), None)
        if not prof:
            return err("Voice profile not found.", 404)
        got, problem = await read_import(file)
        if problem:
            return problem
        ext, data = got
        rel = f"{VOICE_SAMPLES_REL}/{profile_id}-{uuid.uuid4().hex[:6]}{ext}"
        dest = safe_path(rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(data)
        old = profile_sample(prof)
        prof.update({"sample_path": rel, "recording_path": rel,
                     "size": len(data), "source": "import"})
        save_profiles_clone_semantics(profiles)
        if old and old != rel and not any(
                profile_sample(p) == old for p in profiles
                if p.get("id") != profile_id):
            try:
                full = safe_path(old)
                if os.path.isfile(full):
                    os.remove(full)
            except Exception:
                pass
        _log("AUDIO", f"Voice profile sample updated: {prof.get('name')}")
        return {"profile": public_profile(prof, profile_folder_id(profile_id))}

    @app.post("/api/voice-profiles/{profile_id}/clone-profile")
    def api_clone_profile(profile_id: str, req: CloneProfileReq):
        """Clone a profile under a new name: the clone's original
        sample is the source's exact sample (shared file).  This is a
        profile copy for later ZipVoice cloning -- not a preset voice."""
        profiles = _load_profiles()
        source = next((p for p in profiles if p.get("id") == profile_id), None)
        if not source:
            return err("That voice profile no longer exists — pick another "
                       "one to clone.", 404)
        if not profile_sample(source):
            return err("That profile has no original sample to clone from. "
                       "Import or record a sample first; no default voice "
                       "will be substituted.", 400)
        name = (req.name or "").strip() or f"{source.get('name', 'Voice')} copy"
        profile = {"id": uuid.uuid4().hex[:10], "name": name[:120],
                   "sample_path": profile_sample(source),
                   "recording_path": profile_sample(source),
                   "language": source.get("language", "en-US"),
                   "duration_ms": source.get("duration_ms", 0),
                   "size": source.get("size", 0),
                   "created_at": now_iso(), "source": "clone",
                   "cloned_from": profile_id}
        profiles.append(profile)
        save_profiles_clone_semantics(profiles)
        folder_id = assign_profile_folder(profile["id"],
                                          PINNED_VOICE_FOLDER_ID)
        _log("AUDIO", f"Voice profile cloned: {name} (from "
                      f"{source.get('name')})")
        return {"profile": public_profile(profile, folder_id),
                "auto_selected": True}

    @app.delete("/api/voice/manage/{profile_id}")
    def api_delete_profile_manage(profile_id: str):
        profiles = _load_profiles()
        kept = [p for p in profiles if p.get("id") != profile_id]
        if len(kept) == len(profiles):
            return err("Voice profile not found.", 404)
        removed = next(p for p in profiles if p.get("id") == profile_id)
        save_profiles_clone_semantics(kept)
        unmapped = unmap_on_profile_delete(profile_id)  # item 15
        with lock:
            data = folder_store()
            data["assignments"].pop(profile_id, None)
            write_json(FOLDER_REL, data)
        sample = profile_sample(removed)
        if sample and not any(profile_sample(p) == sample for p in kept):
            try:
                full = safe_path(sample)
                if os.path.isfile(full):
                    os.remove(full)
            except Exception:
                pass
        _log("AUDIO", f"Voice profile deleted: {removed.get('name')}")
        return {"status": "deleted", "unmapped_profile_sheets": unmapped}

    # -- local model provisioning: ZipVoice + Maya1 (items 24-26) ------------

    def model_status(spec):
        cache = safe_path(spec["cache_rel"])
        files = []
        if os.path.isdir(cache):
            for root, _dirs, names in os.walk(cache):
                for n in names:
                    p = os.path.join(root, n)
                    files.append({"path": os.path.relpath(p, workspace),
                                  "size": os.path.getsize(p)})
        url = C(spec["url_env"]) or _clean_env(spec["url_env"])
        sha = C(spec["sha256_env"]) or _clean_env(spec["sha256_env"]) \
            or spec["pinned_sha256"]
        runner_key = ("zipvoice_runner" if "ZipVoice" in spec["name"]
                      else "maya1_runner")
        runner_ok = callable(C(runner_key))
        missing = ([] if files else ["model files in " + spec["cache_rel"]]) + \
            ([] if runner_ok else [runner_key.upper().replace("_RUNNER", "_RUNNER_CMD") + " runner command"])
        return {"name": spec["name"], "cache_rel": spec["cache_rel"],
                "cached": bool(files), "files": files,
                "runner_configured": runner_ok,
                "configured": bool(files and runner_ok),
                "missing": missing,
                "approx_size": spec.get("approx_size"),
                "download_url_configured": bool(url),
                "sha256": sha,
                "verified": bool(sha),
                "verification_note": (
                    "SHA-256 pinned; downloads are verified against it."
                    if sha else
                    "No pinned SHA-256 is recorded in the plan/memory for "
                    "this model, so a download would be UNVERIFIED. Set "
                    f"{spec['sha256_env']} to pin it."),
                "note": spec["note"]}

    def provision(spec, request):
        gate = owner_gate(request)
        if gate:
            return gate
        status = model_status(spec)
        if status["cached"]:
            return {"status": "already_cached", **status}
        url = C(spec["url_env"]) or _clean_env(spec["url_env"])
        if not url:
            return err(
                f"{spec['name']} is not cached and no pinned download URL "
                f"is configured (set {spec['url_env']}"
                + (f" and {spec['sha256_env']}" if not status["sha256"] else "")
                + "). Nothing was downloaded and no substitute voice "
                  "will be used.", 503, **status)
        if not url.lower().startswith("https://"):
            return err("Model download URL must be https://.", 400)
        if not status["sha256"]:
            return err(f"Set {spec['sha256_env']} before provisioning; "
                       "unverified model downloads are refused.", 503, **status)
        cache = safe_path(spec["cache_rel"])
        os.makedirs(cache, exist_ok=True)
        dest = os.path.join(cache, os.path.basename(
            urllib.request.urlparse(url).path) or "model.bin")
        tmp = dest + ".part"
        try:
            with urllib.request.urlopen(url, timeout=3600) as resp, \
                    open(tmp, "wb") as f:
                shutil.copyfileobj(resp, f, length=1024 * 1024)
        except Exception as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            return err(f"Model download failed plainly: {e}", 502)
        digest = hashlib.sha256()
        with open(tmp, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        actual = digest.hexdigest()
        if status["sha256"] and actual.lower() != status["sha256"].lower():
            os.remove(tmp)
            return err("Downloaded model failed SHA-256 verification and "
                       "was discarded.", 502, expected=status["sha256"],
                       actual=actual)
        os.replace(tmp, dest)
        _log("AUDIO", f"Provisioned {spec['name']} -> {dest} "
                      f"({'verified' if status['sha256'] else 'UNVERIFIED'})")
        return {"status": "provisioned", "sha256_actual": actual,
                **model_status(spec)}

    @app.get("/api/voice/zipvoice/status")
    def api_zipvoice_status():
        return model_status(ZIPVOICE)

    @app.post("/api/voice/zipvoice/provision")
    def api_zipvoice_provision(request: Request):
        return provision(ZIPVOICE, request)

    @app.get("/api/voice/maya1/status")
    def api_maya1_status():
        return {**model_status(MAYA1), "presets": MAYA1_PRESETS,
                "emotion_tags": MAYA1_EMOTION_TAGS,
                "can_clone_sample": False}

    @app.post("/api/voice/maya1/provision")
    def api_maya1_provision(request: Request):
        return provision(MAYA1, request)

    @app.post("/api/voice/clone-speak")
    def api_clone_speak(req: CloneSpeakReq):
        """Speak text by cloning the profile's exact original sample
        with full ZipVoice (items 24-25).  Several takes are scored;
        the kept take must verify word-for-word.  Fails plainly --
        never falls back to a default/preset voice."""
        text = (req.text or "").strip()
        if not text:
            return err("Text to speak is required.")
        prof = next((p for p in _load_profiles()
                     if p.get("id") == req.profile_id), None)
        if not prof:
            return err("Voice profile not found.", 404)
        if prof.get("kind") == "style" or prof.get("source") == "maya1-design":
            return err(f"'{prof.get('name')}' is a designed voice style — "
                       "it speaks via Maya1 from its description, not by "
                       "cloning a sample.", 400)
        sample = profile_sample(prof)
        if not sample:
            return err(f"Profile '{prof.get('name')}' has no original "
                       "sample, so it cannot be cloned. Import or record "
                       "a sample first; no default voice will be "
                       "substituted.", 400)
        try:
            sample_full = safe_path(sample)
        except ValueError:
            return err("The profile sample path is invalid.", 400)
        if not os.path.isfile(sample_full):
            return err(f"The original sample for '{prof.get('name')}' is "
                       f"missing on disk ({sample}); cloning cannot run "
                       "and no default voice will be substituted.", 400)
        locale = accent_locale(
            req, prof.get("language") or prof.get("locale") or "")
        if locale is None:
            return err("Invalid accent locale — use a locale such as "
                       "vi-VN, en-GB or en-US.", 400)
        status = model_status(ZIPVOICE)
        runner = C("zipvoice_runner")
        if not status["cached"] or not callable(runner):
            return err(
                "Full ZipVoice cloning is unavailable: "
                + ("model is not cached (provision it first). "
                   if not status["cached"] else "")
                + ("no zipvoice_runner is configured in ctx. "
                   if not callable(runner) else "")
                + "The profile was NOT spoken with a default/preset "
                  "voice instead.", 503, zipvoice=status)
        out_rel = f"data/audio/clone/{uuid.uuid4().hex[:12]}"
        out_dir = safe_path(out_rel)
        os.makedirs(out_dir, exist_ok=True)
        takes_wanted = max(1, min(int(req.takes or 3), 8))
        try:
            try:
                takes = runner(text, sample_full, out_dir, takes_wanted,
                               sample_text=prof.get("sample_text", ""),
                               language=locale) or []
            except TypeError:
                _log("AUDIO", "ZipVoice runner does not accept a "
                              f"language/accent ({locale}); cloning the "
                              "exact sample without target accent")
                takes = runner(text, sample_full, out_dir, takes_wanted) or []
        except Exception as e:
            return err(f"ZipVoice cloning failed plainly: {e}. No default "
                       "voice was substituted.", 502)
        scored = []
        for t in takes:
            if isinstance(t, dict) and t.get("path"):
                scored.append({**t, "score": score_take(t, text),
                               "transcript_exact": verify_transcript(
                                   text, t.get("transcript") or "")})
        usable = [t for t in scored if t["score"] >= 0
                  and t.get("transcript_exact")]
        if not usable:
            return err("No ZipVoice take verified word-for-word against "
                       "the requested text, so none was kept. Try again "
                       "or use a longer (10-30s) sample.", 422,
                       takes=scored)
        best = max(usable, key=lambda t: t["score"])
        _log("AUDIO", f"Cloned '{prof.get('name')}' with ZipVoice "
                      f"({len(scored)} takes, best score {best['score']:.3f}, "
                      f"{locale or 'profile'} accent)")
        _sid = record_audio_creation(
            req, text, best["path"],
            f"Clone of your sample · {prof.get('name')}",
            {"voice_profile_id": req.profile_id})
        return {"status": "ready", "session_id": _sid,
                "profile_id": req.profile_id,
                "profile_name": prof.get("name"), "text": text,
                "locale": locale, "accent_locale": locale,
                "audio_path": best["path"],
                "audio_url": f"/api/preview/{best['path']}",
                "takes": scored, "clone_source": sample}

    @app.post("/api/voice/maya1/speak")
    def api_maya1_speak(req: Maya1Req):
        """Maya1 expressive voice DESIGN from a description/preset +
        emotion tags (item 26).  It cannot clone a sample and never
        replaces a voice profile; fails plainly if not cached."""
        text = (req.text or "").strip()
        if not text:
            return err("Text to speak is required.")
        preset = next((p for p in MAYA1_PRESETS if p["id"] == req.preset),
                      None)
        if req.preset and not preset:
            return err(f"Unknown Maya1 preset '{req.preset}'.", 400)
        style = None
        if getattr(req, "profile_id", ""):
            style = next((p for p in _load_profiles()
                          if p.get("id") == req.profile_id), None)
            if not style:
                return err("Voice style not found.", 404)
            if not (style.get("kind") == "style"
                    or style.get("source") == "maya1-design"):
                return err("That profile is a clone profile — it speaks by "
                           "cloning its exact sample, not Maya1 design.", 400)
        description = (req.description or "").strip() or \
            (style or {}).get("description", "") or \
            (preset or {}).get("description", "")
        if not description:
            return err("Give a voice description or pick a Maya1 preset.")
        locale = accent_locale(
            req, (style or {}).get("language")
            or (style or {}).get("locale") or "")
        if locale is None:
            return err("Invalid accent locale — use a locale such as "
                       "vi-VN, en-GB or en-US.", 400)
        if locale:
            # Selected avatar country/language drives the designed
            # accent too; saved style description itself is unchanged.
            description = (
                f"{description.rstrip(' .')}. Speak with a natural "
                f"{locale} accent and pronunciation.")
        tags = [t for t in (req.emotion_tags or
                            (style or {}).get("emotion_tags") or [])
                if t in MAYA1_EMOTION_TAGS]
        status = model_status(MAYA1)
        runner = C("maya1_runner")
        if not status["cached"] or not callable(runner):
            return err(
                "Maya1 is unavailable: "
                + ("model is not cached (provision the Q4 GGUF + SNAC "
                   "first; ~2.3 GB). " if not status["cached"] else "")
                + ("no maya1_runner is configured in ctx. "
                   if not callable(runner) else "")
                + "No other voice was substituted, and Maya1 cannot "
                  "clone a profile sample.", 503, maya1=status,
                presets=MAYA1_PRESETS, emotion_tags=MAYA1_EMOTION_TAGS)
        out_rel = f"data/audio/maya1/{uuid.uuid4().hex[:12]}.wav"
        out_full = safe_path(out_rel)
        os.makedirs(os.path.dirname(out_full), exist_ok=True)
        try:
            result = runner(text, description, tags, out_full)
        except Exception as e:
            return err(f"Maya1 synthesis failed plainly: {e}.", 502)
        path = result.get("path", out_rel) if isinstance(result, dict) \
            else out_rel
        if not os.path.isfile(safe_path(path)):
            return err("Maya1 finished but produced no audio file.", 502)
        _sid = record_audio_creation(
            req, text, path,
            f"Voice style (Maya1){' · ' + style['name'] if style else ''}",
            {"voice_profile_id": (style or {}).get("id")})
        return {"status": "ready", "session_id": _sid, "text": text,
                "profile_id": (style or {}).get("id"),
                "profile_name": (style or {}).get("name", ""),
                "is_voice_style": bool(style),
                "locale": locale, "accent_locale": locale,
                "description": description, "preset": req.preset or None,
                "emotion_tags": tags, "audio_path": path,
                "audio_url": f"/api/preview/{path}",
                "can_clone_sample": False}


    @app.post("/api/voice-profiles/from-clip")
    def api_voice_profile_from_clip(req: ClipToProfileReq):
        """Save an EXISTING audio clip (e.g. a voice-style Maya1 clip)
        as a clone voice profile for selection.  The clip file itself
        becomes the profile's original sample (copied into the pinned
        Voice Profile folder store); no regeneration and no default
        voice substitution.  The originating style is kept."""
        audio_path = (req.audio_path or "").strip().replace("\\", "/")
        if not audio_path:
            return err("Pick an audio clip first.", 400)
        ext = os.path.splitext(audio_path)[1].lower()
        if ext not in (".mp3", ".wav", ".ogg", ".m4a", ".aac", ".flac",
                       ".opus", ".webm"):
            return err("That clip is not an audio file, so it cannot "
                       "become a voice profile sample.", 400)
        try:
            src_full = safe_path(audio_path)
        except ValueError:
            return err("That clip path is outside the workspace.", 400)
        if not os.path.isfile(src_full) or os.path.getsize(src_full) == 0:
            return err("That audio clip no longer exists (or is empty) "
                       "-- generate it again, then save it as a profile.",
                       404)
        profiles = _load_profiles()
        style = None
        if (req.style_id or "").strip():
            style = next((p for p in profiles
                          if p.get("id") == req.style_id.strip()), None)
            if not style:
                return err("Voice style not found.", 404)
        stem = os.path.splitext(os.path.basename(audio_path))[0]
        name = (req.name or "").strip() or (
            f"{style.get('name', 'Voice')} profile" if style else stem)
        new_id = uuid.uuid4().hex[:10]
        rel = f"{VOICE_SAMPLES_REL}/{new_id}{ext}"
        dest = safe_path(rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.realpath(src_full) != os.path.realpath(dest):
            shutil.copyfile(src_full, dest)
        profile = {
            "id": new_id, "name": name[:120], "kind": "clone",
            "source": "voice-style-clip" if style else "audio-clip",
            "converted_from_style_id": (style or {}).get("id"),
            "converted_from_style_name": (style or {}).get("name", ""),
            "style_description": (style or {}).get("description", ""),
            "description": (style or {}).get("description", ""),
            "sample_text": (req.sample_text or "")[:1000],
            "emotion_tags": (style or {}).get("emotion_tags", []),
            "sample_path": rel, "recording_path": rel,
            "source_clip_path": audio_path,
            "language": (style or {}).get("language", "en-US"),
            "duration_ms": 0, "size": os.path.getsize(dest),
            "created_at": now_iso(),
        }
        profiles.append(profile)
        save_profiles_clone_semantics(profiles)
        folder_id = assign_profile_folder(new_id, PINNED_VOICE_FOLDER_ID)
        _log("AUDIO", f"Audio clip '{audio_path}' saved as voice "
                      f"profile '{name}' ({new_id}) for selection"
                      + (f" from voice style '{style.get('name')}'"
                         if style else ""))
        return {"profile": public_profile(profile, folder_id),
                "style_id": (style or {}).get("id"),
                "kept_style": True, "auto_selected": True,
                "folder": folder_store()["folder"]}

    @app.post("/api/voice-profiles/{profile_id}/to-profile")
    def api_style_to_voice_profile(profile_id: str,
                                   req: StyleToProfileReq):
        """Turn a designed voice STYLE into a clone voice PROFILE.

        Maya1 speaks a sample from the style description; that audio is
        saved as the new profile's original sample, so later creations
        clone it with ZipVoice.  The original style is kept by default
        (keep_style); with keep_style=false it is removed only after the
        profile exists and sheet mappings move to the new profile.  If
        Maya1 is unavailable this fails plainly -- no default voice is
        substituted and no sample-less profile is created.
        """
        profiles = _load_profiles()
        style = next((p for p in profiles if p.get("id") == profile_id), None)
        if not style:
            return err("Voice style not found.", 404)
        if not (style.get("kind") == "style"
                or style.get("source") == "maya1-design"):
            return err("That is already a voice profile with a sample — "
                       "only a designed voice style can be turned into "
                       "a profile this way.", 400)
        description = (style.get("description") or "").strip()
        if not description:
            return err("This voice style has no description, so Maya1 "
                       "cannot generate its sample. Edit the description "
                       "first.", 400)
        name = (req.name or "").strip() or \
            f"{style.get('name', 'Voice')} profile"
        sample_text = (req.sample_text or "").strip() or (
            "Hello, this is my voice. I can speak clearly and naturally, "
            "ask a question, tell a story, and share good news with "
            "warmth and expression. The quick brown fox jumps over the "
            "lazy dog, and every word should sound like me.")
        if len(sample_text) < 20:
            return err("Give a longer sample sentence (at least 20 "
                       "characters) so the profile has enough voice to "
                       "clone; 10-30 seconds clones closer.", 400)
        tags = [t for t in (style.get("emotion_tags") or [])
                if t in MAYA1_EMOTION_TAGS]
        status = model_status(MAYA1)
        runner = C("maya1_runner")
        if not status["cached"] or not callable(runner):
            return err(
                "Maya1 is unavailable, so the style was NOT turned into "
                "a profile and no default voice was substituted: "
                + ("model is not cached (provision the Q4 GGUF + SNAC "
                   "first; ~2.3 GB). " if not status["cached"] else "")
                + ("no maya1_runner is configured in ctx. "
                   if not callable(runner) else ""),
                503, maya1=status)
        new_id = uuid.uuid4().hex[:10]
        rel = f"{VOICE_SAMPLES_REL}/{new_id}.wav"
        dest = safe_path(rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        try:
            result = runner(sample_text, description, tags, dest)
        except Exception as e:
            return err(f"Maya1 sample generation failed plainly: {e}. "
                       "No profile was created.", 502)
        path = result.get("path", rel) if isinstance(result, dict) else rel
        # Runner may report an absolute/workspace path; store workspace-rel.
        try:
            full = safe_path(path)
        except ValueError:
            full = path if os.path.isabs(path) else safe_path(rel)
            path = os.path.relpath(full, workspace).replace(os.sep, "/")
        if not os.path.isfile(full) or os.path.getsize(full) == 0:
            return err("Maya1 finished but produced no sample audio, so "
                       "no profile was created.", 502)
        profile = {
            "id": new_id, "name": name[:120], "kind": "clone",
            "source": "maya1-generated-sample",
            "converted_from_style_id": style.get("id"),
            "converted_from_style_name": style.get("name", ""),
            "style_description": description,
            "description": description,
            "sample_text": sample_text[:1000],
            "emotion_tags": tags,
            "sample_path": path, "recording_path": path,
            "language": style.get("language", "en-US"),
            "duration_ms": 0, "size": os.path.getsize(full),
            "created_at": now_iso(),
        }
        profiles.append(profile)
        kept_style = True
        if not req.keep_style:
            profiles = [p for p in profiles if p.get("id") != profile_id]
            kept_style = False
            # Sheet mappings follow the voice to the new profile.
            with lock:
                data = sheet_mappings()
                moved = [k for k, v in data.items() if v == profile_id]
                for k in moved:
                    data[k] = new_id
                if moved:
                    write_json(SHEET_REL, data)
                fdata = folder_store()
                fdata["assignments"].pop(profile_id, None)
                write_json(FOLDER_REL, fdata)
        save_profiles_clone_semantics(profiles)
        folder_id = assign_profile_folder(new_id, PINNED_VOICE_FOLDER_ID)
        _log("AUDIO", f"Voice style '{style.get('name')}' turned into "
                      f"voice profile '{name}' ({new_id}); original "
                      f"style {'kept' if kept_style else 'removed'}")
        return {"profile": public_profile(profile, folder_id),
                "style_id": profile_id, "kept_style": kept_style,
                "auto_selected": True,
                "folder": folder_store()["folder"]}

    def record_audio_creation(req, text, audio_path, label, extra=None):
        """Persist an Audio creation into its audio chat session."""
        record = C("record_media_session")
        if not callable(record):
            return getattr(req, "session_id", "") or ""
        try:
            return record("audio", getattr(req, "session_id", "") or "",
                          getattr(req, "folder_id", "") or "",
                          bool(getattr(req, "fresh_session", False)),
                          user_text=text,
                          assistant_text=f"🔊 {label}",
                          media_path=audio_path, extra=extra or {})
        except Exception as e:
            _log("AUDIO", f"Audio session record failed: {e}")
            return getattr(req, "session_id", "") or ""

    # -- Story mode (item 15 + 19) -------------------------------------------
    STORY_REL = "data/story_sessions.json"

    def story_store():
        data = read_json(STORY_REL, [])
        return data if isinstance(data, list) else []

    def save_story_store(rows):
        write_json(STORY_REL, rows)

    def norm_sources(req: StoryReq, previous=None):
        """Merge grouped + flat source fields; on follow-up, omitted
        sources are retained from the previous story (item 15)."""
        grouped = req.sources or {}
        def pick(name, flat):
            val = flat if flat else grouped.get(name)
            if not val and previous:
                val = previous.get(name)
            return val or []
        sources = {
            "reference_images": pick("reference_images",
                                     req.reference_images
                                     + list(req.uploaded_reference_images or [])),
            "profile_sheets": pick("profile_sheets",
                                   req.profile_sheets
                                   or list(req.profile_sheet_ids or [])),
            "video_clips": pick("video_clips",
                                req.video_clips
                                or list(req.video_clip_ids or [])),
            "projects": pick("projects",
                             req.projects
                             or list(req.video_project_ids or [])),
        }
        # Resolve picked ids to real paths server-side from the story
        # inventory (reference images, sheets, clips, projects).
        inv_fn = C("story_source_inventory")
        inv = inv_fn() if callable(inv_fn) else {}
        def by_key(rows):
            out = {}
            for r in rows or []:
                for k in (r.get("id"), r.get("path"), r.get("name")):
                    if k is not None:
                        out[str(k)] = r
            return out
        maps = {"reference_images": by_key(inv.get("reference_images")),
                "profile_sheets": by_key(inv.get("profile_sheets")),
                "video_clips": by_key(inv.get("video_clips")),
                "projects": by_key(inv.get("video_projects"))}
        def resolve(key, item):
            if isinstance(item, dict):
                hit = None
                for k in (item.get("id"), item.get("path")):
                    if k is not None and str(k) in maps[key]:
                        hit = maps[key][str(k)]
                        break
                return {**(hit or {}), **item,
                        "path": item.get("path") or (hit or {}).get("path"),
                        "id": item.get("id") or (hit or {}).get("id")}
            hit = maps[key].get(str(item))
            if hit:
                return dict(hit)
            return {"path": item, "name": os.path.basename(str(item))}
        for key in ("reference_images", "video_clips", "profile_sheets"):
            sources[key] = [resolve(key, s) for s in sources[key] if s]
        projects = []
        for item in sources["projects"]:
            if isinstance(item, dict):
                hit = maps["projects"].get(str(item.get("id"))) or {}
                projects.append({**hit, **item})
            else:
                hit = maps["projects"].get(str(item))
                projects.append(dict(hit) if hit
                                else {"id": str(item), "name": str(item)})
        sources["projects"] = projects
        return sources

    def resolve_story_voices(sources, voice_profile_id):
        """Narration voice = chosen profile (or None); each profile
        sheet keeps its own mapped audio profile (items 15/19)."""
        profiles = {p.get("id"): p for p in _load_profiles()}
        mappings = sheet_mappings()
        narration = None
        if voice_profile_id and (voice_profile_id.startswith("server:")
                                 or voice_profile_id in
                                 ("default", "aria", "helio", "maya1")):
            # Country/server voice pick: narration in that country
            # language voice (labelled, never a silent substitute).
            narration = {"profile_id": None, "voice_id": voice_profile_id,
                         "profile_name": voice_profile_id,
                         "clone_source": None}
        elif voice_profile_id:
            prof = profiles.get(voice_profile_id)
            if not prof:
                return None, err(
                    f"Voice profile '{voice_profile_id}' no longer exists "
                    "— pick another, or None. No default voice will be "
                    "substituted.", 404)
            narration = {"profile_id": voice_profile_id,
                         "profile_name": prof.get("name", ""),
                         "clone_source": profile_sample(prof)}
        characters = []
        for sheet in sources["profile_sheets"]:
            sheet_key = sheet.get("id") or sheet.get("path") or ""
            mapped = sheet.get("audio_profile_id") or \
                mappings.get(sheet_key) or None
            prof = profiles.get(mapped) if mapped else None
            characters.append({
                "sheet_id": sheet_key, "name": sheet.get("name", ""),
                "path": sheet.get("path"),
                "audio_profile_id": mapped if prof else None,
                "audio_profile_name": prof.get("name") if prof else None,
                "clone_source": profile_sample(prof) if prof else None,
            })
        return {"narration": narration, "characters": characters}, None

    def check_source_paths(sources):
        missing = []
        for key in ("reference_images", "profile_sheets", "video_clips"):
            for s in sources[key]:
                path = s.get("path")
                if not path:
                    continue
                try:
                    if not os.path.isfile(safe_path(path)):
                        missing.append(path)
                except ValueError:
                    missing.append(path)
        for proj in sources["projects"]:
            for clip in proj.get("clips") or []:
                path = clip.get("path") if isinstance(clip, dict) else clip
                if path:
                    try:
                        if not os.path.isfile(safe_path(path)):
                            missing.append(path)
                    except ValueError:
                        missing.append(path)
        return missing

    def fallback_scenes(prompt, sources, voices, count):
        """Structured scenes without an LLM key -- plainly labelled,
        built only from the user's prompt and picked sources."""
        beats = ["Opening", "Development", "Turning point", "Climax",
                 "Resolution", "Epilogue", "New beginning", "Finale"]
        cast = [c["name"] or c["sheet_id"] for c in voices["characters"]]
        refs = [s.get("name") or s.get("path")
                for s in sources["reference_images"]]
        clips = [s.get("name") or s.get("path")
                 for s in sources["video_clips"]]
        projects = [p.get("name") or p.get("id")
                    for p in sources["projects"]]
        narrator = (voices["narration"] or {}).get("profile_name")
        scenes = []
        for i in range(count):
            scenes.append({
                "scene": i + 1,
                "title": beats[i % len(beats)],
                "narration": (f"{prompt} — {beats[i % len(beats)].lower()} "
                              f"(scene {i + 1} of {count})."),
                "narration_voice": narrator,
                "characters": [
                    {"name": c["name"] or c["sheet_id"],
                     "voice_profile": c["audio_profile_name"]}
                    for c in voices["characters"]],
                "reference_images": refs,
                "video_clips": clips,
                "projects": projects,
            })
        return scenes

    @app.post("/api/story")
    def api_story(req: StoryReq):
        prompt = (req.prompt or req.message or "").strip()
        if not prompt:
            return err("Tell the story you want (prompt is required).")
        with lock:
            rows = story_store()
            previous = None
            if req.session_id:
                previous = next((r for r in rows
                                 if r.get("id") == req.session_id), None)
                # Unknown/stale id: start a new story session instead
                # of 404ing the follow-up (unified chat sessions).
            prev_sources = (previous or {}).get("sources")
            sources = norm_sources(req, prev_sources)
            voice_profile_id = (req.voice_profile_id or "").strip() or \
                (req.voice_id or "").strip() or \
                ((previous or {}).get("voice_profile_id") or "")
            missing = check_source_paths(sources)
            if missing:
                return err("These picked sources could not be found: "
                           + ", ".join(missing), 400, missing=missing)
            voices, problem = resolve_story_voices(sources, voice_profile_id)
            if problem:
                return problem
            count = int(req.scenes or 0) or STORY_LENGTHS.get(
                (req.length or "short").lower(), 3)
            count = max(1, min(count, 12))

            llm = C("llm_call")
            has_key = any(_clean_env(k) for k in
                          ("GEMINI_API_KEY", "OPENAI_API_KEY",
                           "ANTHROPIC_API_KEY"))
            scenes, generated_by, notice = None, "structured_fallback", None
            if callable(llm):
                try:
                    text = llm(
                        f"Write a {count}-scene story. Prompt: {prompt}\n"
                        f"Sources: {json.dumps(sources)}\n"
                        f"Voices: {json.dumps(voices)}\n"
                        "One scene per line, 'Scene N: ...'.")
                    lines = [ln.strip() for ln in str(text or "").splitlines()
                             if ln.strip()]
                    if lines:
                        scenes = [{"scene": i + 1, "title": f"Scene {i + 1}",
                                   "narration": ln,
                                   "narration_voice": (voices["narration"]
                                                       or {}).get("profile_name"),
                                   "characters": [
                                       {"name": c["name"] or c["sheet_id"],
                                        "voice_profile": c["audio_profile_name"]}
                                       for c in voices["characters"]]}
                                  for i, ln in enumerate(lines[:count])]
                        generated_by = "llm"
                except Exception as e:
                    # Provider error -> Console log only, never chat.
                    _fmt = C("format_provider_error")
                    _detail = _fmt(e) if callable(_fmt) else \
                        f"LLM story generation failed ({e})."
                    if isinstance(_detail, tuple):
                        _detail = _detail[1]
                    _log("ERROR", str(_detail))
                    notice = ("Structured fallback scenes are shown "
                              "instead; details are in the Console log.")
            if scenes is None:
                scenes = fallback_scenes(prompt, sources, voices, count)
                if not notice:
                    notice = ("No LLM key/callable is configured, so these "
                              "are structured fallback scenes built from "
                              "your prompt and picked sources — not "
                              "LLM-written prose."
                              if not has_key else
                              "No llm_call hook is configured in ctx, so "
                              "structured fallback scenes are shown.")
            # Unified session: the story lives in a mode=story chat
            # session (created on first submit, folder pending), so it
            # appears in the Story session/folder list.
            _resolve = C("resolve_media_session")
            _chat_sess = _resolve("story", req.session_id or "",
                                  req.folder_id or "",
                                  bool(req.fresh_session)) \
                if callable(_resolve) else None
            _session_id = (_chat_sess or {}).get("id") or \
                (previous or {}).get("id") or \
                f"story-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}"
            story = {
                "id": _session_id,
                "mode": "story",
                "title": prompt[:60],
                "prompt": prompt,
                "length": req.length, "scene_count": count,
                "sources": sources,
                "voice_profile_id": voice_profile_id or None,
                "voices": voices,
                "scenes": scenes,
                "generated_by": generated_by,
                "notice": notice,
                "text_only_notice": STORY_TEXT_ONLY_NOTICE,
                "created_at": (previous or {}).get("created_at", now_iso()),
                "updated_at": now_iso(),
                "follow_up_of": req.session_id or None,
            }
            rows = [r for r in rows if r.get("id") != story["id"]]
            rows.append(story)
            save_story_store(rows)
            _record = C("record_media_session")
            if callable(_record):
                _scene_text = "\n\n".join(
                    f"Scene {i + 1}" + (f" — {sc.get('title')}" if sc.get("title") else "")
                    + f"\n{sc.get('narration') or sc.get('text') or ''}"
                    for i, sc in enumerate(scenes))
                _record("story", story["id"], req.folder_id or "",
                        user_text=prompt,
                        assistant_text=_scene_text or "📖 Story created.",
                        extra={"story_scenes": scenes,
                               "voice_profile_id": voice_profile_id or None,
                               "story_sources": sources})
        # Pin a server-side restore point so a reset reopens Story here.
        pin_restore("story", "story", story["id"], "", prompt)
        _log("STORY", f"Story {story['id']}: {count} scenes "
                      f"({generated_by}), narration="
                      f"{(voices['narration'] or {}).get('profile_name')}")
        return {"story": story, "session_id": story["id"], "mode": "story",
                "scenes": scenes, "voices": voices,
                "notice": notice, "text_only_notice": STORY_TEXT_ONLY_NOTICE}

    @app.get("/api/story/sessions")
    def api_story_sessions():
        rows = sorted(story_store(), key=lambda r: r.get("updated_at", ""),
                      reverse=True)
        return {"sessions": [
            {"id": r["id"], "title": r.get("title", "Story"),
             "mode": "story", "voice_profile_id": r.get("voice_profile_id"),
             "scene_count": r.get("scene_count"),
             "updated_at": r.get("updated_at", "")} for r in rows]}

    # -- generation restore, server-side (items 20-21, 23) -------------------
    RESTORE_REL = "data/generation_restore.json"

    def pin_restore(kind, section, session_id, job_id, draft, detail=None):
        point = {"kind": kind, "section": section or kind,
                 "session_id": session_id or "", "job_id": job_id or "",
                 "draft": draft or "", "detail": detail or {},
                 "pinned_at": now_iso(),
                 "expires_at": (datetime.now() + timedelta(
                     seconds=RESTORE_TTL_SECONDS)).isoformat(timespec="seconds")}
        with lock:
            write_json(RESTORE_REL, point)
        return point

    def current_restore():
        point = read_json(RESTORE_REL, None)
        if not isinstance(point, dict) or not point.get("kind"):
            return None
        try:
            if datetime.fromisoformat(point["expires_at"]) < datetime.now():
                with lock:
                    write_json(RESTORE_REL, {})
                return None
        except Exception:
            pass
        return point

    @app.post("/api/generation-restore")
    def api_generation_restore_post(req: RestoreReq):
        action = (req.action or "pin").lower()
        if action == "clear":
            with lock:
                write_json(RESTORE_REL, {})
            return {"restore": None, "status": "cleared"}
        kind = (req.kind or "").lower()
        if kind not in RESTORE_KINDS:
            return err(f"kind must be one of: {', '.join(RESTORE_KINDS)}.")
        if action == "refresh":
            point = current_restore()
            if not point:
                return err("No generation restore point to refresh.", 404)
            point = pin_restore(point["kind"], req.section or point["section"],
                                req.session_id or point["session_id"],
                                req.job_id or point["job_id"],
                                req.draft or point["draft"],
                                req.detail or point["detail"])
            return {"restore": point, "status": "refreshed"}
        if action != "pin":
            return err("action must be pin, refresh, or clear.")
        point = pin_restore(kind, req.section, req.session_id, req.job_id,
                            req.draft, req.detail)
        _log("CHAT", f"Generation restore pinned: {kind} "
                     f"session={req.session_id or '-'}")
        return {"restore": point, "status": "pinned"}

    @app.get("/api/generation-restore")
    def api_generation_restore_get():
        return {"restore": current_restore()}

    @app.delete("/api/generation-restore")
    def api_generation_restore_delete():
        with lock:
            write_json(RESTORE_REL, {})
        return {"restore": None, "status": "cleared"}

    # -- auto-assigned sessions (item 14) -------------------------------------

    @app.post("/api/chat/auto-session")
    def api_auto_session(req: AutoSessionReq):
        """First message / opening a section auto-assigns a session for
        that category without clicking New chat.  Story uses the story
        store until CHAT_SESSION_MODES gains 'story' (see module note);
        other modes delegate to ctx create_chat_session when given
        (which reuses the mode's empty session instead of duplicating)."""
        mode = validate_session_mode(req.mode)
        if not mode:
            return err(f"Unknown chat mode '{req.mode}'. Modes: "
                       f"{', '.join(TWELFTH_SESSION_MODES)}.")
        if mode == "story" and not C("story_in_chat_sessions"):
            with lock:
                rows = story_store()
                empty = next((r for r in rows if not r.get("scenes")), None)
                if empty:
                    return {"session": {"id": empty["id"], "mode": "story",
                                        "title": "New chat"},
                            "auto_assigned": True, "reused_empty": True}
                row = {"id": f"story-{int(time.time() * 1000)}-"
                             f"{uuid.uuid4().hex[:6]}",
                       "mode": "story", "title": "New chat", "scenes": [],
                       "sources": {}, "voice_profile_id": None,
                       "created_at": now_iso(), "updated_at": now_iso()}
                rows.append(row)
                save_story_store(rows)
            return {"session": {"id": row["id"], "mode": "story",
                                "title": "New chat"},
                    "auto_assigned": True, "reused_empty": False}
        create = C("create_chat_session")
        if callable(create):
            try:
                sess = create(mode, req.folder_id or None)
            except TypeError:
                sess = create(mode)
            except ValueError as e:
                return err(str(e))
            return {"session": sess, "auto_assigned": True}
        return err("No create_chat_session callable in ctx, so a "
                   f"{mode} session cannot be auto-assigned here. Story "
                   "auto-assignment works standalone; other modes need "
                   "the integrator's session functions.", 503)

    # -- git_deployer_agent (item 13) -----------------------------------------
    DEPLOY_REL = "data/git_deployer_deployments.json"
    JOBS_REL = "data/git_deployer_jobs.json"
    jobs = {}          # job_id -> live dict (also persisted)
    processes = {}     # deployment_id -> Popen

    def deployments():
        data = read_json(DEPLOY_REL, [])
        return data if isinstance(data, list) else []

    def save_deployment(row):
        with lock:
            rows = [r for r in deployments() if r.get("id") != row["id"]]
            rows.append(row)
            write_json(DEPLOY_REL, rows)

    def save_job(job):
        with lock:
            rows = read_json(JOBS_REL, [])
            rows = [r for r in rows if r.get("id") != job["id"]] \
                if isinstance(rows, list) else []
            rows.append({k: v for k, v in job.items() if k != "_proc"})
            write_json(JOBS_REL, rows[-50:])

    def slugify(name, fallback="app"):
        slug = re.sub(r"[^A-Za-z0-9_-]+", "-", (name or "").strip()).strip("-")
        return slug[:60] or fallback

    def detect_framework(root):
        def has(*names):
            return any(os.path.isfile(os.path.join(root, n)) for n in names)
        files = set(os.listdir(root)) if os.path.isdir(root) else set()
        if has("docker-compose.yml", "docker-compose.yaml", "compose.yml",
               "compose.yaml", "Dockerfile"):
            framework = "docker"
        elif has("package.json"):
            framework = "node"
        elif any(f.lower().endswith(".ps1") for f in files) and not \
                has("main.py", "agent_web.py", "app.py", "requirements.txt"):
            framework = "powershell"
        elif has("main.py", "agent_web.py", "app.py", "requirements.txt",
                 "pyproject.toml", "setup.py"):
            framework = "python"
        elif has("index.html"):
            framework = "static"
        else:
            framework = "unknown"
        entry = next((n for n in ("main.py", "agent_web.py", "app.py",
                                  "index.html") if has(n)), None)
        ps1 = sorted(f for f in files if f.lower().endswith(".ps1"))
        return {"framework": framework, "entry": entry,
                "powershell_scripts": ps1,
                "has_requirements": has("requirements.txt"),
                "has_package_json": has("package.json"),
                "has_docker": framework == "docker",
                "readme": next((f for f in sorted(files)
                                if f.lower().startswith("readme")), None)}

    def extra_deps(root):
        found = {}
        for name in ("requirements.txt", "README.md", "readme.md",
                     "setup.py", "pyproject.toml", "package.json"):
            path = os.path.join(root, name)
            if not os.path.isfile(path):
                continue
            try:
                text = open(path, "r", encoding="utf-8",
                            errors="ignore").read().lower()
            except OSError:
                continue
            for hint, label in EXTRA_DEP_HINTS.items():
                if hint in text:
                    found[label] = True
        return sorted(found)

    def assess_dir(root, name):
        info = detect_framework(root)
        notes = []
        if info["framework"] == "docker" and not shutil.which("docker"):
            notes.append("Docker/compose detected but no Docker CLI is "
                         "available on this host, so it cannot be run here.")
        if info["framework"] == "powershell" and not shutil.which("pwsh"):
            notes.append("PowerShell scripts detected but pwsh is not "
                         "installed/provisioned on this host.")
        if info["framework"] == "node" and not shutil.which("node"):
            notes.append("Node app detected but node is not on PATH.")
        deps = extra_deps(root)
        if deps:
            notes.append("Extra system dependencies to provision: "
                         + "; ".join(deps) + ".")
        return {"name": name, "path": os.path.relpath(root, workspace),
                **info, "extra_dependencies": deps, "notes": notes,
                "file_count": sum(len(fs) for _r, _d, fs in os.walk(root))
                if os.path.isdir(root) else 0}

    def minimal_env(port=None):
        env = {"PATH": os.environ.get("PATH", ""), "HOME": "/tmp",
               "PYTHONUNBUFFERED": "1", "WORKSPACE_DIR": workspace}
        if port:
            env["PORT"] = str(port)
        return env  # no API keys / secrets inherited

    def free_port(preferred=0):
        import socket
        if preferred:
            return int(preferred)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def run_job(job, fn):
        def target():
            job.update({"status": "running", "started_at": now_iso()})
            save_job(job)
            try:
                fn(job)
                if job.get("status") == "running":
                    job["status"] = "done"
            except Exception as e:
                job.update({"status": "failed", "error": str(e)})
                _log("DEPLOY", f"Job {job['id']} failed: {e}")
            job["finished_at"] = now_iso()
            save_job(job)
        threading.Thread(target=target, daemon=True).start()
        return job

    def new_job(kind, name):
        job = {"id": uuid.uuid4().hex[:12], "kind": kind, "name": name,
               "status": "pending", "log": [], "error": None,
               "created_at": now_iso()}
        jobs[job["id"]] = job
        save_job(job)
        return job

    def job_log(job, line):
        job.setdefault("log", []).append(str(line)[-500:])
        job["log"] = job["log"][-100:]

    def clone_repo(job, repo_url, dest):
        if os.path.isdir(os.path.join(dest, ".git")):
            job_log(job, "Already cloned; pulling latest.")
            cmd = ["git", "-C", dest, "pull", "--ff-only"]
        else:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            cmd = ["git", "clone", "--depth", "1", repo_url, dest]
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=900, env=minimal_env())
        job_log(job, (proc.stdout + proc.stderr)[-2000:])
        if proc.returncode != 0:
            raise RuntimeError(f"git clone/pull failed (exit "
                               f"{proc.returncode}): "
                               f"{proc.stderr.strip()[-500:]}")

    def validate_repo_url(url):
        url = (url or "").strip()
        if not url:
            return None, "repo_url or local_path is required."
        if re.match(r"^(https?://|git@|ssh://git@)[^\s]+$", url):
            if "://" in url and "@" in url.split("://", 1)[1].split("/", 1)[0]:
                return None, ("Repo URL must not embed credentials; use a "
                              "public URL or SSH key auth.")
            return url, None
        return None, "repo_url must be an https:// or git@ SSH URL."

    def deploy_target(req: DeployerReq):
        """(name, root_abs, repo_url, error_response)"""
        if req.local_path:
            try:
                root = safe_path(req.local_path)
            except ValueError as e:
                return None, None, None, err(str(e))
            if not os.path.isdir(root):
                return None, None, None, err(
                    f"Local path '{req.local_path}' does not exist.", 404)
            name = slugify(req.name or os.path.basename(root.rstrip("/")))
            return name, root, "", None
        url, problem = validate_repo_url(req.repo_url)
        if problem:
            return None, None, None, err(problem)
        name = slugify(req.name or re.sub(
            r"\.git$", "", url.rstrip("/").rsplit("/", 1)[-1]
            .rsplit(":", 1)[-1]))
        root = safe_path(f"data/deployments/{name}/repo")
        return name, root, url, None

    @app.post("/api/git-deployer/assess")
    def api_deployer_assess(req: DeployerReq, request: Request):
        gate = owner_gate(request)
        if gate:
            return gate
        name, root, url, problem = deploy_target(req)
        if problem:
            return problem
        if url and not os.path.isdir(root):
            job = new_job("assess", name)
            def work(job):
                clone_repo(job, url, root)
                job["assessment"] = assess_dir(root, name)
            run_job(job, work)
            return {"status": "pending", "job_id": job["id"], "name": name,
                    "note": "Cloning in the background; poll "
                            f"/api/git-deployer/jobs/{job['id']}."}
        return {"status": "assessed", "assessment": assess_dir(root, name)}

    @app.post("/api/git-deployer/deploy")
    def api_deployer_deploy(req: DeployerReq, request: Request):
        gate = owner_gate(request)
        if gate:
            return gate
        name, root, url, problem = deploy_target(req)
        if problem:
            return problem
        deployment = {"id": name, "name": name, "repo_url": url or None,
                      "local_path": req.local_path or None,
                      "status": "pending", "port": None, "pid": None,
                      "framework": None, "error": None,
                      "created_at": now_iso(), "updated_at": now_iso()}
        save_deployment(deployment)
        job = new_job("deploy", name)

        def work(job):
            if url:
                clone_repo(job, url, root)
            assessment = assess_dir(root, name)
            job["assessment"] = assessment
            deployment.update({"framework": assessment["framework"],
                               "assessment": assessment,
                               "updated_at": now_iso()})
            save_deployment(deployment)
            framework = assessment["framework"]
            if framework == "docker":
                if not shutil.which("docker"):
                    raise RuntimeError(
                        "Docker app detected but Docker is unavailable on "
                        "this host (no docker CLI/daemon), so it cannot "
                        "be deployed here. Assessment is saved.")
                if not req.run:
                    deployment["status"] = "assessed"
                    save_deployment(deployment)
                    return
                proc = subprocess.run(
                    ["docker", "compose", "up", "-d", "--build"],
                    cwd=root, capture_output=True, text=True, timeout=900,
                    env=minimal_env())
                job_log(job, (proc.stdout + proc.stderr)[-2000:])
                if proc.returncode != 0:
                    raise RuntimeError("docker compose up failed: "
                                       + proc.stderr.strip()[-500:])
                deployment["status"] = "running"
                save_deployment(deployment)
                return
            if req.install and framework == "python" and \
                    assessment["has_requirements"]:
                venv = os.path.join(root, ".venv")
                py = os.path.join(venv, "bin", "python")
                if not os.path.isfile(py):
                    job_log(job, "Creating virtualenv…")
                    subprocess.run([shutil.which("python3") or "python3",
                                    "-m", "venv", venv], check=True,
                                   timeout=300, env=minimal_env())
                install_file, skipped = filter_requirements_file(
                    os.path.join(root, "requirements.txt"))
                if skipped:
                    job_log(job, f"Skipping Windows-only requirement(s) "
                                 f"on {sys.platform}: "
                                 + ", ".join(skipped))
                job_log(job, "Installing requirements.txt…")
                proc = subprocess.run(
                    [py, "-m", "pip", "install", "-r", install_file],
                    cwd=root, capture_output=True, text=True, timeout=900,
                    env=minimal_env())
                job_log(job, (proc.stdout + proc.stderr)[-2000:])
                if proc.returncode != 0:
                    raise RuntimeError("pip install failed: "
                                       + proc.stderr.strip()[-500:])
            if req.install and framework == "node" and shutil.which("npm"):
                job_log(job, "Running npm install…")
                proc = subprocess.run(["npm", "install"], cwd=root,
                                      capture_output=True, text=True,
                                      timeout=900, env=minimal_env())
                job_log(job, (proc.stdout + proc.stderr)[-2000:])
                if proc.returncode != 0:
                    raise RuntimeError("npm install failed: "
                                       + proc.stderr.strip()[-500:])
            if not req.run:
                deployment["status"] = "installed" if req.install \
                    else "assessed"
                deployment["updated_at"] = now_iso()
                save_deployment(deployment)
                return
            port = free_port(req.port)
            if framework == "python":
                venv_py = os.path.join(root, ".venv", "bin", "python")
                py = venv_py if os.path.isfile(venv_py) else \
                    (shutil.which("python3") or "python3")
                entry = assessment["entry"] or "main.py"
                if not os.path.isfile(os.path.join(root, entry)):
                    raise RuntimeError(f"No Python entry point ({entry}) "
                                       "found to run.")
                cmd = [py, entry]
            elif framework == "node":
                if not shutil.which("npm"):
                    raise RuntimeError("Node app but npm is not on PATH.")
                cmd = ["npm", "start"]
            elif framework == "powershell":
                if not shutil.which("pwsh"):
                    raise RuntimeError(
                        "PowerShell app but pwsh is not "
                        "installed/provisioned on this host.")
                cmd = ["pwsh", "-File", assessment["powershell_scripts"][0]]
            elif framework == "static":
                cmd = [shutil.which("python3") or "python3", "-m",
                       "http.server", str(port), "--bind", "127.0.0.1"]
            else:
                raise RuntimeError(
                    "Could not detect how to run this repo (no main.py / "
                    "package.json / Dockerfile / .ps1 / index.html). "
                    "Assessment is saved; nothing was run.")
            log_path = safe_path(f"data/deployments/{name}/run.log")
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            log_file = open(log_path, "ab")
            proc = subprocess.Popen(
                cmd, cwd=root, stdout=log_file, stderr=subprocess.STDOUT,
                env=minimal_env(port), start_new_session=True)
            processes[name] = proc
            job["_proc"] = proc
            time.sleep(1.0)
            alive = proc.poll() is None
            deployment.update({
                "status": "running" if alive else "failed",
                "port": port if framework in ("python", "node", "static")
                        else None,
                "pid": proc.pid, "command": cmd,
                "log_path": f"data/deployments/{name}/run.log",
                "error": None if alive else
                         f"Process exited immediately (code "
                         f"{proc.returncode}); see run.log.",
                "updated_at": now_iso()})
            save_deployment(deployment)
            job_log(job, f"Started {' '.join(cmd)} pid={proc.pid} "
                         f"port={port} alive={alive}")
            if not alive:
                raise RuntimeError(deployment["error"])
            _log("DEPLOY", f"{name} running pid={proc.pid} port={port}")

        run_job(job, work)
        return {"status": "pending", "job_id": job["id"],
                "deployment": deployment,
                "note": "Deploying in the background; poll "
                        f"/api/git-deployer/jobs/{job['id']}."}

    @app.get("/api/git-deployer/deployments")
    def api_deployer_deployments(request: Request):
        gate = owner_gate(request)
        if gate:
            return gate
        rows = deployments()
        for row in rows:  # honest liveness, not just a stored badge
            proc = processes.get(row.get("id"))
            if proc is not None:
                row["alive"] = proc.poll() is None
                if not row["alive"] and row.get("status") == "running":
                    row["status"] = "exited"
            else:
                row["alive"] = None
        return {"deployments": rows}

    @app.get("/api/git-deployer/jobs/{job_id}")
    def api_deployer_job(job_id: str, request: Request):
        gate = owner_gate(request)
        if gate:
            return gate
        job = jobs.get(job_id)
        if not job:
            rows = read_json(JOBS_REL, [])
            job = next((r for r in rows if r.get("id") == job_id), None) \
                if isinstance(rows, list) else None
        if not job:
            return err("Job not found.", 404)
        return {k: v for k, v in job.items() if k != "_proc"}

    @app.post("/api/git-deployer/jobs/{job_id}/cancel")
    def api_deployer_cancel(job_id: str, request: Request):
        gate = owner_gate(request)
        if gate:
            return gate
        job = jobs.get(job_id)
        if not job:
            return err("Job not found (only live jobs can be cancelled).",
                       404)
        proc = job.get("_proc") or processes.get(job.get("name"))
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), 15)
            except Exception:
                proc.terminate()
        job["status"] = "cancelled"
        save_job(job)
        return {"status": "cancelled", "job_id": job_id}

    _log("TWELFTH", "Voice/Story chunk registered (story, voice profiles, "
                    "clone/Maya1 status, restore, auto-session, deployer)")
    return {
        "validate_session_mode": validate_session_mode,
        "unmap_on_profile_delete": unmap_on_profile_delete,
        "assign_profile_folder": assign_profile_folder,
        "pin_restore": pin_restore,
        "current_restore": current_restore,
        "zipvoice_status": lambda: model_status(ZIPVOICE),
        "maya1_status": lambda: model_status(MAYA1),
        "verify_transcript": verify_transcript,
        "score_take": score_take,
    }
