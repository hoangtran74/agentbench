import os
import glob
import html
import re
import bisect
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
from PIL import Image, ImageDraw, ImageFont
from google import genai
import anthropic
from google_auth_oauthlib.flow import InstalledAppFlow
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google.auth.exceptions import RefreshError
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from moviepy import AudioClip, ImageClip, AudioFileClip, VideoFileClip, CompositeVideoClip, VideoClip, CompositeAudioClip
from moviepy.audio.fx import AudioLoop, MultiplyVolume
import io
import math
import random
import requests
from io import BytesIO
from moviepy import concatenate_audioclips

DEBATE_VOICES = {"A": "en-US-AndrewNeural", "B": "en-US-AriaNeural"}

CONFIG_FILE = "config.json"
QUEUE_FILE = "queue.json"
RUNS_FILE = "runs.json"
VIDEOS_FILE = "youtube_videos.json"
SHORTS_MAX_SECONDS = 180
MUSIC_EXT = (".mp3", ".wav", ".m4a")
VIDEO_W, VIDEO_H = 1080, 1920
# Safe zone for 9:16: keep text away from YouTube's bottom title area and right-hand buttons
SAFE_LEFT, SAFE_RIGHT, SAFE_TOP, SAFE_BOTTOM = 60, 170, 220, 480

# Platform-specific 9:16 safe zones: (left, right, top, bottom) in px at 1080x1920
SAFE_ZONES = {
    "YouTube Shorts + TikTok (strictest)": (72, 190, 220, 520),
    "YouTube Shorts": (60, 170, 220, 480),
    "TikTok": (72, 190, 180, 520),
}

ANGLES = {
    "News explainer with a curiosity gap": "Turn the news into a question the viewer needs answered, then answer it.",
    "Surprising use or hidden feature": "Reveal a surprising, practical use or hidden feature related to the news.",
    "Beginner vs expert": "Contrast how a beginner and an expert would react to or use this, in a quick two-sided skit told by one narrator.",
    "Bold challenge": "Frame it as a bold challenge with a clear obstacle and a clear outcome.",
    "Myth vs fact": "Open with a common assumption people get wrong about this news, then prove what actually happens.",
}
CTA_STYLES = {
    "Seamless loop (no CTA)": "End on the payoff and make the final clause flow grammatically back into the opening hook.",
    "Comment debate question": "End with one crisp, specific either-or question viewers will argue about in the comments.",
    "Save for later takeaway": "End with one compact takeaway worth bookmarking, phrased in under 10 words.",
}
GEN_DEFAULTS = {
    "platform": "YouTube Shorts + TikTok (strictest)",
	"debate_mode": True,
    "angle": "News explainer with a curiosity gap",
    "hook_first": True,
    "hook_banner": True,
    "pattern_interrupt": True,
    "seconds": 32,
    "cta_style": "Seamless loop (no CTA)",
    "safe_zone": True,
    "captions": True,
    "max_caption_words": 2,
    "cut_every": 2,
    "voice_rate": 8,
    "trim_silence": True,
    "music": "None (voice only)",
    "music_volume": 10,
    "keyword": True,
    "hashtags": "#AI #TechNews #Shorts",
    "photos": True,
    "who_benefits": False,
    "lenses": [],
    "use_performance": True,
}


LENS_DEFINITIONS = {
    "War crimes": "war crimes (serious violations of the laws of war, such as deliberately targeting civilians, torture, or killing prisoners)",
    "Corruption": "corruption (abusing public office or entrusted power for private gain, such as bribery or embezzlement)",
    "Fraud": "fraud (deliberately deceiving someone to take money or property, such as false statements, fake invoices or rigged accounts)",
}
BLOCKED_IMAGE_WORDS = {
    "dead", "corpse", "gore", "blood", "bloody", "massacre", "execution", "torture",
    "naked", "nude", "victim", "victims",
}


def gen_settings(cfg):
    merged = {**GEN_DEFAULTS, **(cfg.get("gen") or {})}
    if "cta_style" not in (cfg.get("gen") or {}) and "loop_ending" in (cfg.get("gen") or {}):
        merged["cta_style"] = (
            "Seamless loop (no CTA)" if cfg["gen"]["loop_ending"] else "Comment debate question"
        )
    return merged


YT_AUTH_BASE = "https://www.googleapis.com/auth/"
SCOPES = [
    YT_AUTH_BASE + "youtube.upload",
    YT_AUTH_BASE + "youtube.readonly",
]

DEFAULT_CONFIG = {
    "provider": "Gemini",
    "gemini_key": "",
    "claude_key": "",
    "pexels_key": "",
    "channel_id": "",
    "post_time": "09:00",
    "auto_generate": False,
    "rss_url": "https://feeds.npr.org/1001/rss.xml",
    "rss_urls": [
        "https://feeds.npr.org/1001/rss.xml",
        "https://news.google.com/rss",
        "https://feeds.bbci.co.uk/news/rss.xml",
    ],
    "convert_to_shorts": True,
}


def load_json(path, fallback):
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return fallback


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def ensure_bg_image():
    if not os.path.exists("bg.jpg"):
        img = Image.new("RGB", (1080, 1920), color=(18, 24, 38))
        img.save("bg.jpg")


def save_token(creds):
    with open("token.json", "w", encoding="utf-8") as token:
        token.write(creds.to_json())


def load_saved_creds():
    # Returns usable saved credentials, or None. Never opens a browser.
    if not os.path.exists("token.json"):
        return None
    try:
        if not set(SCOPES) <= set(load_json("token.json", {}).get("scopes") or []):
            return None
        creds = Credentials.from_authorized_user_file("token.json", SCOPES)
        if creds.valid:
            return creds
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            save_token(creds)
            return creds
    except Exception:
        return None
    return None


def sign_in_to_google():
    flow = InstalledAppFlow.from_client_secrets_file("client_secrets.json", SCOPES)
    creds = flow.run_local_server(port=0, timeout_seconds=180)
    save_token(creds)
    return creds


def get_youtube_client():
    creds = load_saved_creds() or sign_in_to_google()
    return build("youtube", "v3", credentials=creds)


def my_channels():
    yt = get_youtube_client()
    items = yt.channels().list(part="id,snippet", mine=True).execute().get("items", [])
    return [(c["id"], c["snippet"]["title"]) for c in items]


def call_llm(cfg, prompt):
    if cfg["provider"] == "Gemini":
        if not cfg["gemini_key"]:
            raise ValueError("Please enter your Gemini API Key in Tab 1 first.")
        client = genai.Client(api_key=cfg["gemini_key"])
        res = client.models.generate_content(model="gemini-3.5-flash-lite", contents=prompt)
        return res.text.strip()
    if not cfg["claude_key"]:
        raise ValueError("Please enter your Claude API Key in Tab 1 first.")
    client = anthropic.Anthropic(api_key=cfg["claude_key"])
    msg = client.messages.create(
        model="claude-sonnet-5-5",
        max_tokens=2000,
        messages=[{"role": "user", "content": prompt}],
    )
    return next(b.text for b in msg.content if b.type == "text").strip()


def performance_notes():
    # Step 8: feed what worked and what did not back into the next script
    videos = load_json(VIDEOS_FILE, {}).get("videos", [])
    if len(videos) < 4:
        return ""
    ranked = sorted(videos, key=lambda v: v["views"], reverse=True)
    fmt = lambda vs: "; ".join(f'"{v["title"][:80]}" ({v["views"]:,} views)' for v in vs)
    return (
        f"Past results on this channel. Strongest: {fmt(ranked[:3])}. Weakest: {fmt(ranked[-3:])}. "
        "Borrow what the strongest hooks have in common and avoid the pattern of the weakest."
    )
	
DEFAULT_RSS_URLS = [
    "https://feeds.npr.org/1001/rss.xml",
    "https://news.google.com/rss",
    "https://feeds.bbci.co.uk/news/rss.xml",
]


def parse_rss_urls(cfg):
    def clean(items):
        out = []
        for u in items:
            u = str(u).strip()
            host = re.sub(r"^https?://", "", u.lower()).split("/")[0].removeprefix("www.")
            if u and host != "google.com":  # the bare google.com page is not a feed
                out.append(u)
        return out

    raw = cfg.get("rss_urls")
    if isinstance(raw, str):
        raw = re.split(r"[\r\n,]+", raw)
    if isinstance(raw, list):
        return clean(raw) or list(DEFAULT_RSS_URLS)
    legacy = clean([cfg.get("rss_url") or ""])
    if not legacy or legacy == DEFAULT_RSS_URLS[:1]:
        return list(DEFAULT_RSS_URLS)  # first run, or still on the old single default
    return legacy


def fetch_latest_headline(cfg, seen_titles=None):
    urls = parse_rss_urls(cfg)
    if not urls:
        raise ValueError("No RSS feed URLs configured. Add at least one URL in Tab 2.")
    seen = {t.strip().lower() for t in (seen_titles or []) if t}
    fallback = None
    errors = []
    for url in urls:
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:10]:
                title = (getattr(entry, "title", "") or "").strip()
                if not title:
                    continue
                if fallback is None:
                    fallback = title
                if title.lower() not in seen:
                    return title
        except Exception as e:
            errors.append(f"{url}: {e}")
    if fallback:
        return fallback
    detail = f" ({'; '.join(errors)})" if errors else ""
    raise ValueError(f"No articles found in any RSS feed: {', '.join(urls)}{detail}. Check the URLs in Tab 2.")
	
	

def build_prompt(headline, past_titles, gen):
    rate_factor = 1.0 + (int(gen.get("voice_rate", 0)) / 100.0)
    words = round(gen["seconds"] * 2.4 * rate_factor)
    rules = [
        f"Target format: vertical short-form video ({gen['platform']}).",
        f"Topic from today's news: {headline}",
        f"Angle: {ANGLES.get(gen['angle'], '')}",
        f"Length: about {words} words of spoken narration ({gen['seconds']} seconds). Use short, punchy clauses written for the ear.",
        "Every sentence must raise the stakes or move toward the reveal. Cut tangents, filler, and pleasantries.",
    ]
    if gen.get("debate_mode", True):
        rules.append(
            "Format as a fast back-and-forth debate between two editorial political-cartoon avatars: "
            "Speaker A (skeptical pragmatist) and Speaker B (bold optimist). Alternate short turns."
        )
        rules.append(
            "Also write a concise 8-to-14 word visual summary of the prompt in `scene_prompt` describing "
            "a semi-realistic background scene that illustrates what they are debating."
        )
        rules.append(
            "Phrase `title` as a punchy, viral question that sparks disagreement "
            "(for example: 'Is <topic> actually helping, or making things worse?')."
        )
    else:
        rules.append("Output ONLY spoken narration in the script field, with no stage directions or emojis.")
    if gen["hook_first"]:
        rules.append(
            "The first line is the hook: state the promise, contrast, or tension in under 9 words. "
            "No greetings, no intro, no 'hey guys', no channel name."
        )
    if gen.get("pattern_interrupt") and gen["seconds"] >= 15:
        rules.append(
            "Around seconds 5 to 7 (roughly words 14 to 18), include a sharp re-hook or twist "
            "(for example: 'Here is the catch.' or 'Nobody noticed this part.')."
        )
    rules.append(CTA_STYLES.get(gen["cta_style"], CTA_STYLES["Seamless loop (no CTA)"]))
    if gen.get("who_benefits"):
        rules.append(
            "Include one short beat on who benefits from this and who bears the cost. Name only parties the "
            "headline names or that follow directly from the facts, and mark inference with 'appears to' or 'critics say'."
        )
    lenses = [l for l in gen.get("lenses", []) if l in LENS_DEFINITIONS]
    if lenses:
        rules.append(
            "Accountability check: say plainly whether the reported conduct, if true, would fit the definition of "
            + " or ".join(LENS_DEFINITIONS[l] for l in lenses)
            + ". Give the definition in everyday words and name which element the reporting does or does not establish. "
            "If the story does not involve any of these, say nothing about them and write normally; never stretch a story to fit. "
            "Name who would investigate (for example prosecutors, regulators or the International Criminal Court) when relevant."
        )
        rules.append(
            "Wording rules for that check: say 'alleged', 'reportedly' or 'according to <outlet>' for anything not established. "
            "Never state or imply that a named person or organisation committed a crime unless a court or tribunal has "
            "convicted them or found them liable. Use only facts in the headline given; when unsure, hedge instead of guessing."
        )
    if gen.get("photos"):
        rules.append(
            "In `image_queries` give 4 to 6 short English stock-photo search phrases (2 to 4 words each), in story order, "
            "showing neutral places, objects, documents or crowds that illustrate the story (for example 'empty courtroom', "
            "'stack of documents', 'city skyline at night'). Never include names of people, politicians, victims or private "
            "individuals, and nothing graphic or violent."
        )
    if gen["keyword"]:
        rules.append(
            "Pick the main searchable topic keyword (1 to 3 words). Use it in the first sentence of the script, "
            "and in the title."
        )
    rules.append('Never use the word "avatar" in the title.')
    rules.append(f"Avoid repeating these past videos: {past_titles}")
    if gen["use_performance"]:
        notes = performance_notes()
        if notes:
            rules.append(notes)
    return (
        "You write high-retention YouTube Shorts and TikTok videos that people watch to the end.\n- "
        + "\n- ".join(rules)
        + "\n\n"
        'Reply with ONLY JSON: {"keyword": "...", "hook": "first spoken line", '
        '"scene_prompt": "semi-realistic background summarizing the debate prompt", '
        '"turns": [{"speaker": "A", "text": "..."}, {"speaker": "B", "text": "..."}], '
        '"script": "full narration", '
        '"title": "viral debate question under 75 characters ending with ? (curiosity gap, no clickbait fluff)", '
        '"description": "1 to 2 sentences that plainly say what the video is about"'
        + (', "image_queries": ["empty courtroom", "stack of documents"]' if gen.get("photos") else "")
        + "}"

    )


def clean_image_queries(raw):
    queries = []
    for q in raw if isinstance(raw, list) else []:
        q = re.sub(r"\s+", " ", str(q)).strip()
        words = re.findall(r"[a-z]+", q.lower())
        if q and len(q.split()) <= 5 and not BLOCKED_IMAGE_WORDS & set(words):
            queries.append(q)
    return queries[:6]


def parse_package(text, headline):
    match = re.search(r"\{.*\}", text, re.S)
    data = {}
    if match:
        try:
            data = json.loads(match.group(0))
        except ValueError:
            raise ValueError("The AI reply was not in the expected format. Click generate again.")
    raw_turns = data.get("turns") or []
    turns = [
        {"speaker": "B" if str(t.get("speaker", "A")).upper().startswith("B") else "A",
         "text": str(t.get("text", "")).strip()}
        for t in raw_turns
        if isinstance(t, dict) and str(t.get("text", "")).strip()
    ]
    script = (data.get("script") or "").strip() or " ".join(t["text"] for t in turns)
    if not script:
        raise ValueError("The AI returned no script. Click generate again.")
    if not turns:
        sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", script) if s.strip()]
        turns = [{"speaker": "A" if i % 2 == 0 else "B", "text": s} for i, s in enumerate(sents)]
    hook = (data.get("hook") or "").strip() or turns[0]["text"]
    scene_prompt = (data.get("scene_prompt") or "").strip() or headline
    return {
        "script": script,
        "turns": turns,
        "scene_prompt": scene_prompt,
        "hook": hook,
        "keyword": (data.get("keyword") or "").strip(),
        "title": (data.get("title") or "").strip() or headline,
        "description": (data.get("description") or "").strip(),
        "image_queries": clean_image_queries(data.get("image_queries")),
    }


def drafted_headlines():
    # Headlines already turned into drafts (failed runs do not count)
    titles = [q.get("headline", "") for q in load_json(QUEUE_FILE, [])]
    titles += [r.get("steps", {}).get("Fetch news", "") or r.get("headline", "") for r in load_json(RUNS_FILE, []) if r.get("outcome") != "failed"]
    return [t for t in titles if t]


def fetch_headline_list(cfg, limit=12, per_feed=10, seen_titles=None):
    # Top stories from every feed, mixed so each source is represented
    seen = {t.strip().lower() for t in (seen_titles or []) if t}
    columns, errors = [], []
    for url in parse_rss_urls(cfg):
        try:
            host = re.sub(r"^https?://", "", url).split("/")[0].removeprefix("www.")
            items = []
            for entry in feedparser.parse(url).entries[:per_feed]:
                title = (getattr(entry, "title", "") or "").strip()
                if title:
                    items.append((title, host))
            columns.append(items)
        except Exception as e:
            errors.append(f"{url}: {e}")
    out, used = [], set()
    for rank in range(per_feed):
        for col in columns:
            if rank < len(col) and col[rank][0].lower() not in used:
                used.add(col[rank][0].lower())
                out.append({"title": col[rank][0], "source": col[rank][1], "drafted": col[rank][0].lower() in seen})
    return out[:limit], errors


def prepare_draft_prompt(cfg, headline=None, skip=None):
    queue = load_json(QUEUE_FILE, [])
    past_titles = [item["title"] for item in queue[-10:]]
    seen = drafted_headlines() + past_titles + list(skip or [])
    headline = headline or fetch_latest_headline(cfg, seen_titles=seen)
    gen = gen_settings(cfg)
    return {
        "headline": headline,
        "prompt": build_prompt(headline, past_titles, gen),
        "gen": gen,
        "provider": cfg["provider"],
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }


def strip_avatar(text):
    # The word "avatar" never appears in titles (also drops lead-ins like "Avatars debate:")
    original = text or ""
    cleaned = re.sub(r"\bavatars?\b\s+(?:debate|argue|clash|battle|face[- ]off)s?\b[\s:,\-–—]*", "", original, flags=re.I)
    cleaned = re.sub(r"\bavatars?\b[\s:,\-–—]*", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" :,-–—")
    return cleaned[:1].upper() + cleaned[1:] if cleaned != original.strip() else cleaned


def generate_package(cfg, headline, past_titles, gen, custom_prompt=None):
    prompt = (custom_prompt or "").strip() or build_prompt(headline, past_titles, gen)
    pkg = parse_package(call_llm(cfg, prompt), headline)
    title = re.sub(r"\s*#Shorts\b", "", pkg["title"], flags=re.I).strip()
    title = strip_avatar(title).rstrip(".!").strip() or strip_avatar(headline) or "What happened today"
    kw = pkg["keyword"]
    if gen["keyword"] and kw and kw.lower() not in title.lower():
        title = f"Is {kw} changing everything — {title[0].lower() + title[1:]}" if title else f"What does {kw} mean for you"
    title = title[:90].rstrip(" .!?,;:") + "?"
    pkg["title"] = f"{title} #Shorts"
    pkg["description"] = headline  # the description is the actual news headline, word for word
    pkg["hashtags"] = (gen.get("hashtags") or "#Shorts").strip()
    return pkg


def synthesize_debate(turns, audio_path, rate_pct=0):
    rate_str = f"{int(rate_pct):+d}%"
    os.makedirs("drafts", exist_ok=True)
    seg_clips, all_words, seg_paths = [], [], []
    offset = 0.0
    for idx, turn in enumerate(turns):
        spk = turn["speaker"]
        voice_name = DEBATE_VOICES.get(spk, "en-US-AndrewNeural")
        seg_path = f"{audio_path}.part{idx}.mp3"
        seg_paths.append(seg_path)
        try:
            comm = edge_tts.Communicate(turn["text"], voice_name, rate=rate_str, boundary="WordBoundary")
        except TypeError:
            comm = edge_tts.Communicate(turn["text"], voice_name)
        seg_words = []
        with open(seg_path, "wb") as f:
            for chunk in comm.stream_sync():
                if chunk["type"] == "audio":
                    f.write(chunk["data"])
                elif chunk["type"] == "WordBoundary":
                    st_s = chunk["offset"] / 1e7
                    seg_words.append((offset + st_s, offset + st_s + chunk["duration"] / 1e7, chunk["text"], spk))
        clip = AudioFileClip(seg_path)
        if not seg_words:
            seg_words = [(a + offset, b + offset, w, spk) for a, b, w in even_word_times(turn["text"], clip.duration)]
        all_words.extend(seg_words)
        seg_clips.append(clip)
        offset += clip.duration

    full = concatenate_audioclips(seg_clips) if len(seg_clips) > 1 else seg_clips[0]
    full.write_audiofile(audio_path, logger=None)
    for c in seg_clips:
        c.close()
    full.close()
    for p in seg_paths:
        if os.path.exists(p):
            os.remove(p)
    return all_words

def synthesize_voice(script, audio_path, rate_pct=0):
    return [(a, b, w) for a, b, w, _ in synthesize_debate([{"speaker": "A", "text": script}], audio_path, rate_pct)]


def prepare_photo(img):
    # Cover-fit to the (slightly oversized) frame used for the slow zoom, then darken so captions stay readable
    big_w, big_h = int(VIDEO_W * 1.1), int(VIDEO_H * 1.1)
    img = img.convert("RGB")
    scale = max(big_w / img.width, big_h / img.height)
    img = img.resize((max(big_w, round(img.width * scale)), max(big_h, round(img.height * scale))), Image.Resampling.LANCZOS)
    left, top = (img.width - big_w) // 2, (img.height - big_h) // 2
    img = img.crop((left, top, left + big_w, top + big_h))
    return Image.blend(img, Image.new("RGB", img.size, (0, 0, 0)), 0.38)


def fetch_photos(api_key, queries, count):
    # Real stock photographs from Pexels, in story order: one or more per query
    per_query = max(1, math.ceil(count / max(len(queries), 1)))
    photos, seen = [], set()
    for q in queries:
        resp = requests.get(
            "https://api.pexels.com/v1/search",
            headers={"Authorization": api_key},
            params={"query": q, "orientation": "portrait", "per_page": per_query + 3},
            timeout=15,
        )
        if resp.status_code in (401, 403):
            raise ValueError("Pexels rejected the API key. Check it in Tab 1.")
        resp.raise_for_status()
        taken = 0
        for item in resp.json().get("photos", []):
            if taken >= per_query or len(photos) >= 12:
                break
            if item["id"] in seen:
                continue
            try:
                raw = requests.get(item["src"]["large2x"], timeout=20).content
                if len(raw) > 15_000_000:
                    continue
                photos.append(prepare_photo(Image.open(io.BytesIO(raw))))
                seen.add(item["id"])
                taken += 1
            except Exception:
                continue
    return photos


def render_short(video_path, voice, words, hook, gen, music_clip=None, photos=None):
    big_w, big_h = int(VIDEO_W * 1.1), int(VIDEO_H * 1.1)
    interval = max(1, int(gen["cut_every"]))
    safe_left, safe_right, safe_top, safe_bottom = SAFE_ZONES.get(
        gen.get("platform"), SAFE_ZONES["YouTube Shorts + TikTok (strictest)"]
    )
    left, right = (safe_left, safe_right) if gen["safe_zone"] else (40, 40)
    top, bottom = (safe_top, safe_bottom) if gen["safe_zone"] else (120, 220)
    box_w = VIDEO_W - left - right
    caption_y = (top + VIDEO_H - bottom) // 2 + 40
    max_words = max(1, min(4, int(gen.get("max_caption_words", 2))))
    font = load_font(92 if max_words <= 2 else 82)

    starts = [w[0] for w in words]
    chunks, word_chunk = [], []
    for i, (_, _, text) in enumerate(words):
        if not chunks or len(chunks[-1]) >= max_words:
            chunks.append([])
        chunks[-1].append(i)
        word_chunk.append(len(chunks) - 1)
    cache, scenes = {}, {}
    banner = hook_image(hook, box_w) if (gen["hook_banner"] and hook) else None

    def caption_at(t):
        if not words:
            return None
        i = max(0, bisect.bisect_right(starts, t) - 1)
        key = (word_chunk[i], i)
        if key not in cache:
            members = chunks[word_chunk[i]]
            cache[key] = caption_image([words[m][2] for m in members], members.index(i), font, box_w)
        return cache[key]

    def make_frame(t):
        scene = int(t // interval)
        progress = (t - scene * interval) / interval
        zoom = 1.0 + 0.08 * (progress if scene % 2 == 0 else 1 - progress)
        key = scene % len(photos) if photos else scene % len(PALETTES)
        if key not in scenes:
            scenes[key] = photos[key] if photos else scene_background(scene, big_w, big_h)
        cw, ch = int(round(big_w / zoom)), int(round(big_h / zoom))
        l, tp = (big_w - cw) // 2, (big_h - ch) // 2
        frame = scenes[key].crop((l, tp, l + cw, tp + ch)).resize(
            (VIDEO_W, VIDEO_H), Image.Resampling.BILINEAR
        )
        if banner is not None and t < 2.5:
            frame.paste(banner, (left + (box_w - banner.width) // 2, top), banner)
        if gen["captions"]:
            cap = caption_at(t)
            if cap is not None:
                frame.paste(cap, (left + (box_w - cap.width) // 2, caption_y - cap.height // 2), cap)
        return np.asarray(frame)

    audio = voice
    if music_clip is not None:
        audio = CompositeAudioClip([voice, music_clip])
    clip = VideoClip(make_frame, duration=voice.duration).with_audio(audio)
    clip.write_videofile(
        video_path, fps=24, codec="libx264", audio_codec="aac", logger=None,
        ffmpeg_params=["-pix_fmt", "yuv420p", "-crf", "20", "-preset", "veryfast", "-movflags", "+faststart"],
    )
    clip.close()


def create_video_draft(cfg, trigger="Manual", custom_prompt=None, headline_override=None):
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    results = {}
    try:
        return build_draft(cfg, run_id, results, trigger, custom_prompt=custom_prompt, headline_override=headline_override)
    except Exception as e:
        record_run(run_id, trigger=trigger, steps=results, outcome="failed", error=str(e)[:300])
        raise


def build_draft(cfg, run_id, results, trigger, custom_prompt=None, headline_override=None):
    ensure_bg_image()
    queue = load_json(QUEUE_FILE, [])
    past_titles = [item["title"] for item in queue[-10:]]
    if headline_override:
        headline = headline_override
    else:
        seen = drafted_headlines() + past_titles
        headline = fetch_latest_headline(cfg, seen_titles=seen)
    results["Fetch news"] = headline


    gen = gen_settings(cfg)
    pkg = generate_package(cfg, headline, past_titles, gen, custom_prompt=custom_prompt)
    script = pkg["script"]
    results["Write script"] = f"{cfg['provider']}: {len(script.split())} words"
    ts = run_id
    os.makedirs("drafts", exist_ok=True)
    audio_path = f"drafts/voice_{ts}.mp3"
    video_path = f"drafts/short_{ts}.mp4"

    words = synthesize_voice(script, audio_path, rate_pct=gen.get("voice_rate", 0))
    audio = AudioFileClip(audio_path)
    results["Voiceover"] = f"{audio.duration:.0f}s of narration"
    if not words:
        words = even_word_times(script, audio.duration)
    start, end = speech_bounds(audio) if gen["trim_silence"] else (0.0, audio.duration)
    end = min(end, start + 58)
    voice = audio.subclipped(start, end)
    words = [(a - start, b - start, w) for a, b, w in words if a - start < voice.duration and b > start]

    music_clip = None
    music_path = os.path.join("music", gen["music"])
    if gen["music"] != GEN_DEFAULTS["music"] and os.path.exists(music_path):
        music_clip = AudioFileClip(music_path).with_effects(
            [AudioLoop(duration=voice.duration), MultiplyVolume(gen["music_volume"] / 100)]
        )

    photos = []
    if gen.get("photos"):
        queries = pkg.get("image_queries") or ([] if gen.get("lenses") else [q for q in [pkg["keyword"]] if q])
        if not cfg.get("pexels_key"):
            results["Photos"] = "skipped: no Pexels API key (Tab 1)"
        elif queries:
            try:
                photos = fetch_photos(cfg["pexels_key"], queries, math.ceil(voice.duration / max(1, int(gen["cut_every"]))))
                results["Photos"] = f"{len(photos)} photos from {len(queries)} searches"
            except Exception as e:
                results["Photos"] = f"skipped: {e}"
    notes = []
    if gen.get("lenses"):
        notes.append("Analysis of public reporting. Allegations are unproven unless a court has ruled.")
    if notes:
        pkg["description"] = (pkg["description"] + "\n\n" + " ".join(notes)).strip()

    render_short(video_path, voice, words, pkg["hook"], gen, music_clip, photos)
    voice.close()
    audio.close()
    if music_clip is not None:
        music_clip.close()
    results["Render video"] = video_path

    draft = {
        "id": ts,
        "title": pkg["title"],
        "script": script,
        "description": pkg["description"],
        "hashtags": pkg["hashtags"],
        "hook": pkg["hook"],
        "headline": headline,
        "video_path": video_path,
        "status": "Pending Review",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "youtube_url": "",
    }
    queue = load_json(QUEUE_FILE, [])
    queue.insert(0, draft)
    save_json(QUEUE_FILE, queue)
    record_run(run_id, trigger=trigger, steps=results)
    return draft


def record_run(run_id, **changes):
    runs = load_json(RUNS_FILE, [])
    run = next((r for r in runs if r["id"] == run_id), None)
    if run is None:
        run = {"id": run_id, "trigger": "Earlier draft", "steps": {}, "outcome": "review", "error": ""}
        runs.append(run)
    run.update(changes)
    save_json(RUNS_FILE, runs[-200:])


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
    record_run(ts, trigger=trigger)

def even_word_times(script, duration):
    tokens = script.split()
    step = duration / max(len(tokens), 1)
    return [(i * step, (i + 1) * step, w) for i, w in enumerate(tokens)]


def speech_bounds(audio, pad_start=0.05, pad_end=0.25):
    # Where speech starts and ends, so dead air at the start and end is cut
    rate = int(audio.fps)  # decode at the file's own rate; other rates can give wrong levels
    sound = audio.to_soundarray(fps=rate)
    level = np.abs(sound).max(axis=1) if sound.ndim == 2 else np.abs(sound)
    loud = np.where(level > max(0.005, 0.05 * level.max()))[0]
    if loud.size == 0:
        return 0.0, audio.duration
    return max(0.0, loud[0] / rate - pad_start), min(audio.duration, loud[-1] / rate + pad_end)


def load_font(size):
    for name in ("DejaVuSans-Bold.ttf", "arialbd.ttf", "Arial Bold.ttf", "LiberationSans-Bold.ttf", "Helvetica.ttc"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size)
    except TypeError:
        return ImageFont.load_default()


def wrap_words(words, font, max_w):
    space = font.getlength(" ")
    lines, cur, curw = [], [], 0
    for i, w in enumerate(words):
        wl = font.getlength(w)
        if cur and curw + space + wl > max_w:
            lines.append(cur)
            cur, curw = [], 0
        curw += wl + (space if cur else 0)
        cur.append((i, w, wl))
    if cur:
        lines.append(cur)
    return lines, space


def caption_image(words, active, font, max_w):
    lines, space = wrap_words(words, font, max_w)
    line_h = int(font.size * 1.3)
    img = Image.new("RGBA", (max_w + 40, line_h * len(lines) + 20), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    for li, line in enumerate(lines):
        x = (img.width - (sum(w for _, _, w in line) + space * (len(line) - 1))) / 2
        for i, word, wl in line:
            d.text((x, 10 + li * line_h), word, font=font, fill=(255, 216, 77) if i == active else "white",
                   stroke_width=7, stroke_fill="black")
            x += wl + space
    return img


def hook_image(text, max_w):
    font = load_font(64)
    lines, space = wrap_words(text.split(), font, max_w - 60)
    line_h = int(font.size * 1.3)
    img = Image.new("RGBA", (max_w, line_h * len(lines) + 50), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, img.width - 1, img.height - 1), radius=26, fill=(255, 216, 77, 245))
    for li, line in enumerate(lines):
        x = (img.width - (sum(w for _, _, w in line) + space * (len(line) - 1))) / 2
        for _, word, wl in line:
            d.text((x, 25 + li * line_h), word, font=font, fill=(20, 20, 30))
            x += wl + space
    return img


PALETTES = [
    ((26, 22, 64), (88, 60, 200)), ((12, 40, 64), (0, 150, 170)), ((60, 20, 50), (220, 80, 110)),
    ((20, 48, 40), (60, 170, 110)), ((55, 35, 15), (230, 150, 40)), ((22, 22, 30), (90, 100, 140)),
]


def scene_background(index, big_w, big_h):
    top, bottom = PALETTES[index % len(PALETTES)]
    y = np.linspace(0, 1, big_h)[:, None, None]
    arr = np.broadcast_to(np.array(top) * (1 - y) + np.array(bottom) * y, (big_h, big_w, 3)).astype(np.uint8)
    img = Image.fromarray(arr)
    cx = [0.25, 0.75, 0.5, 0.2, 0.8, 0.5][index % 6] * big_w
    cy = [0.3, 0.65, 0.5, 0.75, 0.25, 0.4][index % 6] * big_h
    r = big_w * 0.55
    ImageDraw.Draw(img, "RGBA").ellipse((cx - r, cy - r, cx + r, cy + r), fill=(255, 255, 255, 20))
    return img


def publish_to_youtube(draft, privacy="public"):
    yt = get_youtube_client()
    wanted = load_json(CONFIG_FILE, DEFAULT_CONFIG).get("channel_id", "").strip()
    mine = [c["id"] for c in yt.channels().list(part="id", mine=True).execute().get("items", [])]
    if wanted and wanted not in mine:
        raise ValueError("The signed-in Google account is on a different channel. Delete token.json and sign in again, choosing your channel.")
    body = {
        "snippet": {
            "title": strip_avatar(draft["title"]) or draft["title"],
            "description": f"{draft.get('description') or draft['script']}\n\n#Crazy #Fun #Shorts",
            "categoryId": "28",
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(draft["video_path"])
    try:
        res = yt.videos().insert(part="snippet,status", body=body, media_body=media).execute()
    finally:
        fd = getattr(media, "_fd", None)
        if fd is not None:
            fd.close()
    return f"https://youtube.com/shorts/{res['id']}"


def iso_duration_seconds(value):
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", value or "")
    if not m:
        return None
    h, mi, sec = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + sec


def sync_youtube_shorts(limit=100):
    # Reads the channel's uploads (works for private and unlisted too) and keeps
    # videos up to 3 minutes long, which is the Shorts length limit.
    yt = get_youtube_client()
    wanted = load_json(CONFIG_FILE, DEFAULT_CONFIG).get("channel_id", "").strip()
    channels = yt.channels().list(part="id,contentDetails", mine=True).execute().get("items", [])
    if wanted:
        channels = [c for c in channels if c["id"] == wanted]
    if not channels:
        raise ValueError("The signed-in Google account is not on the channel set in Tab 2. Delete token.json and sign in again.")
    uploads = channels[0]["contentDetails"]["relatedPlaylists"]["uploads"]

    ids, token = [], None
    while len(ids) < limit:
        page = yt.playlistItems().list(
            part="contentDetails", playlistId=uploads, maxResults=50, pageToken=token
        ).execute()
        ids += [i["contentDetails"]["videoId"] for i in page.get("items", [])]
        token = page.get("nextPageToken")
        if not token:
            break
    ids = ids[:limit]

    videos = []
    for start in range(0, len(ids), 50):
        batch = yt.videos().list(
            part="snippet,contentDetails,status,statistics", id=",".join(ids[start:start + 50])
        ).execute()
        for v in batch.get("items", []):
            seconds = iso_duration_seconds(v["contentDetails"].get("duration"))
            if seconds is None or seconds > SHORTS_MAX_SECONDS:
                continue
            thumbs = v["snippet"].get("thumbnails", {})
            videos.append({
                "id": v["id"],
                "title": v["snippet"]["title"],
                "published": v["snippet"]["publishedAt"][:10],
                "privacy": v["status"]["privacyStatus"],
                "seconds": seconds,
                "views": int(v.get("statistics", {}).get("viewCount", 0)),
                "thumb": (thumbs.get("default") or {}).get("url", ""),
            })
    data = {"synced_at": datetime.now().strftime("%Y-%m-%d %H:%M"), "videos": videos}
    save_json(VIDEOS_FILE, data)
    return data


def remove_draft_files(item):
    # Only ever deletes files inside the drafts folder, never your original videos
    root = os.path.abspath("drafts") + os.sep
    failed = []
    for path in (item.get("video_path", ""), os.path.join("drafts", f"voice_{item['id']}.mp3")):
        if path and os.path.abspath(path).startswith(root) and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                failed.append(path)
    return failed


def archive_posted(item):
    # After a successful upload: keep a short history record, delete the draft files, drop it from the queue
    record_run(
        item["id"], outcome="posted", error="", title=item.get("title", ""),
        youtube_url=item.get("youtube_url", ""), headline=item.get("headline", ""),
        source_file=item.get("source_file", ""),
    )
    failed = remove_draft_files(item)
    save_json(QUEUE_FILE, [q for q in load_json(QUEUE_FILE, []) if q["id"] != item["id"]])
    return failed


def posted_sources():
    return {r["source_file"] for r in load_json(RUNS_FILE, []) if r.get("outcome") == "posted" and r.get("source_file")}


def delete_activity(activity_id):
    # Removes the history record, any queue entry and the local draft files.
    # Source videos and anything already on YouTube are left alone.
    for name in (f"short_{activity_id}.mp4", f"import_{activity_id}.mp4", f"voice_{activity_id}.mp3"):
        path = os.path.join("drafts", name)
        if os.path.exists(path):
            os.remove(path)
    queue = load_json(QUEUE_FILE, [])
    save_json(QUEUE_FILE, [q for q in queue if q["id"] != activity_id])
    runs = load_json(RUNS_FILE, [])
    save_json(RUNS_FILE, [r for r in runs if r["id"] != activity_id])


# --- Snyk-inspired look ---
THEME_CSS = """
<style>
:root {
  --bg: #12111F; --surface: #1B1A31; --surface-2: #232144; --border: #2F2D52;
  --text: #EDEDF7; --muted: #9A98B8; --accent: #7B6EF0; --accent-hover: #8F84F5;
  --critical: #F0616D; --medium: #F2A93B; --ok: #3CCB8C; --low: #9A98B8;
}
.stApp { background: var(--bg); color: var(--text); }
[data-testid="stHeader"] { background: transparent; }
.block-container { max-width: 1180px; padding-top: 1.6rem; }
h2, h3, [data-testid="stSubheader"] { letter-spacing: -0.01em; font-weight: 650; }

.pill { display: inline-block; padding: 2px 10px; border-radius: 4px; font-size: 0.78rem; font-weight: 700; }
.pill.review { background: rgba(242,169,59,.16); color: var(--medium); }
.pill.posted { background: rgba(60,203,140,.16); color: var(--ok); }
.pill.failed { background: rgba(240,97,109,.16); color: var(--critical); }
.pill.rejected { background: rgba(154,152,184,.18); color: var(--low); }

.act { display: flex; align-items: center; gap: 14px; padding: 9px 4px; border-bottom: 1px solid var(--border); }
.act .pill { min-width: 112px; text-align: center; }
.act-time { color: var(--muted); font-size: 0.85rem; min-width: 128px; }
.act-trig { color: var(--muted); font-size: 0.85rem; min-width: 96px; }
.act .thumb { width: 64px; height: 44px; border-radius: 4px; object-fit: cover; background: var(--surface-2); flex: none; }
.act-title a { color: var(--text); text-decoration: none; }
.act a.studio { color: var(--muted); font-size: 0.82rem; margin-left: 8px; }
.act-title a:hover { color: var(--accent-hover); }
.act-title { flex: 1; font-weight: 550; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

.stTabs [data-baseweb="tab-list"] { gap: 6px; border-bottom: 1px solid var(--border); }
.stTabs [data-baseweb="tab"] { height: 46px; padding: 0 18px; color: var(--muted); font-weight: 600; }
.stTabs [aria-selected="true"] { color: #fff; }
.stTabs [data-baseweb="tab-highlight"] { background: var(--accent); height: 3px; }

[data-testid="stExpander"] { background: var(--surface); border: 1px solid var(--border); border-radius: 8px; }
[data-testid="stBaseButton-secondary"], [data-testid="stBaseButton-secondary"]:focus {
  background: var(--surface-2); border: 1px solid var(--border); color: var(--text); border-radius: 6px; font-weight: 600; }
[data-testid="stBaseButton-secondary"]:hover { border-color: var(--accent-hover); color: #fff; }
[data-testid="stBaseButton-primary"] { background: var(--accent); border: 1px solid var(--accent);
  color: #fff; border-radius: 6px; font-weight: 650; }
[data-testid="stBaseButton-primary"]:hover { background: var(--accent-hover); border-color: var(--accent-hover); }
[data-baseweb="input"], [data-baseweb="textarea"], [data-baseweb="select"] > div {
  background: var(--bg) !important; border-radius: 6px; }
hr { border-color: var(--border); }
/* Make text readable whichever Streamlit theme is active */
.stApp { color-scheme: dark; }
[data-testid="stWidgetLabel"], [data-testid="stWidgetLabel"] p,
[data-testid="stCheckbox"] label p, [data-testid="stRadio"] label p,
[data-testid="stMarkdownContainer"] p, [data-testid="stExpander"] summary p { color: var(--text) !important; }
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] p { color: var(--muted) !important; }
textarea, input { color: var(--text) !important; -webkit-text-fill-color: var(--text) !important; caret-color: var(--text); }
[data-baseweb="textarea"], [data-baseweb="textarea"] textarea, [data-baseweb="input"] input,
[data-baseweb="input"] > div { background: var(--bg) !important; }
[data-baseweb="select"] div, [data-baseweb="select"] span, [data-baseweb="select"] svg { color: var(--text) !important; fill: var(--text) !important; }
.stTabs [data-baseweb="tab"] p { color: inherit !important; }
[data-testid="stTextAreaRootElement"], [data-testid="stTextInputRootElement"], [data-testid="stNumberInputContainer"],
[data-testid="stSelectbox"] [data-baseweb="select"] > div, [data-testid="stMultiSelect"] [data-baseweb="select"] > div,
[data-testid="stFileUploaderDropzone"] { background: var(--bg) !important; border: 1px solid var(--border) !important; }
[data-testid="stSelectbox"] [data-baseweb="select"] div { background-color: var(--bg) !important; }
[data-testid="stSelectbox"] [data-baseweb="select"] > div { border: 1px solid var(--border) !important; }
[data-testid="stSelectbox"] [role="group"], [data-testid="stMultiSelect"] [role="group"] {
  background-color: var(--bg) !important; border: 1px solid var(--border) !important; }
[data-testid="stSelectbox"] [role="group"] *, [data-testid="stMultiSelect"] [role="group"] * { color: var(--text) !important; }
@media (max-width: 760px) { .act .thumb { display: none; } .act-time, .act-trig { display: none; } }
</style>
"""

STATUS = {
    "review": "Awaiting review", "posted": "Posted", "failed": "Failed", "rejected": "Rejected",
}


def pill(outcome):
    cls = outcome if outcome in STATUS else "rejected"
    return f'<span class="pill {cls}">{html.escape(STATUS.get(outcome, outcome))}</span>'


PRIVACY_PILL = {"public": "posted", "unlisted": "review", "private": "rejected"}


def short_row_html(v, from_console):
    link = f"https://youtube.com/shorts/{html.escape(v['id'])}"
    thumb = f'<img class="thumb" src="{html.escape(v.get("thumb", ""))}" alt="">' if v.get("thumb", "") else '<span class="thumb"></span>'
    privacy = v["privacy"]
    tag = '<span class="pill review" style="background:rgba(123,110,240,.18);color:#A79EFA">From console</span>' if from_console else ""
    return (
        f'<div class="act">{thumb}'
        f'<span class="pill {PRIVACY_PILL.get(privacy, "rejected")}">{html.escape(privacy.capitalize())}</span>'
        f'<span class="act-time">{html.escape(v["published"])}</span>'
        f'<span class="act-trig">{v["views"]:,} views, {v["seconds"]}s</span>'
        f'<span class="act-title"><a href="{link}" target="_blank" rel="noopener">{html.escape(v["title"])}</a></span>{tag}'
        f'<a class="studio" href="https://studio.youtube.com/video/{html.escape(v["id"])}/analytics/tab-overview/period-default" target="_blank" rel="noopener">Analytics</a></div>'
    )


def collect_runs():
    runs = load_json(RUNS_FILE, [])
    drafts = {q["id"]: q for q in load_json(QUEUE_FILE, [])}
    known = {r["id"] for r in runs}
    runs += [
        {"id": i, "trigger": "Earlier draft", "steps": {}, "error": "",
         "outcome": "posted" if q.get("youtube_url") else "review"}
        for i, q in drafts.items()
        if i not in known
    ]
    return runs, drafts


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
                elif chosen in posted_sources():
                    pass  # already posted; nothing new to queue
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


start_scheduler()

CHANNEL_RE = re.compile(r"UC[\w-]{22}")


def reset_connection(auto_sign_in=True):
    st.session_state.channel_ok = None
    st.session_state.synced = False
    st.session_state.auth_tried = not auto_sign_in


def config_panel(cfg):
    st.subheader("YouTube channel")
    typed = st.text_input(
        "YouTube Channel ID",
        value=cfg.get("channel_id", ""),
        placeholder="UCxxxxxxxxxxxxxxxxxxxxxx",
        help="YouTube Studio > Settings > Channel > Advanced settings > Channel ID",
        key="cfg_channel_id",
    )
    if st.button("Save channel ID", key="cfg_save_channel", type="primary"):
        value = typed.strip()
        if not CHANNEL_RE.fullmatch(value):
            st.error("A channel ID starts with UC and is 24 characters long. Copy it from YouTube Studio > Settings > Channel > Advanced settings.")
        else:
            cfg["channel_id"] = value
            save_json(CONFIG_FILE, cfg)
            st.session_state.pop("auth_error", None)
            reset_connection()
            st.rerun()

    st.subheader("Google sign-in")
    if not cfg.get("channel_id"):
        st.caption("Save your channel ID first, then sign in.")
        return
    creds = load_saved_creds()
    if creds is None:
        if not os.path.exists("client_secrets.json"):
            st.warning("client_secrets.json is missing. In Google Cloud Console, create an OAuth client of type Desktop app, download it and save it in the project folder.")
        if st.session_state.get("auth_error"):
            st.error(st.session_state.auth_error)
        if st.button("Sign in with Google", key="cfg_sign_in", disabled=not os.path.exists("client_secrets.json")):
            try:
                with st.spinner("Waiting for Google sign-in in your browser (up to 3 minutes)..."):
                    sign_in_to_google()
                st.session_state.pop("auth_error", None)
                reset_connection()
            except Exception as e:
                st.session_state.auth_error = f"Sign-in failed: {e}"
            st.rerun()
        return

    mine = st.session_state.get("my_channels", [])
    if st.session_state.get("auth_error"):
        st.error(st.session_state.auth_error)
    if st.session_state.get("channel_ok"):
        name = next((t for i, t in mine if i == cfg["channel_id"]), cfg["channel_id"])
        st.success(f"Signed in. Connected to {name}.")
    elif mine:
        st.warning("You are signed in to a different channel than the ID above.")
        for cid, title in mine:
            if st.button(f"Use {title} ({cid})", key=f"cfg_use_{cid}"):
                cfg["channel_id"] = cid
                save_json(CONFIG_FILE, cfg)
                reset_connection()
                st.rerun()
    if st.button("Sign out of Google", key="cfg_sign_out"):
        if os.path.exists("token.json"):
            os.remove("token.json")
        st.session_state.pop("my_channels", None)
        reset_connection(auto_sign_in=False)
        st.rerun()

def render_semireal_scene(cfg, scene_prompt, w, h):
    if cfg.get("gemini_key"):
        try:
            client = genai.Client(api_key=cfg["gemini_key"])
            img_prompt = (
                f"Semi-realistic editorial illustration background, vertical 9:16 composition, "
                f"soft depth of field, warm key light and cool rim light, no text or watermarks: {scene_prompt}"
            )
            resp = client.models.generate_images(
                model="imagen-3.0-generate-002",
                prompt=img_prompt,
                config={"number_of_images": 1, "aspect_ratio": "9:16"},
            )
            raw = resp.generated_images[0].image.image_bytes
            return Image.open(BytesIO(raw)).convert("RGB").resize((w, h), Image.Resampling.LANCZOS)
        except Exception:
            logging.exception("Semi-real image generation failed; using painted backdrop fallback")

    base = scene_background(random.randint(0, len(PALETTES) - 1), w, h).convert("RGBA")
    d = ImageDraw.Draw(base, "RGBA")
    # Perspective stage floor + subtle bokeh lights for semi-real depth
    d.polygon([(0, int(h * 0.62)), (w, int(h * 0.62)), (w, h), (0, h)], fill=(18, 20, 32, 210))
    for _ in range(18):
        bx = random.randint(40, w - 40)
        by = random.randint(int(h * 0.14), int(h * 0.58))
        br = random.randint(24, 95)
        d.ellipse((bx - br, by - br, bx + br, by + br), fill=(255, 232, 185, random.randint(14, 34)))
    return base.convert("RGB")


def random_avatar_spec(side):
    rng = random.Random()
    skins = [(242, 205, 172), (214, 162, 122), (146, 98, 68), (248, 220, 198)]
    suits = [(34, 52, 92), (96, 36, 44), (44, 72, 62), (62, 52, 84)]
    hairs = [(36, 28, 24), (128, 128, 134), (142, 88, 42), (212, 186, 132)]
    ties = [(210, 56, 56), (48, 118, 214), (228, 174, 42)]
    return {
        "side": side,
        "skin": rng.choice(skins),
        "suit": rng.choice(suits),
        "hair": rng.choice(hairs),
        "tie": rng.choice(ties),
        "glasses": rng.choice([True, False]),
        "hair_style": rng.choice(["pompadour", "parted", "tuft"]),
        "brow_slant": -1 if side == "A" else 1,
    }


def draw_cartoon_avatar(spec, speaking=False, mouth_open=0.0, size=430):
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    cx = size // 2
    ink = (18, 18, 24, 255)
    outline = 6

    # Exaggerated editorial-cartoon shoulders & suit
    d.rounded_rectangle((46, 268, size - 46, size + 20), radius=76, fill=spec["suit"], outline=ink, width=outline)
    d.polygon([(cx - 44, 268), (cx + 44, 268), (cx, 356)], fill=(245, 245, 250))
    d.polygon([(cx - 14, 284), (cx + 14, 284), (cx + 22, 386), (cx, 412), (cx - 22, 386)], fill=spec["tie"], outline=ink)

    # Oversized caricature head
    head_box = (88, 66, size - 88, 294)
    d.ellipse(head_box, fill=spec["skin"], outline=ink, width=outline)

    # Hair silhouette
    if spec["hair_style"] == "pompadour":
        d.chord((76, 28, size - 68, 152), 180, 360, fill=spec["hair"], outline=ink, width=outline)
    elif spec["hair_style"] == "parted":
        d.pieslice((84, 54, size - 84, 172), 180, 360, fill=spec["hair"], outline=ink, width=outline)
    else:
        d.polygon([(cx - 34, 70), (cx, 24), (cx + 38, 68)], fill=spec["hair"], outline=ink, width=outline)

    # Eyes looking toward the opponent
    gaze = 9 if spec["side"] == "A" else -9
    for ex in (cx - 46, cx + 46):
        d.ellipse((ex - 20, 148, ex + 20, 188), fill=(255, 255, 255), outline=ink, width=4)
        d.ellipse((ex - 8 + gaze, 160, ex + 8 + gaze, 176), fill=ink)
        if spec["glasses"]:
            d.rounded_rectangle((ex - 27, 142, ex + 27, 194), radius=8, outline=ink, width=4)

    # Expressive political-cartoon eyebrows
    tilt = spec["brow_slant"] * (12 if speaking else 6)
    d.line((cx - 72, 134 - tilt, cx - 22, 134 + tilt), fill=spec["hair"], width=9)
    d.line((cx + 22, 134 + tilt, cx + 72, 134 - tilt), fill=spec["hair"], width=9)

    # Prominent caricature nose
    nose_dir = 18 if spec["side"] == "A" else -18
    d.polygon([(cx, 168), (cx + nose_dir, 206), (cx - nose_dir // 3, 212)], fill=spec["skin"], outline=ink)

    # Animated mouth
    open_px = int(6 + 24 * mouth_open) if speaking else 4
    d.rounded_rectangle((cx - 36, 228, cx + 36, 228 + open_px), radius=10, fill=(92, 24, 30), outline=ink, width=4)
    return img


def summary_pill_image(text, max_w):
    font = load_font(34)
    lines, space = wrap_words(text.split(), font, max_w - 48)
    line_h = int(font.size * 1.28)
    img = Image.new("RGBA", (max_w, line_h * len(lines) + 28), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, img.width - 1, img.height - 1), radius=20, fill=(14, 16, 28, 205),
                        outline=(255, 216, 77, 190), width=3)
    for li, line in enumerate(lines):
        x = (img.width - (sum(w for _, _, w in line) + space * (len(line) - 1))) / 2
        for _, word, wl in line:
            d.text((x, 14 + li * line_h), word, font=font, fill=(242, 244, 252))
            x += wl + space
    return img


def build_pending_cb(run_cfg, headline=None, skip_current=False):
    try:
        skip = list(st.session_state.get("skipped_headlines", []))
        current = (st.session_state.get("pending_prompt") or {}).get("headline", "")
        if skip_current and current:
            skip.append(current)
        pending = prepare_draft_prompt(run_cfg, headline=headline, skip=skip)
        used = {t.strip().lower() for t in drafted_headlines() + skip}
        if skip_current and pending["headline"].strip().lower() in used:
            st.session_state["pending_notice"] = ("warning", "No more unused headlines in your feeds. Add more feeds or wait for new stories.")
            return
        st.session_state["skipped_headlines"] = skip
        st.session_state["pending_prompt"] = pending
        st.session_state["pending_prompt_text"] = pending["prompt"]
        verb = "Skipped. Now using" if skip_current else "Prompt built for"
        st.session_state["pending_notice"] = ("success", f"{verb}: {pending['headline']}")
    except Exception as e:
        st.session_state["pending_notice"] = ("error", f"Could not build draft prompt: {e}")


# --- Streamlit Control Console UI ---
st.set_page_config(page_title="YouTube AI Console", page_icon="▶", layout="wide")
st.markdown(THEME_CSS, unsafe_allow_html=True)
cfg = {**DEFAULT_CONFIG, **load_json(CONFIG_FILE, {})}
st.title("YouTube AI Console")
st.caption("Scheduler on, daily at " + str(cfg.get("post_time", "")) if cfg.get("auto_generate") else "Scheduler off")

# --- Launch gate: channel ID and Google sign-in come first ---
channel_saved = (cfg.get("channel_id") or "").strip()
creds_now = load_saved_creds() if channel_saved else None
if creds_now and st.session_state.get("channel_ok") is None:
    try:
        mine_now = my_channels()
        st.session_state.my_channels = mine_now
        st.session_state.channel_ok = channel_saved in [c[0] for c in mine_now]
        st.session_state.pop("auth_error", None)
    except Exception as e:
        st.session_state.channel_ok = False
        st.session_state.auth_error = f"Could not verify your channel: {e}"
if not st.session_state.get("channel_ok"):
    if channel_saved and creds_now is None and not st.session_state.get("auth_tried") and os.path.exists("client_secrets.json"):
        st.session_state.auth_tried = True
        try:
            with st.spinner("Waiting for Google sign-in in your browser (up to 3 minutes)..."):
                sign_in_to_google()
            signed_in = True
        except Exception as e:
            st.session_state.auth_error = f"Sign-in failed: {e}"
            signed_in = False
        if signed_in:
            reset_connection()
            st.rerun()
    st.markdown("### Connect your YouTube channel")
    st.caption("Step 1: enter your channel ID. Step 2: sign in with Google. Your Shorts load as soon as you are connected.")
    config_panel(cfg)
    st.stop()

# Connected: load the channel's Shorts once per session
if not st.session_state.get("synced"):
    st.session_state.synced = True
    try:
        with st.spinner("Loading your Shorts from YouTube..."):
            sync_youtube_shorts()
        st.session_state.pop("sync_error", None)
    except Exception as e:
        st.session_state.sync_error = str(e)


tab1, tab2, tab3 = st.tabs([
    "1. Config",
    "2. Schedule & Video",
    "3. Review & Approval Queue",
])

with tab1:
    st.subheader("AI script engine")
    provider = st.radio("Select AI Provider", ["Gemini", "Claude"], index=0 if cfg["provider"] == "Gemini" else 1)
    gemini_key = st.text_input("Gemini API Key", value=cfg["gemini_key"], type="password")
    claude_key = st.text_input("Claude (Anthropic) API Key", value=cfg["claude_key"], type="password")
    pexels_key = st.text_input(
        "Pexels API Key (free at pexels.com/api, used for real photo backgrounds)",
        value=cfg.get("pexels_key", ""), type="password",
    )
    if st.button("Save AI Settings"):
        cfg.update({"provider": provider, "gemini_key": gemini_key, "claude_key": claude_key, "pexels_key": pexels_key})
        save_json(CONFIG_FILE, cfg)
        st.success(f"Saved {provider} configuration.")

    st.divider()
    config_panel(cfg)

with tab2:
    st.subheader("Daily Draft Schedule")
    existing_feeds = "\n".join(parse_rss_urls(cfg))
    rss_text = st.text_area(
        "AI News RSS Feed URLs (one per line)",
        value=existing_feeds,
        height=110,
        help="Checked top to bottom; picks the first headline not already drafted. NPR, Google News and BBC are pre-filled.",
    )
    rss_urls = [line.strip() for line in rss_text.splitlines() if line.strip()]
    rss_url = rss_urls[0] if rss_urls else ""
    post_time = st.text_input("Daily Auto-Draft Time (HH:MM, 24-hour)", value=cfg["post_time"])
    auto_gen = st.checkbox("Enable Daily Auto-Generation into Review Queue", value=cfg["auto_generate"])

    st.markdown("**Video source**")
    source = st.radio(
        "Where should the video come from?",
        ["Generate with AI", "Use an existing video"],
        index=1 if cfg.get("video_source") == "existing" else 0,
    )
    gen_new = gen_settings(cfg)
    if source == "Generate with AI":
        st.markdown("**Auto-generation options (YouTube Shorts & TikTok)**")
        st.caption("Saved with the schedule below and used both when building draft prompts and during scheduled runs.")
        music_files = sorted(os.path.basename(p) for p in glob.glob("music/*") if p.lower().endswith(MUSIC_EXT))
        music_choices = [GEN_DEFAULTS["music"]] + music_files
        platforms = list(SAFE_ZONES)
        angles = list(ANGLES)
        ctas = list(CTA_STYLES)

        left_col, right_col = st.columns(2)
        with left_col:
            st.markdown("**1. Platform & Idea**")
            gen_new["platform"] = st.selectbox(
                "Safe-zone preset",
                platforms,
                index=platforms.index(gen_new["platform"]) if gen_new["platform"] in platforms else 0,
                key="gen_platform",
            )
            gen_new["angle"] = st.selectbox(
                "Story angle",
                angles,
                index=angles.index(gen_new["angle"]) if gen_new["angle"] in angles else 0,
                key="gen_angle",
            )
            st.markdown("**Accountability lens**")
            gen_new["who_benefits"] = st.checkbox(
                "Explain who benefits and who pays",
                value=gen_new["who_benefits"],
                key="gen_who",
            )
            gen_new["lenses"] = st.multiselect(
                "Check whether the story could involve",
                list(LENS_DEFINITIONS),
                default=[l for l in gen_new["lenses"] if l in LENS_DEFINITIONS],
                key="gen_lenses",
            )
            st.caption("Worded as allegations. Nobody is called guilty unless a court has ruled. Read the draft before posting.")
            st.markdown("**2. Hook & Retention**")
            gen_new["hook_first"] = st.checkbox(
                "Open under 9 words with tension or promise (no greeting)",
                value=gen_new["hook_first"],
                key="gen_hook_first",
            )
            gen_new["hook_banner"] = st.checkbox(
                "Show hook banner on frame 1 (first 2.5s)",
                value=gen_new["hook_banner"],
                key="gen_hook_banner",
            )
            gen_new["pattern_interrupt"] = st.checkbox(
                "Add a re-hook twist around seconds 5–7",
                value=gen_new["pattern_interrupt"],
                key="gen_interrupt",
            )
            st.markdown("**3. Script & Ending**")
            gen_new["seconds"] = st.slider(
                "Target length (seconds)", 10, 58, max(10, int(gen_new["seconds"])), key="gen_seconds"
            )

            gen_new["cta_style"] = st.selectbox(
                "Ending style",
                ctas,
                index=ctas.index(gen_new["cta_style"]) if gen_new["cta_style"] in ctas else 0,
                key="gen_cta",
            )
        with right_col:
            st.markdown("**4. Visuals & Captions**")
            gen_new["photos"] = st.checkbox(
                "Use real stock photos as backgrounds (Pexels)",
                value=gen_new["photos"],
                key="gen_photos",
            )
            if gen_new["photos"] and not cfg.get("pexels_key"):
                st.caption("Add a free Pexels API key in Tab 1, otherwise colour backgrounds are used.")
            gen_new["safe_zone"] = st.checkbox(
                "Enforce 9:16 platform safe zone (1080 x 1920)",
                value=gen_new["safe_zone"],
                key="gen_safe",
            )
            gen_new["captions"] = st.checkbox(
                "Burn in active-word captions",
                value=gen_new["captions"],
                key="gen_captions",
            )
            gen_new["max_caption_words"] = st.selectbox(
                "Words per caption pop-in",
                [2, 3, 4],
                index=[2, 3, 4].index(int(gen_new["max_caption_words"])) if int(gen_new["max_caption_words"]) in [2, 3, 4] else 0,
                key="gen_cap_words",
            )
            gen_new["cut_every"] = st.slider(
                "Visual change every (seconds)", 2, 5, int(gen_new["cut_every"]), key="gen_cut"
            )
            st.markdown("**5. Voice & Audio**")
            gen_new["voice_rate"] = st.slider(
                "Voiceover speed adjustment (%)", -5, 20, int(gen_new["voice_rate"]), key="gen_voice_rate"
            )
            gen_new["trim_silence"] = st.checkbox(
                "Trim leading and trailing silence",
                value=gen_new["trim_silence"],
                key="gen_trim",
            )
            gen_new["music"] = st.selectbox(
                "Background music",
                music_choices,
                index=music_choices.index(gen_new["music"]) if gen_new["music"] in music_choices else 0,
                key="gen_music",
            )
            gen_new["music_volume"] = st.slider(
                "Music volume (%)", 5, 25, int(gen_new["music_volume"]), key="gen_music_vol"
            )
            st.markdown("**6. Search & Feedback Loop**")
            gen_new["keyword"] = st.checkbox(
                "Place main keyword in line 1, title, and description",
                value=gen_new["keyword"],
                key="gen_keyword",
            )
            gen_new["hashtags"] = st.text_input(
                "Niche hashtags (3–5 tags)",
                value=gen_new["hashtags"],
                key="gen_hashtags",
            )
            gen_new["use_performance"] = st.checkbox(
                "Feed top & bottom Shorts into next hook",
                value=gen_new["use_performance"],
                key="gen_perf",
            )

        st.markdown("---")
        st.markdown("**Step A: Generate Draft Prompt**")
        if st.button("Generate Draft Prompt", type="primary", key="generate_prompt_only"):
            run_cfg = {**cfg, "rss_url": rss_url, "rss_urls": rss_urls, "gen": gen_new}
            with st.spinner("Fetching latest RSS headline and building prompt..."):
                try:
                    st.session_state["skipped_headlines"] = []
                    pending = prepare_draft_prompt(run_cfg)
                    st.session_state["pending_prompt"] = pending
                    st.session_state["pending_prompt_text"] = pending["prompt"]
                    st.success("Draft prompt ready below. Review or edit it, then proceed to Step B to render the video.")
                except Exception as e:
                    st.error(f"Could not build draft prompt: {e}")

        pick_cfg = {**cfg, "rss_url": rss_url, "rss_urls": rss_urls, "gen": gen_new}
        with st.expander("Or pick from the top headlines", expanded=False):
            if st.button("Show top headlines", key="load_headlines"):
                with st.spinner("Reading your RSS feeds..."):
                    items, errs = fetch_headline_list(pick_cfg, limit=12, seen_titles=drafted_headlines())
                st.session_state["headline_list"] = items
                st.session_state["headline_errors"] = errs
            items = st.session_state.get("headline_list")
            if items is not None:
                for err in st.session_state.get("headline_errors", []):
                    st.warning(f"Could not read {err}")
                if not items:
                    st.info("No headlines found. Check the feed URLs above.")
                else:
                    labels = [
                        f"{i + 1}. {x['title']} ({x['source']})" + ("  [already drafted]" if x["drafted"] else "")
                        for i, x in enumerate(items)
                    ]
                    choice = st.radio("Top headlines", labels, key="headline_choice")
                    st.button(
                        "Use selected headline",
                        key="use_headline",
                        on_click=build_pending_cb,
                        args=(pick_cfg, items[labels.index(choice)]["title"] if choice in labels else None, False),
                    )

        notice = st.session_state.pop("pending_notice", None)
        if notice:
            getattr(st, notice[0])(notice[1])

        pending = st.session_state.get("pending_prompt")
        if pending:
            st.markdown("**Step B: Review Prompt & Render Draft Video**")
            st.caption(f"Headline: {pending['headline']} (prepared {pending['created_at']})")
            edited_prompt = st.text_area(
                "Draft prompt sent to the AI model",
                height=260,
                key="pending_prompt_text",
            )
            col_render, col_skip, col_clear = st.columns([2, 1.4, 1])
            with col_render:
                if st.button("Render Draft Video for Review", type="primary", key="render_from_prompt"):
                    run_cfg = {**cfg, "rss_url": rss_url, "rss_urls": rss_urls, "gen": gen_new}
                    with st.spinner("Calling AI model, synthesizing voiceover, and rendering 9:16 video..."):
                        try:
                            create_video_draft(
                                run_cfg,
                                trigger="Manual (prompt reviewed)",
                                custom_prompt=edited_prompt,
                                headline_override=pending["headline"],
                            )
                            st.session_state.pop("pending_prompt", None)
                            st.session_state.pop("pending_prompt_text", None)
                            st.session_state["skipped_headlines"] = []
                            st.success("Draft video rendered and queued in Tab 3 for review and approval.")
                        except Exception as e:
                            st.error(f"Render failed: {e}")
            with col_skip:
                st.button(
                    "Skip to next headline",
                    key="skip_headline",
                    on_click=build_pending_cb,
                    args=(pick_cfg, None, True),
                    help="Drops this headline and builds a new prompt from the next unused one. Prompt edits are lost.",
                )
            with col_clear:
                if st.button("Discard Draft Prompt", key="discard_pending_prompt"):
                    st.session_state.pop("pending_prompt", None)
                    st.session_state.pop("pending_prompt_text", None)
                    st.rerun()


    existing_video = cfg.get("existing_video", "")
    existing_title = cfg.get("existing_title", "New video #Shorts")
    convert_9_16 = cfg.get("convert_to_shorts", True)

    if source == "Use an existing video":
        upload = st.file_uploader("Upload an MP4 (or pick one already in the project folder)", type=["mp4"])
        if upload:
            with open(os.path.basename(upload.name), "wb") as f:
                f.write(upload.getbuffer())
        just_uploaded = os.path.basename(upload.name) if upload else None
        videos = sorted(v for v in glob.glob("*.mp4") if v not in posted_sources() or v == just_uploaded)
        if videos:
            preferred = os.path.basename(upload.name) if upload else existing_video
            existing_video = st.selectbox(
                "Existing video",
                videos,
                index=videos.index(preferred) if preferred in videos else 0,
            )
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

    if st.button("Save Schedule"):
        cfg.update({
            "rss_url": rss_url,
            "rss_urls": rss_urls,
            "post_time": post_time,
            "auto_generate": auto_gen,
            "video_source": "existing" if source == "Use an existing video" else "ai",
            "existing_video": existing_video,
            "existing_title": existing_title,
            "convert_to_shorts": convert_9_16,
            "gen": gen_new,
        })
        save_json(CONFIG_FILE, cfg)
        st.success("Schedule saved.")

with tab3:
    st.subheader("Video Automation & Human Approval")

    for old in [q for q in load_json(QUEUE_FILE, []) if q.get("youtube_url")]:
        archive_posted(old)  # drafts posted before this update, or an upload that finished mid-click
    notice = st.session_state.pop("post_notice", None)
    if notice:
        getattr(st, notice[0])(notice[1])

    show_posted = st.checkbox("Show videos I have already posted", value=False, key="show_posted_files")
    local_videos = sorted(v for v in glob.glob("*.mp4") if show_posted or v not in posted_sources())
    if local_videos:
        st.markdown("**Post an existing video from the project folder**")
        chosen = st.selectbox("Video file", local_videos)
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
        st.info("No video drafts yet. Click 'Generate New AI Short Draft Now' in Tab 2.")
    for idx, item in enumerate(queue):
        published = item["status"].startswith("Published")
        with st.expander(
            f"{'🟢' if published else '🟠'} {item['title']} ({item['created_at']})",
            expanded=item["status"].startswith("Pending Review"),
        ):
            st.markdown(pill("posted" if published else "review") + f" &nbsp; {html.escape(item['status'])}", unsafe_allow_html=True)
            c1, c2 = st.columns([1, 2])
            with c1:
                if os.path.exists(item["video_path"]):
                    st.video(item["video_path"])
            with c2:
                new_title = st.text_input("Video Title", value=item["title"], key=f"t_{item['id']}")
                new_script = st.text_area("Script / Description", value=item["script"], height=140, key=f"s_{item['id']}")
                new_desc = st.text_area("YouTube description", value=item["description"], height=90, key=f"d_{item['id']}") if "description" in item else None
                privacy_choice = st.selectbox(
                    "Publish Visibility",
                    ["public", "unlisted", "private"],
                    index=2 if "/import_" in item["video_path"] else 0,
                    key=f"p_{item['id']}",
                )

                b1, b2, b3 = st.columns(3)
                with b1:
                    posted_ok = False
                    if st.button("Approve & Post to YouTube", key=f"app_{item['id']}", disabled=bool(item.get("youtube_url"))):
                        item["title"] = new_title
                        item["script"] = new_script
                        if new_desc is not None:
                            item["description"] = new_desc
                        with st.spinner("Uploading to YouTube..."):
                            try:
                                url = publish_to_youtube(item, privacy=privacy_choice)
                                item["status"] = f"Published ({privacy_choice})"
                                item["youtube_url"] = url
                                failed = archive_posted(item)
                                msg = f"Uploaded! {url} The draft was removed from the queue and the drafts folder."
                                if failed:
                                    msg += f" Could not delete {', '.join(failed)}; remove it by hand."
                                st.session_state["post_notice"] = ("success", msg)
                                posted_ok = True
                            except Exception as e:
                                record_run(item["id"], error=f"Upload failed: {e}"[:300])
                                st.error(f"Upload failed: {e}")
                        if posted_ok:
                            st.rerun()
                with b2:
                    if st.button("Save Edits", key=f"save_{item['id']}"):
                        item["title"] = new_title
                        item["script"] = new_script
                        if new_desc is not None:
                            item["description"] = new_desc
                        save_json(QUEUE_FILE, queue)
                        st.info("Draft edits saved.")
                with b3:
                    if st.button("Reject / Delete", key=f"del_{item['id']}"):
                        if os.path.exists(item["video_path"]):
                            os.remove(item["video_path"])
                        queue.pop(idx)
                        if not item.get("youtube_url"):
                            record_run(item["id"], outcome="rejected")
                        save_json(QUEUE_FILE, queue)
                        st.rerun()
                if item.get("youtube_url"):
                    st.markdown(f"**Live Link:** [{item['youtube_url']}]({item['youtube_url']})")

    st.divider()
    st.markdown("**Published Shorts on YouTube**")
    yt_data = load_json(VIDEOS_FILE, {"synced_at": "", "videos": []})
    if st.button("Refresh list from YouTube", key="sync_yt"):
        with st.spinner("Loading your channel's videos..."):
            try:
                yt_data = sync_youtube_shorts()
                st.success(f"Found {len(yt_data['videos'])} Shorts on your channel.")
            except Exception as e:
                st.error(f"Could not load videos: {e}")
    if st.session_state.get("sync_error"):
        st.warning(f"Could not load videos from YouTube: {st.session_state.sync_error}")
    if not yt_data["synced_at"]:
        st.caption("Not loaded yet. Click Refresh to list the Shorts on your channel.")
    else:
        st.caption(f"{len(yt_data['videos'])} Shorts on your channel. Last refreshed {yt_data['synced_at']}. Shows videos up to 3 minutes long, newest first.")
        if not yt_data["videos"]:
            st.info("No Shorts found on this channel yet.")
        ours = {
            u.rstrip("/").rsplit("/", 1)[-1]
            for u in [q.get("youtube_url") for q in load_json(QUEUE_FILE, [])] + [r.get("youtube_url") for r in load_json(RUNS_FILE, [])]
            if u
        }
        for v in yt_data["videos"]:
            st.markdown(short_row_html(v, v["id"] in ours), unsafe_allow_html=True)

    st.divider()
    st.markdown("**Past activities**")
    runs, drafts = collect_runs()
    if not runs:
        st.caption("No past activities.")

    finished = [r["id"] for r in runs if r["outcome"] != "review"]
    if finished:
        with st.popover("Clear all finished activities"):
            st.write(f"Delete {len(finished)} posted, rejected and failed entries? This can't be undone.")
            if st.button("Yes, delete them", key="clear_finished"):
                for activity_id in finished:
                    delete_activity(activity_id)
                st.rerun()

    for run in sorted(runs, key=lambda r: r["id"], reverse=True):
        activity_id = run["id"]
        title = drafts.get(activity_id, {}).get("title") or run.get("title") or run["steps"].get("Fetch news") or run["trigger"]
        try:
            when = datetime.strptime(activity_id, "%Y%m%d_%H%M%S_%f").strftime("%Y-%m-%d %H:%M")
        except ValueError:
            when = activity_id
        info, action = st.columns([5, 1])
        with info:
            st.markdown(
                f'<div class="act">{pill(run["outcome"])}<span class="act-time">{html.escape(when)}</span>'
                f'<span class="act-trig">{html.escape(run["trigger"])}</span>'
                f'<span class="act-title">{html.escape(title)}</span></div>',
                unsafe_allow_html=True,
            )
            if run["error"]:
                st.caption(f"Error: {run['error']}")
        with action:
            with st.popover("Delete"):
                st.write("Delete this entry and its local draft files?")
                if st.button("Yes, delete", key=f"hist_{activity_id}"):
                    delete_activity(activity_id)
                    st.rerun()
