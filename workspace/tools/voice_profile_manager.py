import json
import os
import re
import time
import wave
from pathlib import Path

SUPPORTED_LANGUAGES = {
    'en-US': 'English (US)', 'en-GB': 'English (UK)', 'es-ES': 'Spanish',
    'fr-FR': 'French', 'de-DE': 'German', 'it-IT': 'Italian',
    'pt-BR': 'Portuguese (Brazil)', 'hi-IN': 'Hindi', 'ja-JP': 'Japanese',
    'zh-CN': 'Chinese (Mandarin)', 'ko-KR': 'Korean', 'ar-SA': 'Arabic',
}


def _store_path():
    # The app runs tools with cwd=data/images and passes WORKSPACE_DIR in the
    # environment; prefer it so profiles land in data/voice_profiles.json.
    base = os.environ.get("WORKSPACE_DIR")
    p = (Path(base) if base else Path.cwd()) / 'data' / 'voice_profiles.json'
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _load():
    p = _store_path()
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding='utf-8'))
        if isinstance(data, dict):
            return data.get('profiles', [])
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save(profiles):
    _store_path().write_text(json.dumps(profiles, indent=2, ensure_ascii=False), encoding='utf-8')


def _slug(name):
    s = re.sub(r'[^a-z0-9]+', '-', str(name).lower()).strip('-')
    return s or 'voice'


def run(**kwargs):
    action = str(kwargs.get('action') or 'list').lower()
    profiles = _load()
    if action == 'list':
        return {'ok': True, 'action': 'list', 'count': len(profiles), 'profiles': profiles, 'supported_languages': SUPPORTED_LANGUAGES}
    if action == 'get':
        pid = str(kwargs.get('profile_id') or kwargs.get('id') or '')
        for pr in profiles:
            if pr.get('id') == pid:
                return {'ok': True, 'action': 'get', 'profile': pr}
        return {'ok': False, 'error': f'Voice profile not found: {pid}', 'profiles': [p.get('id') for p in profiles]}
    if action == 'create':
        name = str(kwargs.get('name') or '').strip()
        if not name:
            return {'ok': False, 'error': 'name is required (e.g. "Narrator")'}
        language = str(kwargs.get('language') or 'en-US')
        if language not in SUPPORTED_LANGUAGES:
            return {'ok': False, 'error': f'Unsupported language: {language}', 'supported_languages': SUPPORTED_LANGUAGES}
        try:
            pitch = max(0.5, min(2.0, float(kwargs.get('pitch', 1.0))))
            rate = max(0.5, min(2.0, float(kwargs.get('rate', 1.0))))
        except Exception:
            return {'ok': False, 'error': 'pitch and rate must be numbers between 0.5 and 2.0'}
        sample_path = str(kwargs.get('sample_path') or kwargs.get('audio_path') or '')
        sample_info = {}
        if sample_path:
            sp = Path(sample_path)
            if not sp.exists():
                return {'ok': False, 'error': f'sample_path does not exist: {sample_path}'}
            sample_info = {'file': sample_path, 'size_bytes': sp.stat().st_size}
            if sp.suffix.lower() == '.wav':
                try:
                    with wave.open(str(sp), 'rb') as w:
                        sample_info.update({'channels': w.getnchannels(), 'sample_rate_hz': w.getframerate(), 'duration_seconds': round(w.getnframes() / w.getframerate(), 2)})
                except Exception:
                    pass
        pid = f"{_slug(name)}-{int(time.time()) % 100000}"
        profile = {'id': pid, 'name': name, 'language': language, 'language_name': SUPPORTED_LANGUAGES[language], 'pitch': pitch, 'rate': rate, 'voice_id': str(kwargs.get('voice_id') or ''), 'description': str(kwargs.get('description') or ''), 'sample_path': sample_path, 'sample_info': sample_info, 'created_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
        profiles.append(profile)
        _save(profiles)
        return {'ok': True, 'action': 'create', 'profile': profile, 'message': f"Voice profile '{name}' created with id {pid} ({SUPPORTED_LANGUAGES[language]}, pitch {pitch}, rate {rate})."}
    if action == 'delete':
        pid = str(kwargs.get('profile_id') or kwargs.get('id') or '')
        kept = [p for p in profiles if p.get('id') != pid]
        if len(kept) == len(profiles):
            return {'ok': False, 'error': f'Voice profile not found: {pid}'}
        _save(kept)
        return {'ok': True, 'action': 'delete', 'deleted_id': pid}
    if action == 'update':
        pid = str(kwargs.get('profile_id') or kwargs.get('id') or '')
        for pr in profiles:
            if pr.get('id') == pid:
                for k in ('name', 'language', 'voice_id', 'description', 'sample_path'):
                    if kwargs.get(k) is not None:
                        pr[k] = kwargs[k]
                for k in ('pitch', 'rate'):
                    if kwargs.get(k) is not None:
                        pr[k] = max(0.5, min(2.0, float(kwargs[k])))
                _save(profiles)
                return {'ok': True, 'action': 'update', 'profile': pr}
        return {'ok': False, 'error': f'Voice profile not found: {pid}'}
    return {'ok': False, 'error': f"Unknown action: {action}. Use create, list, get, update or delete."}
