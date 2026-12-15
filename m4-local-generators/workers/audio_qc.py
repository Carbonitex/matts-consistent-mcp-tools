"""Automatic checks for generated clips (from hero-battles scripts/gensfx/common.py): reject reasons and WER.
Pure numpy, importable from every env."""

from __future__ import annotations

import math
import re

import numpy as np


def db(v: float) -> float:
    return 20 * math.log10(max(float(v), 1e-12))


def qc(x: np.ndarray, sr: int, kind: str, seconds: float, raw: np.ndarray | None = None) -> list[str]:
    """Reject reasons for a post-processed clip ([] = passes). `raw` catches near-silent takes that loudness
    normalisation would blow up into audible noise."""
    reasons: list[str] = []
    if raw is not None and raw.size and np.isfinite(raw).all() and float(np.abs(raw).max()) < 0.03:
        return [f"silent (raw peak {db(float(np.abs(raw).max())):.0f} dBFS)"]
    if x.size == 0:
        return ["empty"]
    if not np.isfinite(x).all():
        return ["nan/inf"]
    mono = x if x.ndim == 1 else x.mean(axis=1)
    dur = len(mono) / sr
    peak = float(np.abs(mono).max())
    rms = float(np.sqrt(np.mean(mono ** 2)))
    if peak < 0.01 or db(rms) < -60:
        reasons.append("silent")
    if float(np.mean(np.abs(mono) >= 0.999)) > 0.002:
        reasons.append("clipped")
    if kind == "ambience":
        if dur < seconds * 0.9:
            reasons.append(f"short loop {dur:.1f}s")
    elif kind in ("ui", "sfx"):
        if dur < min(0.05, seconds * 0.25):
            reasons.append(f"too short {dur:.2f}s")
    elif kind == "effort":
        if dur < 0.15:
            reasons.append(f"too short {dur:.2f}s")
        if dur > seconds * 2 + 1.0:
            reasons.append(f"too long {dur:.1f}s")
    elif kind in ("line", "voice"):
        if dur < 0.3:
            reasons.append(f"too short {dur:.2f}s")
        if kind == "line" and dur > max(seconds * 2.5, seconds + 3):
            reasons.append(f"too long {dur:.1f}s")
    return reasons


def norm_words(s: str) -> list[str]:
    s = re.sub(r"\[pause [0-9.]+s\]", " ", s.lower())
    s = re.sub(r"['’]", "", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return s.split()


def wer(ref: str, hyp: str) -> float:
    r, h = norm_words(ref), norm_words(hyp)
    if "".join(r) == "".join(h):
        return 0.0
    if not r:
        return 0.0 if not h else 1.0
    d = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(h) + 1):
            cur = d[j]
            d[j] = min(d[j] + 1, d[j - 1] + 1, prev + (r[i - 1] != h[j - 1]))
            prev = cur
    return d[len(h)] / len(r)
