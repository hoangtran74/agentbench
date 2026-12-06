import hashlib
import math
import os
import random
import textwrap


def run(**kwargs):
    prompt = str(kwargs.get('prompt') or '').strip()
    if not prompt:
        return {'ok': False, 'error': 'prompt is required'}
    style = str(kwargs.get('style') or 'cinematic').strip().lower()
    try:
        duration = float(kwargs.get('duration_seconds') or kwargs.get('duration') or 4)
    except Exception:
        duration = 4.0
    duration = max(1.0, min(10.0, duration))
    try:
        fps = int(kwargs.get('fps') or 8)
    except Exception:
        fps = 8
    fps = max(4, min(12, fps))
    raw_size = str(kwargs.get('size') or '640x360').strip().lower()
    sizes = {'landscape': '640x360', 'square': '480x480', 'portrait': '360x640', '16:9': '640x360', '9:16': '360x640'}
    size = sizes.get(raw_size, raw_size)
    w, h = 640, 360
    if 'x' in size:
        try:
            w, h = [int(x) for x in size.split('x')]
        except Exception:
            pass
    w = max(160, min(1280, w)); h = max(160, min(1280, h))
    try:
        seed = int(kwargs['seed']) if kwargs.get('seed') is not None else int(hashlib.sha256(prompt.encode()).hexdigest()[:8], 16) % 100000
    except Exception:
        seed = 42
    out = str(kwargs.get('output_path') or f'outputs/text_to_video_{seed}.gif').strip()
    os.makedirs(os.path.dirname(out) or '.', exist_ok=True)
    base = out.rsplit('.', 1)[0] if '.' in os.path.basename(out) else out
    gif_path, mp4_path = base + '.gif', base + '.mp4'
    try:
        import colorsys
        from PIL import Image, ImageDraw, ImageFont
    except Exception as e:
        return {'ok': False, 'error': f'Pillow is required for video frames: {e}'}
    rnd = random.Random(seed)
    hue = (int(hashlib.sha256(prompt.encode()).hexdigest()[:4], 16) % 360) / 360.0
    blobs = [(rnd.random(), rnd.random(), rnd.randint(20, 70), rnd.random() * 0.4 + 0.1) for _ in range(8)]
    try:
        font = ImageFont.truetype('DejaVuSans-Bold.ttf', max(18, w // 24))
        small = ImageFont.truetype('DejaVuSans.ttf', max(12, w // 40))
    except Exception:
        font = ImageFont.load_default(); small = font
    total = int(duration * fps)
    frames = []
    for i in range(total):
        t = i / max(1, total - 1)
        c1 = tuple(int(v * 255) for v in colorsys.hsv_to_rgb((hue + t * 0.08) % 1.0, 0.65, 0.95))
        c2 = tuple(int(v * 255) for v in colorsys.hsv_to_rgb((hue + 0.15 + t * 0.05) % 1.0, 0.75, 0.35))
        img = Image.new('RGB', (w, h))
        px = img.load()
        for y in range(h):
            tt = y / max(1, h - 1)
            col = tuple(int(c1[j] * (1 - tt) + c2[j] * tt) for j in range(3))
            for x in range(0, w, 4):
                px[x, y] = col
        d = ImageDraw.Draw(img, 'RGBA')
        for bx, by, br, sp in blobs:
            x = int((bx + t * sp * 0.6) % 1.0 * w); y = int((by + math.sin(t * 6.28 + bx * 6) * 0.08) * h)
            d.ellipse([x - br, y - br, x + br, y + br], fill=(255, 255, 255, 30), outline=(255, 255, 255, 70))
        lines = textwrap.wrap(prompt, width=max(12, w // 26))
        y = h // 3 + int(math.sin(t * 6.28) * 6)
        for line in lines[:3]:
            bb = d.textbbox((0, 0), line, font=font); tw = bb[2] - bb[0]
            d.text(((w - tw) // 2 + 2, y + 2), line, font=font, fill=(0, 0, 0, 180))
            d.text(((w - tw) // 2, y), line, font=font, fill=(255, 255, 255))
            y += (bb[3] - bb[1]) + 8
        d.text((14, h - 34), f'{style}  |  {i + 1}/{total}', font=small, fill=(255, 255, 255))
        d.rectangle([0, h - 8, int(w * t), h], fill=(255, 255, 255))
        frames.append(img)
    # Prefer MP4 when imageio+numpy are available; otherwise animated GIF (always works).
    try:
        import imageio
        import numpy as np
        with imageio.get_writer(mp4_path, fps=fps, codec='libx264', quality=8) as writer:
            for fr in frames:
                writer.append_data(np.array(fr.convert('RGB')))
        if os.path.exists(mp4_path) and os.path.getsize(mp4_path) > 1000:
            return {'ok': True, 'path': mp4_path, 'format': 'mp4', 'prompt': prompt, 'style': style,
                    'width': w, 'height': h, 'fps': fps, 'duration_seconds': duration,
                    'frames': total, 'seed': seed, 'gif_path': gif_path}
    except Exception:
        pass
    frames[0].save(gif_path, save_all=True, append_images=frames[1:], duration=int(1000 / fps), loop=0)
    return {'ok': True, 'path': gif_path, 'format': 'gif', 'prompt': prompt, 'style': style,
            'width': w, 'height': h, 'fps': fps, 'duration_seconds': duration,
            'frames': total, 'seed': seed, 'note': 'MP4 encoder unavailable; saved animated GIF instead'}
