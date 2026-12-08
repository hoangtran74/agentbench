import hashlib
import os
import random
import textwrap
import urllib.parse
import urllib.request


def run(**kwargs):
    prompt = str(kwargs.get('prompt') or '').strip()
    if not prompt:
        return {'ok': False, 'error': 'prompt is required'}
    style = str(kwargs.get('style') or 'photorealistic').strip().lower()
    raw_size = str(kwargs.get('size') or kwargs.get('aspect_ratio') or '1024x1024').strip().lower()
    sizes = {'square': '1024x1024', 'landscape': '1280x720', 'portrait': '720x1280',
             '16:9': '1280x720', '9:16': '720x1280', '1:1': '1024x1024',
             '4:3': '1024x768', '3:2': '1200x800'}
    size = sizes.get(raw_size, raw_size)
    w, h = 1024, 1024
    if 'x' in size:
        try:
            w, h = [int(x) for x in size.split('x')]
        except Exception:
            pass
    w = max(256, min(2048, w)); h = max(256, min(2048, h))
    try:
        seed = int(kwargs['seed']) if kwargs.get('seed') is not None else int(hashlib.sha256(prompt.encode()).hexdigest()[:8], 16) % 100000
    except Exception:
        seed = 42
    out = str(kwargs.get('output_path') or f'outputs/text_to_image_{seed}.png').strip()
    if not out.lower().endswith(('.png', '.jpg', '.jpeg')):
        out += '.png'
    os.makedirs(os.path.dirname(out) or '.', exist_ok=True)
    # 1) Try the free Pollinations / Flux endpoint (real generated image).
    try:
        q = urllib.parse.quote(f'{prompt}, {style} style')
        url = f'https://image.pollinations.ai/prompt/{q}?width={w}&height={h}&seed={seed}&model=flux&nologo=true'
        req = urllib.request.Request(url, headers={'User-Agent': 'AgentBench/1.0'})
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = resp.read()
        if len(data) > 5000 and (data[:8].startswith(b'\x89PNG') or data[:3] == b'\xff\xd8\xff'):
            with open(out, 'wb') as f:
                f.write(data)
            return {'ok': True, 'path': out, 'prompt': prompt, 'style': style,
                    'width': w, 'height': h, 'seed': seed, 'provider': 'pollinations-flux', 'url': url}
    except Exception as e:
        last_error = str(e)
    else:
        last_error = 'downloaded data was not a valid image'
    # 2) Offline fallback: deterministic Pillow poster from the prompt hash.
    try:
        import colorsys
        from PIL import Image, ImageDraw, ImageFont
    except Exception as e:
        return {'ok': False, 'error': f'online generation failed ({last_error}) and Pillow is unavailable: {e}'}
    rnd = random.Random(seed)
    hue = (int(hashlib.sha256(prompt.encode()).hexdigest()[:4], 16) % 360) / 360.0
    c1 = tuple(int(v * 255) for v in colorsys.hsv_to_rgb(hue, 0.65, 0.95))
    c2 = tuple(int(v * 255) for v in colorsys.hsv_to_rgb((hue + 0.12) % 1.0, 0.75, 0.35))
    img = Image.new('RGB', (w, h))
    px = img.load()
    for y in range(h):
        t = y / max(1, h - 1)
        col = tuple(int(c1[i] * (1 - t) + c2[i] * t) for i in range(3))
        for x in range(0, w, 4):
            px[x, y] = col
    d = ImageDraw.Draw(img, 'RGBA')
    for _ in range(14):
        x, y, r = rnd.randint(0, w), rnd.randint(0, h), rnd.randint(30, max(40, w // 4))
        d.ellipse([x - r, y - r, x + r, y + r], fill=(255, 255, 255, 28), outline=(255, 255, 255, 60))
    try:
        font = ImageFont.truetype('DejaVuSans-Bold.ttf', max(20, w // 22))
        small = ImageFont.truetype('DejaVuSans.ttf', max(14, w // 38))
    except Exception:
        font = ImageFont.load_default(); small = font
    lines = textwrap.wrap(prompt, width=max(12, w // 28))
    y = h // 3
    for line in lines:
        bb = d.textbbox((0, 0), line, font=font)
        tw = bb[2] - bb[0]
        d.text(((w - tw) // 2 + 2, y + 2), line, font=font, fill=(0, 0, 0, 180))
        d.text(((w - tw) // 2, y), line, font=font, fill=(255, 255, 255))
        y += (bb[3] - bb[1]) + 10
    d.text((16, h - 40), f'{style}  |  seed {seed}  |  local fallback', font=small, fill=(255, 255, 255))
    img.save(out)
    return {'ok': True, 'path': out, 'prompt': prompt, 'style': style,
            'width': w, 'height': h, 'seed': seed, 'provider': 'local_pillow_fallback',
            'note': f'online generation failed ({last_error}); saved a deterministic local render instead'}
