"""mp4_converter tool (Hoang, Dec 31): convert a workspace video to
an actual MP4 -- H.264 + yuv420p + AAC + faststart -- verified with
ffprobe/container checks so a renamed webm/image cannot pass.

Used by the YouTube upload path (explicit conversion step before
upload) and callable by Director/agents as a registered tool.
Original file is unchanged; output lands beside it as
<stem>-youtube.mp4 unless output_path is given.

Failure contract (Hoang hit a generic "Something went wrong" with
no cause): every failure returns the exact cause -- missing
ffmpeg/ffprobe by name, source file/codecs/dimensions, ffmpeg exit
code and stderr tail, timeout, unwritable output folder, or which
verification check the output failed. Never a generic message.
Conversion writes a temp file and atomically replaces the output
only after verification, so a failed/timed-out run leaves no
partial file masquerading as converted.
"""
import json
import os
import shutil
import signal
import subprocess
import time

VIDEO_EXTS = (".mp4", ".webm", ".mov", ".m4v", ".mkv", ".avi")
TIMEOUT_SEC = 600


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


def _tail(text, limit=1200):
    """Last meaningful stderr lines -- with -v error these are the
    cause, not encoder statistics."""
    lines = [ln.rstrip() for ln in str(text or "").splitlines()
             if ln.strip()]
    return "\n".join(lines)[-limit:]


def _probe(full):
    """ffprobe facts + its own failure, never swallowed."""
    info = {"video": None, "pix_fmt": None, "audio": None,
            "width": None, "height": None, "duration": None,
            "format": None, "probe_error": None}
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,pix_fmt,width,height",
             "-show_entries", "format=format_name,duration",
             "-of", "json", full],
            capture_output=True, text=True, timeout=30)
    except Exception as e:
        info["probe_error"] = f"ffprobe could not run: {e}"
        return info
    if r.returncode != 0:
        info["probe_error"] = (
            f"ffprobe exit {r.returncode}: "
            + (_tail(r.stderr, 400) or "no stderr"))
        return info
    try:
        data = json.loads(r.stdout or "{}")
    except Exception as e:
        info["probe_error"] = f"ffprobe output unreadable: {e}"
        return info
    streams = data.get("streams") or []
    v = next((s for s in streams
              if s.get("codec_type") == "video"), {})
    a = next((s for s in streams
              if s.get("codec_type") == "audio"), {})
    fmt = data.get("format") or {}
    info.update(video=v.get("codec_name"), pix_fmt=v.get("pix_fmt"),
                audio=a.get("codec_name"), width=v.get("width"),
                height=v.get("height"), format=fmt.get("format_name"))
    try:
        info["duration"] = round(float(fmt.get("duration")), 2)
    except (TypeError, ValueError):
        pass
    return info


def _source_facts(src, probe):
    try:
        size = os.path.getsize(src)
    except OSError:
        size = None
    return {"name": os.path.basename(src), "path": _rel(src),
            "size": size, "video_codec": probe.get("video"),
            "audio_codec": probe.get("audio"),
            "pix_fmt": probe.get("pix_fmt"),
            "width": probe.get("width"),
            "height": probe.get("height"),
            "duration": probe.get("duration"),
            "format": probe.get("format")}


def _verify_reasons(full):
    """Why `full` is not an actual MP4; [] means verified."""
    reasons = []
    if not os.path.isfile(full):
        return ["output file does not exist"]
    if os.path.getsize(full) == 0:
        return ["output file is empty (0 bytes)"]
    if not full.lower().endswith(".mp4"):
        reasons.append("output name does not end .mp4")
    codecs = _probe(full)
    if codecs.get("probe_error"):
        reasons.append(codecs["probe_error"])
    if codecs["video"] != "h264":
        reasons.append(
            f"video codec is {codecs['video']!r}, not h264")
    if codecs.get("pix_fmt") != "yuv420p":
        reasons.append(
            f"pixel format is {codecs.get('pix_fmt')!r}, "
            "not yuv420p")
    if codecs["audio"] not in (None, "aac"):
        reasons.append(
            f"audio codec is {codecs['audio']!r}, not aac")
    try:
        with open(full, "rb") as f:
            head = f.read(2_000_000)
        moov, mdat = head.find(b"moov"), head.find(b"mdat")
        if moov == -1:
            reasons.append("no moov atom (not a finished MP4)")
        elif mdat != -1 and moov > mdat:
            reasons.append("moov after mdat (not faststart)")
    except OSError as e:
        reasons.append(f"output unreadable: {e}")
    return reasons


def _is_actual_mp4(full):
    return not _verify_reasons(full)


def _fail(error, source=None, exit_code=None, stderr_tail="",
          **extra):
    out = {"ok": False, "error": error}
    if source is not None:
        out["source"] = source
    if exit_code is not None:
        out["exit_code"] = exit_code
    if stderr_tail:
        out["stderr_tail"] = stderr_tail
    out.update(extra)
    return out


def _run_ffmpeg(cmd, timeout):
    """Run ffmpeg in its own session; on timeout kill the whole
    group so no encoder keeps writing the temp file."""
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True)
    try:
        _out, err = proc.communicate(timeout=timeout)
        return proc.returncode, err or "", False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            proc.kill()
        try:
            _out, err = proc.communicate(timeout=10)
        except Exception:
            err = ""
        return None, err or "", True


def run(path="", output_path="", timeout_sec=None, **_kwargs):
    """Convert `path` (workspace video) to an actual MP4.

    Returns {ok, path, name, size, codecs, source} or
    {ok: False, error, source, exit_code?, stderr_tail?} with the
    exact cause. Input must exist inside the workspace and be a
    video file; output must stay inside the workspace and end
    .mp4. A fresh verified output is reused."""
    try:
        timeout = max(5, min(int(timeout_sec or TIMEOUT_SEC), 1800))
    except (TypeError, ValueError):
        timeout = TIMEOUT_SEC
    src = _resolve_inside(path)
    if not src:
        return _fail(
            f"Input path {path!r} is empty or outside the "
            "workspace, so there is nothing to convert.")
    if not os.path.isfile(src):
        return _fail(
            f"Input video not found: {_rel(src)} does not exist "
            "in the workspace (it may have been deleted or the "
            "actual video was never generated).")
    if not src.lower().endswith(VIDEO_EXTS):
        return _fail(
            "Input must be a video file "
            f"({', '.join(VIDEO_EXTS)}); got "
            f"{os.path.basename(src)} -- a preview image "
            "is not a video.")
    if output_path:
        dest = _resolve_inside(output_path)
        if not dest or not dest.lower().endswith(".mp4"):
            return _fail(
                "output_path must be a .mp4 path inside "
                "the workspace.")
    else:
        dest = os.path.splitext(src)[0] + "-youtube.mp4"
    if os.path.abspath(dest) == os.path.abspath(src):
        return _fail(
            "Output would overwrite the original; "
            "choose a different output_path.")
    missing = [tool for tool in ("ffmpeg", "ffprobe")
               if not shutil.which(tool)]
    if missing:
        return _fail(
            "Missing on this server: " + " and ".join(missing)
            + " not found on PATH, so MP4 conversion cannot run. "
            "The Docker image installs ffmpeg (Dockerfile); "
            "rebuild/recreate (docker compose up --build "
            "--force-recreate) or install ffmpeg on the host.",
            missing_tools=missing)
    probe = _probe(src)
    source = _source_facts(src, probe)
    if probe.get("probe_error"):
        return _fail(
            f"ffprobe cannot read the source "
            f"{source['name']}: {probe['probe_error']}",
            source=source)
    if not probe.get("video"):
        return _fail(
            f"Source {source['name']} has no video stream "
            f"(format {probe.get('format')!r}, audio "
            f"{probe.get('audio')!r}), so there is nothing to "
            "convert to MP4.", source=source)
    if os.path.isfile(dest) and _is_actual_mp4(dest) and \
            os.path.getmtime(dest) >= os.path.getmtime(src):
        return {"ok": True, "path": _rel(dest),
                "name": os.path.basename(dest),
                "size": os.path.getsize(dest),
                "codecs": _probe(dest), "source": source,
                "reused": True}
    dest_dir = os.path.dirname(dest)
    try:
        os.makedirs(dest_dir, exist_ok=True)
        probe_file = os.path.join(dest_dir, ".mp4-convert-write-test")
        with open(probe_file, "wb") as f:
            f.write(b"ok")
        os.remove(probe_file)
    except OSError as e:
        return _fail(
            f"Output folder {_rel(dest_dir)}/ is not writable "
            f"({e}). On localhost check the host ./workspace "
            "folder beside docker-compose.yml is writable, then "
            "recreate (never down -v).", source=source)
    # veryfast preset: default medium on a Docker CPU left Hoang
    # watching "conversion started" with no file for minutes.
    # Even dimensions for yuv420p, silent AAC when no audio.
    # Write a temp file; replace the output only after verify,
    # so failure/timeout leaves no partial converted file.
    tmp = dest + f".part-{os.getpid()}.mp4"
    has_audio = probe.get("audio") is not None
    attempts = [has_audio]
    if has_audio:
        attempts.append(False)  # retry silent if audio decode fails
    last = None
    started = time.time()
    for attempt, use_audio in enumerate(attempts):
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error",
               "-y", "-i", src]
        if not use_audio:
            cmd += ["-f", "lavfi", "-i",
                    "anullsrc=channel_layout=stereo:"
                    "sample_rate=44100"]
        cmd += ["-map", "0:v:0",
                "-map", "0:a:0" if use_audio else "1:a:0",
                "-vf", "scale=max(2\\,trunc(iw/2)*2):"
                       "max(2\\,trunc(ih/2)*2)",
                "-c:v", "libx264", "-preset", "veryfast",
                "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k", "-shortest",
                "-movflags", "+faststart", tmp]
        remaining = timeout - (time.time() - started)
        if remaining <= 0:
            last = _fail(
                f"MP4 conversion timed out after {timeout}s "
                f"converting {source['name']} "
                f"({source['width']}x{source['height']}, "
                f"{source['duration']}s, "
                f"{source['video_codec']}/"
                f"{source['audio_codec']}); the encoder was "
                "killed and no partial file was kept.",
                source=source)
            break
        try:
            code, err, timed_out = _run_ffmpeg(cmd, remaining)
        except OSError as e:
            last = _fail(
                f"ffmpeg could not start ({e}) converting "
                f"{source['name']}.", source=source)
            break
        if timed_out:
            last = _fail(
                f"MP4 conversion timed out after {timeout}s "
                f"converting {source['name']} "
                f"({source['width']}x{source['height']}, "
                f"{source['duration']}s, "
                f"{source['video_codec']}/"
                f"{source['audio_codec']}); the encoder was "
                "killed and no partial file was kept.",
                source=source, stderr_tail=_tail(err))
            break
        if code != 0:
            last = _fail(
                f"ffmpeg failed (exit {code}) converting "
                f"{source['name']} "
                f"({source['width']}x{source['height']}, "
                f"{source['video_codec']}/"
                f"{source['audio_codec']}): "
                + (_tail(err, 600) or "no stderr output"),
                source=source, exit_code=code,
                stderr_tail=_tail(err))
            if attempt + 1 < len(attempts):
                continue
            break
        reasons = _verify_reasons(tmp)
        if reasons:
            last = _fail(
                "ffmpeg finished but the output is not a "
                "verified actual MP4: " + "; ".join(reasons)
                + f" (source {source['name']}, "
                f"{source['video_codec']}/"
                f"{source['audio_codec']}).",
                source=source, exit_code=code,
                stderr_tail=_tail(err))
            break
        try:
            os.replace(tmp, dest)
        except OSError as e:
            last = _fail(
                f"Converted MP4 could not be saved as "
                f"{_rel(dest)}: {e}", source=source)
            break
        return {"ok": True, "path": _rel(dest),
                "name": os.path.basename(dest),
                "size": os.path.getsize(dest),
                "codecs": _probe(dest), "source": source,
                "reused": False,
                "audio_replaced_silent": bool(
                    has_audio and not use_audio)}
    try:
        if os.path.isfile(tmp):
            os.remove(tmp)
    except OSError:
        pass
    return last or _fail(
        f"MP4 conversion failed for {source['name']} with no "
        "ffmpeg output.", source=source)
