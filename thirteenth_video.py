"""Thirteenth batch: character-sheet video, subject-aware dialogue
attribution, actual-video clone+mux planning, agent/tool pruning.

Preview behaviour ported 2026-12-18 (items 1-9 of the thirteenth-batch
inventory): up to 6 Image Profiles / Character Sheets per video, each
sheet's mapped voice profile auto-included (no Character voice picker
when a sheet voice exists, sheet voice wins server-side), dialogue
attributed subject-aware so a listener is never credited with another
character's line, speech-bubble/caption dialogue recognised, actual
video = voiceless visuals + audible scene sound with each line cloned
locally from that character's original sample and mixed over the scene
audio (verified audible, silent only when there is no dialogue, never a
default-voice substitute), word-timed lip sync with the speaker
identified visually and every other mouth closed, reference-feature
fidelity locked (e.g. a car's dual cockpits / windshield), prompt
continue refinement, and the pruned agent/tool registry (Media Studio
does image/video/audio/story; Director must not rebuild media agents).
"""
import json
import os
import re
import subprocess

REMOVED_AGENT_IDS = {
    "text_to_image_agent", "text_to_video_agent", "text_to_speech_agent",
    "tts", "voice_profile_agent", "voice_recorder_agent", "voice_profile",
}
REMOVED_TOOL_NAMES = {
    "text_to_image", "text_to_video", "text_to_speech",
    "voice_profile", "voice_profile_manager",
}
KEPT_AGENT_IDS = [
    "default", "director", "analyst", "coder", "reporter",
    "internet_access_agent", "git_deployer_agent", "ancestry_helper",
]
MAX_CHARACTER_SHEETS = 6

DIRECTOR_MEDIA_GUARD = (
    "Media Studio already handles image/video/audio/story creation and "
    "voice-profile creation/cloning. Do NOT create text-to-image, "
    "text-to-video, text-to-speech, voice-profile or voice-recorder "
    "agents or tools; they were removed 2026-12-18 as unneeded. Build "
    "only capability bundles Media Studio/Chat/Files/Apps do not cover."
)


def agent_label(agent_id):
    if agent_id == "git_deployer_agent":
        return "⚙ executes for real"
    if agent_id == "director":
        return "🧭 chat agent + research/fix loop"
    return "Chat auto-routed persona"


def tool_label(name):
    return "⚙ executes for real" if name == "git_deployer" \
        else "catalogue only"


def director_goal_blocked(goal):
    """Deterministic guard: refuse goals asking to rebuild removed media
    agents/tools. Returns a plain reason or None."""
    g = (goal or "").lower()
    media = ("text-to-image", "text to image", "text-to-video",
             "text to video", "text-to-speech", "text to speech",
             "voice profile agent", "voice recorder")
    if any(m in g for m in media) and ("agent" in g or "tool" in g):
        return ("That capability lives in Media Studio now; the Director "
                "does not rebuild removed media agents/tools.")
    return None


# ---------------------------------------------------------------------------
# Subject-aware dialogue attribution
# ---------------------------------------------------------------------------
_SPEECH_VERBS = (
    "says|said|saying|asks|asked|asking|replies|replied|replying|"
    "whispers|whispered|shouts|shouted|exclaims|exclaimed|calls|called|"
    "answers|answered|tells|told|adds|added|laughs|laughed"
)
_QUOTE_RE = re.compile(r'["“]([^"”]{1,300})["”]')


def _name_variants(characters):
    """characters: [{name, voice_name, ...}] -> [(variant_lower, index)]"""
    out = []
    for i, c in enumerate(characters):
        for key in ("voice_name", "name", "label"):
            v = (c.get(key) or "").strip()
            if v:
                out.append((v.lower(), i))
                first = v.split()[0].strip(" -").lower()
                if len(first) > 2:
                    out.append((first, i))
        out.append((f"character {i + 1}", i))
    # longest variants first so "Dudu - male" beats "Dudu"
    return sorted(set(out), key=lambda x: -len(x[0]))


def attribute_dialogue(text, characters):
    """Return [{speaker_index|None, line}] for every quoted line.

    Subject-aware: labels (Dudu: "..."), speech-verb clause subject
    ("Bubu turned slightly toward Dudu ... saying "..."" credits Bubu,
    never the listener Dudu), "who says", trailing attribution
    ('"..." says Bubu'), and speech-bubble/caption lines. Unattributed
    lines get speaker_index None (single-voice path decides).
    """
    if not text or not characters:
        return [{"speaker_index": None, "line": m.group(1).strip()}
                for m in _QUOTE_RE.finditer(text or "")]
    variants = _name_variants(characters)
    results = []
    for m in _QUOTE_RE.finditer(text):
        line = m.group(1).strip()
        before = text[max(0, m.start() - 220):m.start()]
        after = text[m.end():m.end() + 90]
        speaker = None
        # 1. Explicit label immediately before: Name: "..."
        lab = re.search(r"([A-Za-z][\w -]{0,40}):\s*(?:speech bubble|caption)?\s*$",
                        before, re.I)
        if lab:
            cand = lab.group(1).strip().lower()
            for var, idx in variants:
                if cand == var or cand.endswith(var):
                    speaker = idx
                    break
        # 2. Trailing attribution: "..." says Bubu / Bubu says after quote
        if speaker is None:
            trail = re.match(rf"\s*,?\s*(?:{_SPEECH_VERBS})\s+([A-Za-z][\w -]{{0,40}})",
                             after, re.I)
            if trail:
                cand = trail.group(1).strip().lower()
                for var, idx in variants:
                    if cand.startswith(var):
                        speaker = idx
                        break
        # 3. Speech-verb clause subject before the quote: the subject is
        # the character name that starts the clause containing the verb,
        # not the nearest name (which may be the listener/object).
        if speaker is None:
            clause = re.split(r"[.!?\n]", before)[-1]
            verb = re.search(rf"\b(?:{_SPEECH_VERBS})\b", clause, re.I)
            if verb:
                head = clause[:verb.start()].lower()
                # subject = earliest character name in the clause head
                best = None
                for var, idx in variants:
                    pos = head.find(var)
                    if pos >= 0 and (best is None or pos < best[0]):
                        best = (pos, idx)
                if best is not None:
                    speaker = best[1]
            # "who says" relative clause
            if speaker is None:
                who = re.search(r"([A-Za-z][\w -]{0,40}?),?\s+who\s+(?:says|said|asks|asked)\s*$",
                                before, re.I)
                if who:
                    cand = who.group(1).strip().lower()
                    for var, idx in variants:
                        if cand.endswith(var):
                            speaker = idx
                            break
        results.append({"speaker_index": speaker, "line": line})
    return results


def extract_dialogue_lines(prompt, characters):
    """Dialogue incl. speech-bubble/caption phrasing without quotes."""
    lines = attribute_dialogue(prompt or "", characters)
    if lines:
        return lines
    m = re.search(r"(?:speech bubble|caption|dialogue|says?|saying)\s*[:\-]?\s*"
                  r"([A-Za-z0-9 ,.!?']{2,120})", prompt or "", re.I)
    if m and characters:
        return [{"speaker_index": 0, "line": m.group(1).strip(" .") + "."}]
    return []


# ---------------------------------------------------------------------------
# Character sheets
# ---------------------------------------------------------------------------
def load_character_sheets(workspace_dir):
    """Finished profile sheets from the preview export / sheet registry."""
    sheets = []
    for rel in ("data/preview_export.json", "data/character_sheets.json"):
        p = os.path.join(workspace_dir, rel)
        if not os.path.isfile(p):
            continue
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        raw = data.get("character_sheets") or data.get("profile_sheets") or []
        for s in raw:
            if isinstance(s, dict) and (s.get("id") is not None or s.get("path")):
                sheets.append(s)
        if sheets:
            break
    return sheets


def validate_sheet_selection(sheet_ids, sheets, media_mode):
    """Returns (selected_sheets, error_or_None). Sheet voice wins."""
    ids = [str(x) for x in (sheet_ids or []) if str(x).strip()]
    if not ids:
        return [], None
    if media_mode != "video":
        return [], ("Image Profile / Character Sheet references are for "
                    "Video Creation (Media Studio → Video), not "
                    f"{media_mode or 'this mode'}.")
    if len(ids) > MAX_CHARACTER_SHEETS:
        return [], (f"At most {MAX_CHARACTER_SHEETS} Image Profiles / "
                    "Character Sheets per video.")
    by_key = {}
    for s in sheets:
        for k in (s.get("id"), s.get("path"), s.get("name")):
            if k is not None:
                by_key[str(k)] = s
    selected = []
    for sid in ids:
        s = by_key.get(sid)
        if s is None:
            return [], f"Character sheet '{sid}' is not in the profile folder (Files → Images) — move it into that folder or pick another sheet."
        selected.append(s)
    return selected, None


def sheet_direction(selected, dialogue, lip_sync=True):
    """Generation direction: one character per sheet in a single scene,
    speaker identified visually, other mouths closed, features locked."""
    parts = []
    for i, s in enumerate(selected):
        name = s.get("voice_name") or s.get("name") or f"character {i + 1}"
        attrs = s.get("attributes") or s.get("profile_attrs") or ""
        parts.append(
            f"Character {i + 1} ({name}) comes from the attached profile "
            f"sheet: show that one character in a single scene, never the "
            f"four sheet views. {attrs}")
    parts.append(
        "Match every attached reference exactly, all features locked "
        "(for a car: dual cockpits, windshield, body, wheels and trim — "
        "never a generic substitute).")
    parts.append(
        "FACE IDENTITY: each character's face matches their sheet front "
        "view exactly — species, head/face shape, fur/skin colour and "
        "pattern, markings/stripes in the same places, eye colour/size/"
        "shape/spacing, nose/muzzle shape and colour, mouth, cheeks, "
        "ears — same face at every angle, especially revealed turning "
        "to camera or ending front-facing; never invent/redesign/swap/"
        "average a face. SIGNATURE HEADWEAR: beanie/hat copied exactly "
        "from the sheet (design, colour, full head coverage, ears/"
        "features on the headwear, position), never shrunk/dropped/"
        "swapped; headwear animal features stay on the headwear, never "
        "merge into the character's own face. LIP-SYNC TIMING: speaker "
        "faces camera before their first word (turn early from rear/"
        "overhead), stays facing camera until final word ends, mouth "
        "opens/closes/reshapes word by word; nobody mouths before first "
        "word, in gaps, or after final word; non-speakers closed.")
    for d in dialogue or []:
        idx = d.get("speaker_index")
        if idx is not None and 0 <= idx < len(selected):
            name = (selected[idx].get("voice_name")
                    or selected[idx].get("name") or f"character {idx + 1}")
            parts.append(
                f'Only character {idx + 1} ({name}) speaks "{d["line"]}"'
                + (" with word-timed lip sync to the cloned voice;"
                   if lip_sync else ";")
                + " every other character's mouth stays closed.")
    parts.append(
        "Visuals carry no spoken voice and no invented dialogue; audible "
        "scene sound only (engine/road/wind/ambience). Each line is "
        "cloned locally from that character's original voice sample and "
        "mixed over the scene audio.")
    return " ".join(parts)


def is_refinement_prompt(text):
    """Natural continue-refinement phrasing counts as refinement."""
    t = (text or "").lower()
    cues = ("refine", "better lip sync", "lip sync", "must match",
            "keep the", "same character", "same car", "fix the",
            "change the", "make it", "instead", "again with")
    return any(c in t for c in cues)


# ---------------------------------------------------------------------------
# Actual-video clone + mux helpers (ffmpeg; verified audible)
# ---------------------------------------------------------------------------
def probe_max_volume_db(path):
    try:
        r = subprocess.run(
            ["ffmpeg", "-i", path, "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True, text=True, timeout=120)
        m = re.search(r"max_volume:\s*(-?[\d.]+) dB", r.stderr or "")
        return float(m.group(1)) if m else None
    except Exception:
        return None


def mix_voice_over_scene(video_path, voice_paths, out_path):
    """Mix cloned voice track(s) over the video's scene audio (ambient
    ducked under voice). No voice tracks -> silent track only when the
    clip truly has no dialogue (caller decides). Returns (ok, reason);
    final file is verified audible before success."""
    inputs = ["-i", video_path]
    for v in voice_paths:
        inputs += ["-i", v]
    if voice_paths:
        n = len(voice_paths)
        voice_mix = "".join(f"[{i + 1}:a]" for i in range(n))
        filt = (f"[0:a]volume=0.35[scene];"
                f"{voice_mix}amix=inputs={n}:duration=longest[voice];"
                f"[scene][voice]amix=inputs=2:duration=first:dropout_transition=0[a]")
        cmd = ["ffmpeg", "-y", *inputs, "-filter_complex", filt,
               "-map", "0:v", "-map", "[a]", "-c:v", "copy",
               "-c:a", "aac", "-shortest", out_path]
    else:
        cmd = ["ffmpeg", "-y", "-i", video_path, "-f", "lavfi",
               "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
               "-map", "0:v", "-map", "1:a", "-c:v", "copy",
               "-c:a", "aac", "-shortest", out_path]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if r.returncode != 0 or not os.path.isfile(out_path):
        return False, (r.stderr or "ffmpeg mix failed")[-500:]
    if voice_paths:
        vol = probe_max_volume_db(out_path)
        if vol is None or vol <= -50:
            return False, f"Final video verified silent (max_volume={vol} dB); not saved as ready."
    return True, "audible"


def register_thirteenth(app, ctx):
    from fastapi.responses import JSONResponse
    from pydantic import BaseModel

    workspace_dir = ctx["WORKSPACE_DIR"]
    log = ctx.get("log_console") or (lambda *a: None)

    class AttributeReq(BaseModel):
        text: str = ""
        characters: list = []

    class RegenReq(BaseModel):
        preview_path: str = ""
        message_id: int = 0
        prompt: str = ""

    @app.get("/api/video/character-sheets")
    def api_character_sheets():
        # Merged: registry + locally created sheets + saved audio
        # mappings (default None), so a just-created sheet is pickable.
        merged = ctx.get("merged_character_sheets")
        sheets = merged() if callable(merged) else load_character_sheets(workspace_dir)
        return {"character_sheets": sheets, "max": MAX_CHARACTER_SHEETS,
                "note": "A sheet's mapped voice profile is included "
                        "automatically; no Character voice selection is "
                        "needed when a sheet voice exists."}

    @app.post("/api/video/attribute-dialogue")
    def api_attribute_dialogue(req: AttributeReq):
        return {"dialogue": extract_dialogue_lines(req.text, req.characters)}

    @app.post("/api/videos/regenerate-audio-voice")
    def api_regenerate_audio_voice(req: RegenReq):
        """Redo a ready/silent clip from the same preview frame with
        scene audio + cloned voice. Delegates to the actual-video job
        when the host app provides it; otherwise reports plainly."""
        starter = ctx.get("start_actual_video")
        if starter is None:
            return JSONResponse(
                {"error": "Actual-video regeneration is not wired in this "
                          "server build; use Retry actual video."},
                status_code=501)
        result = starter(req.preview_path, req.prompt, regenerate=True)
        log("VIDEO", f"Regenerate with audio + voice: {req.preview_path}")
        return result

    return True
