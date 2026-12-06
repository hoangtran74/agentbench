import json
import math
import shutil
import struct
import subprocess
import time
import wave
from pathlib import Path

SUPPORTED_LANGUAGES = ['en-US', 'en-GB', 'es-ES', 'fr-FR', 'de-DE', 'it-IT', 'pt-BR', 'hi-IN', 'ja-JP', 'zh-CN', 'ko-KR', 'ar-SA']
EDGE_VOICES = {'en-US': 'en-US-AriaNeural', 'en-GB': 'en-GB-SoniaNeural', 'es-ES': 'es-ES-ElviraNeural', 'fr-FR': 'fr-FR-DeniseNeural', 'de-DE': 'de-DE-KatjaNeural', 'it-IT': 'it-IT-ElsaNeural', 'pt-BR': 'pt-BR-FranciscaNeural', 'hi-IN': 'hi-IN-SwaraNeural', 'ja-JP': 'ja-JP-NanamiNeural', 'zh-CN': 'zh-CN-XiaoxiaoNeural', 'ko-KR': 'ko-KR-SunHiNeural', 'ar-SA': 'ar-SA-ZariyahNeural'}


def _load_profiles():
    p = Path.cwd() / 'data' / 'voice_profiles.json'
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding='utf-8'))
        return data.get('profiles', []) if isinstance(data, dict) else data
    except Exception:
        return []


def _fallback_tone(path, text):
    rate_hz = 22050
    duration = max(1.0, min(30.0, len(text) * 0.07))
    frames = int(rate_hz * duration)
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate_hz)
        for i in range(frames):
            v = int(8000 * math.sin(2 * math.pi * 440 * i / rate_hz) * (0.5 + 0.5 * math.sin(2 * math.pi * 3 * i / frames)))
            w.writeframes(struct.pack('<h', v))
    return duration


def run(**kwargs):
    text = str(kwargs.get('text') or '').strip()
    if not text:
        return {'ok': False, 'error': 'text is required'}
    if len(text) > 5000:
        return {'ok': False, 'error': 'text is too long (max 5000 characters)'}
    profile = None
    pid = kwargs.get('profile_id') or kwargs.get('voice_profile') or kwargs.get('profile')
    if pid:
        for pr in _load_profiles():
            if pr.get('id') == pid or pr.get('name') == pid:
                profile = pr; break
        if profile is None:
            return {'ok': False, 'error': f'Voice profile not found: {pid}'}
    language = str(kwargs.get('language') or (profile or {}).get('language') or 'en-US')
    if language not in SUPPORTED_LANGUAGES:
        return {'ok': False, 'error': f'Unsupported language: {language}', 'supported_languages': SUPPORTED_LANGUAGES}
    pitch = float(kwargs.get('pitch', (profile or {}).get('pitch', 1.0)))
    rate = float(kwargs.get('rate', (profile or {}).get('rate', 1.0)))
    out_dir = Path(kwargs.get('output_dir') or 'outputs'); out_dir.mkdir(parents=True, exist_ok=True)
    stamp = int(time.time())
    errors = []
    # 1) edge-tts (best quality, MP3)
    try:
        import asyncio, edge_tts
        voice = (profile or {}).get('voice_id') or EDGE_VOICES[language]
        out = out_dir / f'tts_{stamp}.mp3'
        async def _speak():
            await edge_tts.Communicate(text, voice, rate=f"{int((rate-1)*100):+d}%", pitch=f"{int((pitch-1)*50):+d}Hz").save(str(out))
        asyncio.run(_speak())
        if out.exists() and out.stat().st_size > 0:
            return {'ok': True, 'path': str(out), 'engine': 'edge-tts', 'profile': profile, 'profile_id': (profile or {}).get('id'), 'language': language, 'pitch': pitch, 'rate': rate, 'characters': len(text), 'voice': voice}
    except Exception as e:
        errors.append(f'edge-tts: {e}')
    # 2) gTTS (MP3)
    try:
        from gtts import gTTS
        out = out_dir / f'tts_{stamp}.mp3'
        gTTS(text=text, lang=language.split('-')[0], slow=(rate < 0.8)).save(str(out))
        if out.exists() and out.stat().st_size > 0:
            return {'ok': True, 'path': str(out), 'engine': 'gtts', 'profile': profile, 'profile_id': (profile or {}).get('id'), 'language': language, 'pitch': pitch, 'rate': rate, 'characters': len(text)}
    except Exception as e:
        errors.append(f'gtts: {e}')
    # 3) pyttsx3 (offline, WAV)
    try:
        import pyttsx3
        out = out_dir / f'tts_{stamp}.wav'
        eng = pyttsx3.init(); eng.setProperty('rate', int(175 * rate)); eng.setProperty('volume', 1.0)
        for v in eng.getProperty('voices'):
            if language.split('-')[0].lower() in str(v.id).lower() or language.lower() in str(v.name).lower():
                eng.setProperty('voice', v.id); break
        eng.save_to_file(text, str(out)); eng.runAndWait()
        if out.exists() and out.stat().st_size > 0:
            return {'ok': True, 'path': str(out), 'engine': 'pyttsx3', 'profile': profile, 'profile_id': (profile or {}).get('id'), 'language': language, 'pitch': pitch, 'rate': rate, 'characters': len(text)}
    except Exception as e:
        errors.append(f'pyttsx3: {e}')
    # 4) espeak / espeak-ng (WAV)
    try:
        exe = shutil.which('espeak-ng') or shutil.which('espeak')
        if exe:
            out = out_dir / f'tts_{stamp}.wav'
            subprocess.run([exe, '-v', language, '-s', str(int(175 * rate)), '-p', str(int((pitch - 1) * 50)), '-w', str(out), text], check=True, timeout=60)
            if out.exists() and out.stat().st_size > 0:
                return {'ok': True, 'path': str(out), 'engine': exe, 'profile': profile, 'profile_id': (profile or {}).get('id'), 'language': language, 'pitch': pitch, 'rate': rate, 'characters': len(text)}
    except Exception as e:
        errors.append(f'espeak: {e}')
    # 5) Honest offline fallback: a tone WAV, clearly labelled — not speech.
    out = out_dir / f'tts_{stamp}_fallback.wav'
    dur = _fallback_tone(out, text)
    return {'ok': True, 'path': str(out), 'engine': 'fallback_tone', 'warning': 'No TTS engine was available (install edge-tts or gTTS: pip install edge-tts gTTS). This file is a placeholder tone, NOT spoken text.', 'attempt_errors': errors, 'profile': profile, 'profile_id': (profile or {}).get('id'), 'language': language, 'pitch': pitch, 'rate': rate, 'characters': len(text), 'estimated_duration_seconds': round(dur, 2)}
