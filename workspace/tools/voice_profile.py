import contextlib, hashlib, json, math, os, time, wave

def _store_path():
    # The app runs tools with cwd=data/images and passes WORKSPACE_DIR in the
    # environment; prefer it so profiles land in data/voice_profiles.json.
    base = os.environ.get("WORKSPACE_DIR") or os.getcwd()
    p = os.path.join(base, 'data', 'voice_profiles.json')
    os.makedirs(os.path.dirname(p), exist_ok=True)
    return p

def _load():
    p = _store_path()
    if not os.path.exists(p):
        return []
    try:
        with open(p, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []

def _save(profiles):
    with open(_store_path(), 'w', encoding='utf-8') as f:
        json.dump(profiles, f, indent=2, ensure_ascii=False)

def _slug(name):
    s = ''.join(c.lower() if c.isalnum() else '-' for c in (name or 'voice'))
    return '-'.join(x for x in s.split('-') if x) or 'voice'

def _analyse_wav(path):
    info = {'duration_seconds': None, 'sample_rate': None, 'rms': None}
    try:
        with contextlib.closing(wave.open(path, 'rb')) as w:
            info['sample_rate'] = w.getframerate()
            n = w.getnframes()
            info['duration_seconds'] = round(n / float(w.getframerate()), 2) if w.getframerate() else None
            frames = w.readframes(min(n, 22050 * 10))
            if frames:
                import struct
                vals = struct.unpack('<' + 'h' * (len(frames)//2), frames[:len(frames)//2*2])
                info['rms'] = round(math.sqrt(sum(v*v for v in vals) / max(1, len(vals))), 1)
    except Exception:
        pass
    return info

def run(**kwargs):
    action = str(kwargs.get('action', 'create')).lower()
    profiles = _load()
    if action == 'list':
        return {'ok': True, 'count': len(profiles), 'profiles': profiles}
    if action == 'get':
        q = str(kwargs.get('name') or kwargs.get('id') or kwargs.get('voice_profile') or '').lower()
        for p in profiles:
            if q in (p.get('id','').lower(), p.get('name','').lower()):
                return {'ok': True, 'profile': p}
        return {'ok': False, 'error': f"Voice profile not found: {q}", 'profiles': [p.get('name') for p in profiles]}
    if action == 'delete':
        q = str(kwargs.get('name') or kwargs.get('id') or '').lower()
        kept = [p for p in profiles if p.get('id','').lower() != q and p.get('name','').lower() != q]
        _save(kept)
        return {'ok': True, 'deleted': len(profiles) - len(kept), 'count': len(kept)}
    # create
    name = str(kwargs.get('name') or 'My Voice').strip()
    pid = _slug(name) + '-' + hashlib.md5((name + str(time.time())).encode()).hexdigest()[:6]
    audio_path = kwargs.get('audio_path') or kwargs.get('audio_file')
    info = _analyse_wav(audio_path) if audio_path and os.path.exists(str(audio_path)) and str(audio_path).lower().endswith('.wav') else {'duration_seconds': None, 'sample_rate': None, 'rms': None}
    profile = {
        'id': pid,
        'name': name,
        'language': str(kwargs.get('language') or 'en').lower(),
        'gender': str(kwargs.get('gender') or 'neutral').lower(),
        'pitch': float(kwargs.get('pitch') or 1.0),
        'speed': float(kwargs.get('speed') or 1.0),
        'description': str(kwargs.get('description') or kwargs.get('sample_text') or 'Voice profile created from a recording.'),
        'audio_path': str(audio_path) if audio_path else None,
        'duration_seconds': info.get('duration_seconds'),
        'sample_rate': info.get('sample_rate'),
        'rms': info.get('rms'),
        'created_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
    }
    profiles = [p for p in profiles if p.get('name','').lower() != name.lower()]
    profiles.append(profile)
    _save(profiles)
    return {'ok': True, 'message': f"Voice profile '{name}' created.", 'profile': profile, 'count': len(profiles)}
