"""Post-processing for Qwen-Image 2.1 output, ported from hero-battles scripts/genart/qwen_image.py.

  alpha     clean near-0 / near-255 alpha, clear "haze" backgrounds, key out a flat backdrop if the model ignored the
            transparency request
  opaque    flatten the ~opaque alpha the VAE emits, trim flat white bars the model pads onto the sides
  tileable  blend the edges with a half-offset copy so the texture wraps (seam metrics in the notes)
  target    scale to cover the target size and centre-crop (keeps aspect)
"""

from __future__ import annotations

import numpy as np
from PIL import Image


def trim_bars(img: Image.Image) -> tuple[Image.Image, int]:
    """Crop flat near-white bars the model sometimes pads onto the sides (it paints a physical "card")."""
    a = np.asarray(img.convert("RGB")).astype(np.float32)
    H, W, _ = a.shape

    def flat(line: np.ndarray) -> bool:
        return line.std() < 6.0 and line.mean() > 225.0

    l = 0
    while l < W // 5 and flat(a[:, l]):
        l += 1
    r = 0
    while r < W // 5 and flat(a[:, W - 1 - r]):
        r += 1
    t = 0
    while t < H // 5 and flat(a[t]):
        t += 1
    b = 0
    while b < H // 5 and flat(a[H - 1 - b]):
        b += 1

    # A real bar ends at a straight edge where the art begins; a deliberate pale background fades out irregularly
    # (trimming that only crops the subject).
    def edge(line: np.ndarray) -> bool:
        return float((line.min(axis=-1) < 215).mean()) >= 0.6

    def reach(n: int, line_at, size: int) -> int:
        if not n:
            return 0
        for k in range(n, min(n + 10, size - 1)):
            if edge(line_at(k)):
                return k
        return 0

    l = reach(l, lambda k: a[:, k], W)
    r = reach(r, lambda k: a[:, W - 1 - k], W)
    t = reach(t, lambda k: a[k], H)
    b = reach(b, lambda k: a[H - 1 - k], H)
    bars = l + r + t + b
    if bars <= 2:
        return img, 0
    pad = 2
    box = (l + pad if l else 0, t + pad if t else 0, W - (r + pad if r else 0), H - (b + pad if b else 0))
    return img.crop(box), bars


def cover_resize(img: Image.Image, w: int, h: int) -> Image.Image:
    """Scale to cover w x h and centre-crop."""
    if img.size == (w, h):
        return img
    s = max(w / img.width, h / img.height)
    im = img.resize((max(w, round(img.width * s)), max(h, round(img.height * s))), resample=Image.LANCZOS)
    x = (im.width - w) // 2
    y = (im.height - h) // 2
    return im.crop((x, y, x + w, y + h))


def make_seamless(img: Image.Image, band: float = 0.18) -> Image.Image:
    """Make every edge wrap by blending with a half-offset copy, one axis at a time (so the copy's own centre seam
    never leaks into the edge midpoints)."""
    a = np.asarray(img).astype(np.float32)

    def ramp(n: int) -> np.ndarray:
        d = np.clip(np.minimum(np.arange(n), np.arange(n)[::-1]) / (n * band), 0.0, 1.0)
        return d * d * (3 - 2 * d)

    for axis in (1, 0):
        n = a.shape[axis]
        m = ramp(n)[None, :, None] if axis == 1 else ramp(n)[:, None, None]
        a = a * m + np.roll(a, n // 2, axis=axis) * (1 - m)
    return Image.fromarray(a.clip(0, 255).astype(np.uint8), img.mode)


def seam_error(img: Image.Image) -> float:
    a = np.asarray(img.convert("RGB")).astype(np.float32)
    return float((np.abs(a[:, 0] - a[:, -1]).mean() + np.abs(a[0] - a[-1]).mean()) / 2)


def key_flat_background(rgba: Image.Image) -> tuple[Image.Image, bool]:
    """Fallback when a transparent asset came back on a flat backdrop: remove the border-connected region close to the
    corner colour, feathering the edge."""
    from scipy import ndimage

    a = np.asarray(rgba.convert("RGBA")).astype(np.float32)
    rgb = a[..., :3]
    corners = np.stack([rgb[0, 0], rgb[0, -1], rgb[-1, 0], rgb[-1, -1]])
    bg = np.median(corners, axis=0)
    if np.abs(corners - bg).max() > 24:
        return rgba, False
    dist = np.sqrt(((rgb - bg) ** 2).sum(-1))
    labels, _ = ndimage.label(dist < 38)
    border = np.unique(np.concatenate([labels[0], labels[-1], labels[:, 0], labels[:, -1]]))
    border = border[border != 0]
    mask = np.isin(labels, border)
    if mask.mean() < 0.05:
        return rgba, False
    band = ndimage.binary_dilation(mask, iterations=2) & ~mask
    alpha = np.where(mask, 0.0, 255.0)
    alpha[band] = np.clip((dist[band] - 20) / 40, 0, 1) * 255
    out = np.dstack([rgb, alpha]).clip(0, 255).astype(np.uint8)
    return Image.fromarray(out, "RGBA"), True


def postprocess(img: Image.Image, *, alpha: bool, tileable: bool = False, target: tuple[int, int] | None = None,
                trim: bool = True) -> tuple[Image.Image, dict]:
    notes: dict = {}
    if alpha:
        rgba = img.convert("RGBA")
        al = np.asarray(rgba.getchannel("A")).astype(np.int16)
        al = np.where(al < 10, 0, np.where(al > 245, 255, al)).astype(np.uint8)
        rgba.putalpha(Image.fromarray(al, "L"))
        if (al == 0).mean() < 0.03 and (al < 100).mean() > 0.2:
            # Semi-transparent haze instead of a cut-out: treat low alpha as background, keep a soft edge.
            al = (np.clip((al.astype(np.float32) - 100) / 60, 0, 1) * np.where(al >= 160, al, 255)).astype(np.uint8)
            rgba.putalpha(Image.fromarray(al, "L"))
            notes["alpha_haze_cleared"] = True
        if (al == 0).mean() < 0.03:
            rgba, keyed = key_flat_background(rgba)
            if keyed:
                notes["keyed_background"] = True
                al = np.asarray(rgba.getchannel("A"))
        notes["alpha_clear_pct"] = round(float((al == 0).mean() * 100), 1)
        out = cover_resize(rgba, *target) if target else rgba
        return out, notes
    rgb = img.convert("RGB")
    if trim and not tileable:
        rgb, bars = trim_bars(rgb)
        if bars:
            notes["trimmed_bar_px"] = bars
        arr = np.asarray(rgb)
        ring = np.concatenate([arr[:3].reshape(-1, 3), arr[-3:].reshape(-1, 3),
                               arr[:, :3].reshape(-1, 3), arr[:, -3:].reshape(-1, 3)])
        white_edge = float((ring.min(axis=-1) > 225).mean() * 100)
        if white_edge >= 30:
            notes["white_edge_pct"] = round(white_edge, 1)
    out = cover_resize(rgb, *target) if target else rgb
    if tileable:
        notes["seam_before"] = round(seam_error(out), 1)
        out = make_seamless(out)
        notes["seam_after"] = round(seam_error(out), 1)
        a = np.asarray(out.convert("RGB")).astype(np.float32)
        base = (np.abs(np.diff(a, axis=1)).mean() + np.abs(np.diff(a, axis=0)).mean()) / 2
        notes["seam_ratio"] = round(float(notes["seam_after"] / max(float(base), 1e-3)), 2)
    return out, notes
