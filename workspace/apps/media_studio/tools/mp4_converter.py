"""mp4_converter tool (Hoang, Dec 31): convert a workspace video to
an actual MP4 -- H.264 + yuv420p + AAC + faststart -- verified with
ffprobe/container checks so a renamed webm/image cannot pass.

Used by the YouTube upload path (explicit conversion step before
upload) and callable by Director/agents as a registered tool.
Original file is unchanged; output lands beside it as
<stem>-youtube.mp4 unless output_path is given.
"""
import json
import os
import shutil
import subprocess

VIDEO_EXTS = (".mp4", ".webm", ".mov", ".m4v", ".mkv", ".avi")


def _workspace():
    return os.path.abspath(os.environ.get("WORKSPACE_DIR") or os.getcwd())


def _resolve_inside(path):
    """Workspace-relative (or absolute-inside-workspace) path, or
    None when it escapes the workspace."""
    raw = str(path or "").strip()
    if not raw:
        return None
    ws = _workspace()
    full = os.path.abspath(raw if os.path.isabs(raw)
                           else os.path.join(ws, raw))
    if full != ws and not full.startswith(ws + os.sep):
        return None
    return full


def _rel(full):
    return os.path.relpath(full, _workspace()).replace(os.sep, "/")


def _probe(full):
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,pix_fmt", "-of", "json", full],
            capture_output=True, text=True, timeout=30)
        streams = json.loads(r.stdout or "{}").get("streams") or []
    except Exception:
        streams = []
    return {
        "video": next((s.get("codec_name") for s in streams
                       if s.get("codec_type") == "video"), None),
        "pix_fmt": next((s.get("pix_fmt") for s in streams
                         if s.get("codec_type") == "video"), None),
        "audio": next((s.get("codec_name") for s in streams
                       if s.get("codec_type") == "audio"), None),
    }


def _is_actual_mp4(full):
    if not full.lower().endswith(".mp4"):
        return False
    codecs = _probe(full)
    if codecs["video"] != "h264" or codecs["pix_fmt"] != "yuv420p" \
            or codecs["audio"] not in (None, "aac"):
        return False
    try:
        with open(full, "rb") as f:
            head = f.read(2_000_000)
        moov, mdat = head.find(b"moov"), head.find(b"mdat")
        return moov != -1 and (mdat == -1 or moov < mdat)
    except OSError:
        return False


def run(path="", output_path="", **_kwargs):
    """Convert `path` (workspace video) to an actual MP4.

    Returns {ok, path, name, size, codecs, source} or
    {ok: False, error}. Input must exist inside the workspace and
    be a video file; output must stay inside the workspace and end
    .mp4. A fresh verified output is reused."""
    src = _resolve_inside(path)
    if not src or not os.path.isfile(src):
        return {"ok": False,
                "error": f"Input video not found in workspace: {path}"}
    if not src.lower().endswith(VIDEO_EXTS):
        return {"ok": False,
                "error": "Input must be a video file "
                         f"({', '.join(VIDEO_EXTS)}); got "
                         f"{os.path.basename(src)} -- a preview image "
                         "is not a video."}
    if output_path:
        dest = _resolve_inside(output_path)
        if not dest or not dest.lower().endswith(".mp4"):
            return {"ok": False,
                    "error": "output_path must be a .mp4 path inside "
                             "the workspace."}
    else:
        dest = os.path.splitext(src)[0] + "-youtube.mp4"
    if os.path.abspath(dest) == os.path.abspath(src):
        return {"ok": False,
                "error": "Output would overwrite the original; "
                         "choose a different output_path."}
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return {"ok": False,
                "error": "ffmpeg/ffprobe is not available on this "
                         "server, so the MP4 conversion cannot run."}
    if os.path.isfile(dest) and _is_actual_mp4(dest) and \
            os.path.getmtime(dest) >= os.path.getmtime(src):
        return {"ok": True, "path": _rel(dest),
                "name": os.path.basename(dest),
                "size": os.path.getsize(dest),
                "codecs": _probe(dest), "source": _rel(src),
                "reused": True}
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    # veryfast preset: default medium on a Docker CPU left
    # Hoang watching "conversion started" with no file for
    # minutes on a short clip. Even dimensions for yuv420p,
    # silent AAC when the draft has no audio track.
    has_audio = _probe(src).get("audio") is not None
    cmd = ["ffmpeg", "-y", "-i", src]
    if not has_audio:
        cmd += ["-f", "lavfi", "-i",
                "anullsrc=channel_layout=stereo:sample_rate=44100"]
    cmd += ["-map", "0:v:0",
            "-map", "0:a:0" if has_audio else "1:a:0",
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v", "libx264", "-preset", "veryfast",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest",
            "-movflags", "+faststart", dest]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=600)
    except Exception as e:
        return {"ok": False, "error": f"MP4 conversion failed: {e}"}
    if r.returncode != 0 or not _is_actual_mp4(dest):
        return {"ok": False,
                "error": "MP4 conversion did not produce a verified "
                         "actual MP4 (H.264/yuv420p/AAC/faststart): "
                         + (r.stderr or "")[-300:]}
    return {"ok": True, "path": _rel(dest),
            "name": os.path.basename(dest),
            "size": os.path.getsize(dest),
            "codecs": _probe(dest), "source": _rel(src),
            "reused": False}
