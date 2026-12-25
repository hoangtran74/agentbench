import os
import glob
import json
import logging
import time
import shutil
import threading
from datetime import datetime
import numpy as np
import streamlit as st
import feedparser
import edge_tts
from PIL import Image
from google import genai
import anthropic
from google_auth_oauthlib.flow import InstalledAppFlow
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google.auth.exceptions import RefreshError
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from moviepy import AudioClip, ImageClip, AudioFileClip, VideoFileClip, CompositeVideoClip

CONFIG_FILE = "config.json"
QUEUE_FILE = "queue.json"
RUNS_FILE = "runs.json"

YT_AUTH_BASE = "https://" + "googleapis.com" + "/auth/"
SCOPES = [
    YT_AUTH_BASE + "youtube.upload",
    YT_AUTH_BASE + "youtube.readonly",
]

DEFAULT_CONFIG = {
    "provider": "Gemini",
    "gemini_key": "",
    "claude_key": "",
    "channel_id": "UC31NPJPYJQ4_X7FtQB9aVog",
    "post_time": "09:00",
    "auto_generate": False,
    "rss_url": "https://google.com",
    "convert_to_shorts": True,
    "video_source": "ai",
    "existing_video": "",
    "existing_title": "New video #Shorts",
}


def load_json(path, fallback):
    """Load JSON, never crashing the page on a missing/partial file.

    A seeded/placeholder config.json with only some keys (or a corrupt
    queue.json) used to raise KeyError/JSONDecodeError before the tabs
    rendered -- the blank white screen. Dicts merge over the defaults,
    lists must really be lists, anything else falls back."""
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(fallback, dict) and isinstance(data, dict):
                merged = dict(fallback)
                merged.update(data)
                return merged
            if isinstance(fallback, list):
                return data if isinstance(data, list) else list(fallback)
            return data
    except Exception:
        logging.exception("Could not read %s; using defaults", path)
    return dict(fallback) if isinstance(fallback, dict) else list(fallback) \
        if isinstance(fallback, list) else fallback


def ensure_runtime_files():
    """Create the local-checkout layout if missing (never overwrite).

    drafts/, config.json, queue.json, runs.json and bg.jpg are seeded so
    the console renders on a fresh copy exactly like a local folder.
    client_secrets.json / token.json are NOT created here: they are the
    user's real OAuth files, only needed for connect/upload, and the
    page must render without them (Agent Bench seeds empty placeholders
    with instructions in README.md)."""
    os.makedirs("drafts", exist_ok=True)
    for path, data in ((CONFIG_FILE, DEFAULT_CONFIG), (QUEUE_FILE, []),
                       (RUNS_FILE, [])):
        if not os.path.exists(path):
            try:
                save_json(path, data)
            except OSError:
                logging.exception("Could not seed %s", path)
    ensure_bg_image()


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def ensure_bg_image():
    if not os.path.exists("bg.jpg"):
        img = Image.new("RGB", (1080, 1920), color=(18, 24, 38))
        img.save("bg.jpg")


def _is_placeholder_json(path, *required_keys):
    """True when path is missing, empty, or a seeded placeholder.

    Agent Bench seeds client_secrets.json/token.json as empty placeholders
    (real values are never committed). Treat those as "not set up yet"
    with a plain instruction instead of a credentials traceback."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return True
    if not isinstance(data, dict) or data.get("_placeholder"):
        return True
    return any(not data.get(k) for k in required_keys)


def get_youtube_client():
    creds = None
    if os.path.exists("token.json") and not _is_placeholder_json(
            "token.json", "refresh_token"):
        creds = Credentials.from_authorized_user_file("token.json", SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except RefreshError:
                creds = None
        if not creds or not creds.valid:
            if _is_placeholder_json("client_secrets.json", "installed"):
                raise ValueError(
                    "client_secrets.json is still the empty placeholder. "
                    "Download your Desktop-app OAuth JSON from Google Cloud "
                    "Console and replace client_secrets.json in this folder "
                    "(see README.md), then Connect again.")
            _secrets = load_json("client_secrets.json", {})
            if not (_secrets.get("installed") or {}).get("client_id"):
                raise ValueError(
                    "client_secrets.json has no client_id yet. Replace the "
                    "placeholder with your real Google OAuth JSON (README.md).")
            flow = InstalledAppFlow.from_client_secrets_file("client_secrets.json", SCOPES)
            creds = flow.run_local_server(port=0)
        with open("token.json", "w", encoding="utf-8") as token:
            token.write(creds.to_json())
    return build("youtube", "v3", credentials=creds)


def generate_script(cfg, headline, past_titles):
    prompt = (
        f"Write an honest, engaging 30-second (70-word) YouTube Short script about: {headline}. "
        f"Avoid repeating these past videos: {past_titles}. "
        "Output ONLY spoken narration with a strong 3-second hook and zero stage directions."
    )
    if cfg.get("provider", "Gemini") == "Gemini":
        if not cfg.get("gemini_key"):
            raise ValueError("Please enter your Gemini API Key in Tab 1 first.")
        client = genai.Client(api_key=cfg.get("gemini_key", ""))
        res = client.models.generate_content(model="gemini-3.5-flash-lite", contents=prompt)
        return res.text.strip()
    else:
        if not cfg.get("claude_key"):
            raise ValueError("Please enter your Claude API Key in Tab 1 first.")
        client = anthropic.Anthropic(api_key=cfg.get("claude_key", ""))
        msg = client.messages.create(
            model="claude-sonnet-5-5",
            max_tokens=2000,
            messages=[{"role": "user", "content": prompt}],
        )
        return next(b.text for b in msg.content if b.type == "text").strip()



def is_still_image_file(path):
    try:
        with Image.open(path) as im:
            im.verify()
        return True
    except Exception:
        return False


def ensure_shorts_aspect_ratio(input_path, output_path, convert=True, image_duration=10):
    is_image = is_still_image_file(input_path)
    silent_audio = None
    fps = 30

    if is_image:
        with Image.open(input_path) as im:
            rgb_img = im.convert("RGB")
            w, h = rgb_img.size
    else:
        try:
            clip = VideoFileClip(input_path)
            w, h = clip.size
            fps = clip.fps or 30
        except OSError:
            with Image.open(input_path) as im:
                rgb_img = im.convert("RGB")
                w, h = rgb_img.size
            is_image = True

    is_9_16 = abs((w / h) - (9 / 16)) < 0.02

    if not is_image and (is_9_16 or not convert):
        clip.close()
        shutil.copy(input_path, output_path)
        return "copied"

    target_w, target_h = (1080, 1920) if (convert or not is_9_16) else (w, h)
    ffmpeg_params = [
        "-crf", "18",
        "-preset", "slow",
        "-pix_fmt", "yuv420p",
        "-profile:v", "high",
        "-movflags", "+faststart",
    ]

    if is_image:
        # Upscale cleanly with Lanczos and add headroom for smooth zoom motion
        base_scale = max(target_w / w, target_h / h) * 1.12
        hi_w, hi_h = int(round(w * base_scale)), int(round(h * base_scale))
        hi_res = rgb_img.resize((hi_w, hi_h), Image.Resampling.LANCZOS)

        def make_zoom_frame(t):
            progress = min(max(t / image_duration, 0.0), 1.0)
            zoom = 1.0 + 0.08 * progress
            crop_w = int(round(target_w * 1.12 / zoom))
            crop_h = int(round(target_h * 1.12 / zoom))
            left = (hi_w - crop_w) // 2
            top = (hi_h - crop_h) // 2
            cropped = hi_res.crop((left, top, left + crop_w, top + crop_h))
            return np.array(cropped.resize((target_w, target_h), Image.Resampling.LANCZOS))

        from moviepy import VideoClip

        final = VideoClip(make_zoom_frame, duration=image_duration)
        silent_audio = AudioClip(
            lambda t: np.zeros((np.size(t), 2) if np.ndim(t) else 2),
            duration=image_duration,
            fps=48000,
        )
        final = final.with_audio(silent_audio)
        final.write_videofile(
            output_path,
            fps=fps,
            codec="libx264",
            audio_codec="aac",
            audio_bitrate="192k",
            ffmpeg_params=ffmpeg_params,
            logger=None,
        )
        silent_audio.close()
        final.close()
        return "image_to_mp4"

    scale = min(target_w / w, target_h / h)
    resized = clip.resized(scale)
    ensure_bg_image()
    bg = ImageClip("bg.jpg").resized((target_w, target_h)).with_duration(clip.duration)

    final = CompositeVideoClip([bg, resized.with_position("center")])
    final.write_videofile(
        output_path,
        fps=fps,
        codec="libx264",
        audio_codec="aac",
        audio_bitrate="192k",
        ffmpeg_params=ffmpeg_params,
        logger=None,
    )
    clip.close()
    resized.close()
    bg.close()
    final.close()
    return "converted_9_16"

def import_video(path, title, trigger="Imported file", convert_to_shorts=True):
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    os.makedirs("drafts", exist_ok=True)
    video_path = f"drafts/import_{ts}.mp4"

    mode = ensure_shorts_aspect_ratio(path, video_path, convert=convert_to_shorts)
    status_notes = {
        "image_to_mp4": " (Image converted to MP4)",
        "converted_9_16": " (Converted to 9:16)",
        "copied": "",
    }
    note = status_notes[mode]

    queue = load_json(QUEUE_FILE, [])
    queue.insert(0, {
        "id": ts,
        "title": title,
        "script": "",
        "video_path": video_path,
        "status": f"Pending Review{note}",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "youtube_url": "",
        "source_file": path,
    })
    save_json(QUEUE_FILE, queue)


def create_video_draft(cfg, trigger="Manual"):
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    return build_draft(cfg, run_id, trigger)


def build_draft(cfg, run_id, trigger):
    ensure_bg_image()
    feed = feedparser.parse(cfg["rss_url"])
    if not feed.entries:
        raise ValueError(f"No articles found in the RSS feed: {cfg['rss_url']}. Check the URL in Tab 2.")
    headline = feed.entries[0].title
    queue = load_json(QUEUE_FILE, [])
    past_titles = [item["title"] for item in queue[-10:]]

    script = generate_script(cfg, headline, past_titles)
    ts = run_id
    os.makedirs("drafts", exist_ok=True)
    audio_path = f"drafts/voice_{ts}.mp3"
    video_path = f"drafts/short_{ts}.mp4"

    edge_tts.Communicate(script, "en-US-AndrewNeural").save_sync(audio_path)
    audio = AudioFileClip(audio_path)
    audio = audio.subclipped(0, min(audio.duration, 58))
    clip = ImageClip("bg.jpg").with_duration(audio.duration).with_audio(audio)
    clip.write_videofile(video_path, fps=24, codec="libx264", audio_codec="aac", logger=None)
    audio.close()
    clip.close()

    draft = {
        "id": ts,
        "title": f"{headline[:85]} #Shorts",
        "script": script,
        "video_path": video_path,
        "status": "Pending Review",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "youtube_url": "",
    }
    queue = load_json(QUEUE_FILE, [])
    queue.insert(0, draft)
    save_json(QUEUE_FILE, queue)
    return draft


def publish_to_youtube(draft, privacy="public"):
    yt = get_youtube_client()
    wanted = load_json(CONFIG_FILE, DEFAULT_CONFIG).get("channel_id", "").strip()
    mine = [c["id"] for c in yt.channels().list(part="id", mine=True).execute().get("items", [])]
    if wanted and wanted not in mine:
        raise ValueError("The signed-in Google account is on a different channel. Delete token.json and sign in again, choosing your channel.")
    body = {
        "snippet": {
            "title": draft["title"],
            "description": f"{draft['script']}\n\n#Crazy #Fun #Shorts",
            "categoryId": "28",
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
    }
    res = yt.videos().insert(
        part="snippet,status",
        body=body,
        media_body=MediaFileUpload(draft["video_path"]),
    ).execute()
    return f"https://youtube.com{res['id']}"



def delete_project_video(filename):
    """Delete an MP4 file from the project folder.

    Only a plain .mp4 file name in the project folder can be deleted here,
    so config/token/code files are never touched. Drafts already in the
    review queue keep their own copy under drafts/, so they are unaffected.
    Returns (ok, message).
    """
    name = os.path.basename(filename or "")
    if not name or name != filename or not name.lower().endswith(".mp4"):
        return False, "Only MP4 files in the project folder can be deleted here."
    if not os.path.isfile(name):
        return False, f"{name} no longer exists."
    try:
        os.remove(name)
    except OSError as e:
        return False, f"Could not delete {name}: {e}"
    saved = load_json(CONFIG_FILE, DEFAULT_CONFIG)
    if saved.get("existing_video") == name:
        saved["existing_video"] = ""
        save_json(CONFIG_FILE, saved)
    return True, f"Deleted {name}."


def delete_video_control(filename, key_prefix):
    """Delete button with an in-page confirm step, for one project MP4."""
    if not filename:
        return
    pending_key = f"{key_prefix}_confirm_delete"
    if st.session_state.get(pending_key) == filename:
        st.warning(
            f"Delete {filename} permanently? "
            "Drafts already in the review queue keep their own copy."
        )
        c1, c2 = st.columns(2)
        with c1:
            if st.button("Yes, delete file", key=f"{key_prefix}_delete_yes", type="primary"):
                ok, message = delete_project_video(filename)
                st.session_state.pop(pending_key, None)
                if ok:
                    st.session_state["flash_message"] = message
                    st.rerun()
                else:
                    st.error(message)
        with c2:
            if st.button("Cancel", key=f"{key_prefix}_delete_cancel"):
                st.session_state.pop(pending_key, None)
                st.rerun()
    elif st.button("🗑️ Delete this file", key=f"{key_prefix}_delete"):
        st.session_state[pending_key] = filename
        st.rerun()


# --- Background Daily Scheduler ---
def scheduler_loop():
    last_run_date = ""
    while True:
        cfg = load_json(CONFIG_FILE, DEFAULT_CONFIG)
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        if cfg.get("auto_generate") and now.strftime("%H:%M") == cfg.get("post_time") and last_run_date != today:
            try:
                chosen = cfg.get("existing_video", "")
                if cfg.get("video_source") != "existing":
                    create_video_draft(cfg, trigger="Scheduler")
                elif not os.path.exists(chosen):
                    raise FileNotFoundError(f"Chosen video not found: {chosen}")
                elif all(q.get("source_file") != chosen for q in load_json(QUEUE_FILE, [])):
                    import_video(
                        chosen,
                        cfg.get("existing_title") or "New video #Shorts",
                        trigger="Scheduler",
                        convert_to_shorts=cfg.get("convert_to_shorts", True),
                    )
                last_run_date = today
            except Exception:
                logging.exception("Scheduled draft generation failed")
        time.sleep(20)


@st.cache_resource(show_spinner=False)
def start_scheduler():
    thread = threading.Thread(target=scheduler_loop, daemon=True)
    thread.start()
    return thread


ensure_runtime_files()
start_scheduler()

# --- Streamlit Control Console UI ---
st.set_page_config(page_title="YouTube AI Control Console", layout="wide")
st.title("YouTube AI Automation Control Console")
flash = st.session_state.pop("flash_message", None)
if flash:
    st.success(flash)
cfg = load_json(CONFIG_FILE, DEFAULT_CONFIG)

tab1, tab2, tab3 = st.tabs([
    "1. AI Engine & Keys",
    "2. Channel & Schedule",
    "3. Review & Approval Queue",
])

with tab1:
    st.subheader("Configure AI Script Engine")
    provider = st.radio("Select AI Provider", ["Gemini", "Claude"], index=0 if cfg.get("provider", "Gemini") == "Gemini" else 1)
    gemini_key = st.text_input("Gemini API Key", value=cfg.get("gemini_key", ""), type="password")
    claude_key = st.text_input("Claude (Anthropic) API Key", value=cfg.get("claude_key", ""), type="password")
    if st.button("Save AI Settings"):
        cfg.update({"provider": provider, "gemini_key": gemini_key, "claude_key": claude_key})
        save_json(CONFIG_FILE, cfg)
        st.success(f"Saved {provider} configuration.")

with tab2:
    st.subheader("YouTube Channel & Daily Draft Schedule")
    channel_id = st.text_input("YouTube Channel ID", value=cfg.get("channel_id", ""))
    rss_url = st.text_input("AI News RSS Feed URL", value=cfg.get("rss_url", ""))
    post_time = st.text_input("Daily Auto-Draft Time (HH:MM, 24-hour)", value=cfg.get("post_time", "09:00"))
    auto_gen = st.checkbox("Enable Daily Auto-Generation into Review Queue", value=cfg.get("auto_generate", False))

    st.markdown("**Video source**")
    source = st.radio(
        "Where should the video come from?",
        ["Generate with AI", "Use an existing video"],
        index=1 if cfg.get("video_source") == "existing" else 0,
    )
    existing_video = cfg.get("existing_video", "")
    existing_title = cfg.get("existing_title", "New video #Shorts")
    convert_9_16 = cfg.get("convert_to_shorts", True)

    if source == "Use an existing video":
        upload = st.file_uploader("Upload an MP4 (or pick one already in the project folder)", type=["mp4"])
        if upload:
            with open(os.path.basename(upload.name), "wb") as f:
                f.write(upload.getbuffer())
        videos = sorted(glob.glob("*.mp4"))
        if videos:
            preferred = os.path.basename(upload.name) if upload else existing_video
            existing_video = st.selectbox(
                "Existing video",
                videos,
                index=videos.index(preferred) if preferred in videos else 0,
            )
            delete_video_control(existing_video, "tab2")
            existing_title = st.text_input("Video title", value=existing_title, max_chars=100, key="existing_title")
            convert_9_16 = st.checkbox(
                "Auto-convert to 9:16 Shorts format (1080x1920) if needed",
                value=convert_9_16,
                key="tab2_convert",
            )
            if st.button("Add this video to the review queue now"):
                with st.spinner("Checking file format, aspect ratio, and preparing draft..."):
                    import_video(existing_video, existing_title, convert_to_shorts=convert_9_16)
                st.success("Added. Approve it in Tab 3.")
        else:
            st.info("No MP4 files in the project folder yet.")

    col1, col2 = st.columns(2)
    with col1:
        if st.button("Save Channel & Schedule"):
            cfg.update({
                "channel_id": channel_id,
                "rss_url": rss_url,
                "post_time": post_time,
                "auto_generate": auto_gen,
                "video_source": "existing" if source == "Use an existing video" else "ai",
                "existing_video": existing_video,
                "existing_title": existing_title,
                "convert_to_shorts": convert_9_16,
            })
            save_json(CONFIG_FILE, cfg)
            st.success("Channel and schedule saved.")
    with col2:
        if st.button("Connect / Verify YouTube OAuth"):
            try:
                yt = get_youtube_client()
                ch = yt.channels().list(part="snippet", mine=True).execute()
                items = [c for c in ch.get("items", []) if c["id"] == channel_id.strip()]
                if items:
                    st.success(f"Connected to YouTube channel: {items[0]['snippet']['title']}")
                else:
                    st.warning("Signed in, but to a different channel than this ID. Delete token.json and sign in again.")
            except Exception as e:
                st.error(f"OAuth connection failed: {e}")

with tab3:
    st.subheader("Video Automation & Human Approval")
    if st.button("Generate New AI Short Draft Now", type="primary"):
        with st.spinner("Fetching AI news, generating script, voiceover, and rendering MP4..."):
            try:
                create_video_draft(cfg)
                st.success("New draft added to the queue below!")
            except Exception as e:
                st.error(f"Generation failed: {e}")

    local_videos = sorted(glob.glob("*.mp4"))
    if local_videos:
        st.markdown("**Post an existing video from the project folder**")
        chosen = st.selectbox("Video file", local_videos)
        delete_video_control(chosen, "tab3")
        import_title = st.text_input("Title for this video", value="Test upload #Shorts", max_chars=100)
        convert_tab3 = st.checkbox(
            "Auto-convert to 9:16 Shorts format (1080x1920) if needed",
            value=cfg.get("convert_to_shorts", True),
            key="tab3_convert",
        )
        if st.button("Add to Review Queue"):
            with st.spinner("Checking file format, aspect ratio, and preparing draft..."):
                import_video(chosen, import_title, convert_to_shorts=convert_tab3)
            st.success("Added. Review it below, then approve to post.")

    queue = load_json(QUEUE_FILE, [])
    if not queue:
        st.info("No video drafts yet. Click 'Generate New AI Short Draft Now' above.")
    for idx, item in enumerate(queue):
        with st.expander(
            f"[{item['status']}] {item['title']} ({item['created_at']})",
            expanded=item["status"].startswith("Pending Review"),
        ):
            c1, c2 = st.columns([1, 2])
            with c1:
                if os.path.exists(item["video_path"]):
                    st.video(item["video_path"])
            with c2:
                new_title = st.text_input("Video Title", value=item["title"], key=f"t_{item['id']}")
                new_script = st.text_area("Script / Description", value=item["script"], height=140, key=f"s_{item['id']}")
                privacy_choice = st.selectbox(
                    "Publish Visibility",
                    ["public", "unlisted", "private"],
                    index=2 if "/import_" in item["video_path"] else 0,
                    key=f"p_{item['id']}",
                )

                b1, b2, b3 = st.columns(3)
                with b1:
                    if st.button("Approve & Post to YouTube", key=f"app_{item['id']}", disabled=bool(item.get("youtube_url"))):
                        item["title"] = new_title
                        item["script"] = new_script
                        with st.spinner("Uploading to YouTube..."):
                            try:
                                url = publish_to_youtube(item, privacy=privacy_choice)
                                item["status"] = f"Published ({privacy_choice})"
                                item["youtube_url"] = url
                                save_json(QUEUE_FILE, queue)
                                st.success(f"Uploaded! {url}")
                            except Exception as e:
                                st.error(f"Upload failed: {e}")
                with b2:
                    if st.button("Save Edits", key=f"save_{item['id']}"):
                        item["title"] = new_title
                        item["script"] = new_script
                        save_json(QUEUE_FILE, queue)
                        st.info("Draft edits saved.")
                with b3:
                    if st.button("Reject / Delete", key=f"del_{item['id']}"):
                        if os.path.exists(item["video_path"]):
                            os.remove(item["video_path"])
                        queue.pop(idx)
                        save_json(QUEUE_FILE, queue)
                        st.rerun()
                if item.get("youtube_url"):
                    st.markdown(f"**Live Link:** [{item['youtube_url']}]({item['youtube_url']})")

