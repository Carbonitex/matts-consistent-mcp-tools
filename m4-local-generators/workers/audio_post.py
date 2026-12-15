"""(Copied from hero-battles scripts/gensfx/audio_post.py.) Post-processing for generated clips: trim, fades, loudness, true-peak ceiling, loop crossfade.

  trim silence (-50 dBFS) -> 5 ms fade in / 30 ms fade out -> mono (except ambience)
  -> loudness to target (ui/sfx -16, effort/line -18, ambience -26 LUFS) -> true peak <= -1 dBTP
     (look-ahead limiter, at most 8 dB of reduction; any remaining over is plain gain, so it lands under target)
  ambience instead: equal-power 2 s tail-to-head crossfade into a seamless loop (no trim / fades)

Library use (moss_sfx.py, moss_voice.py, promote.py):  y, info = process(x, sr, kind)
CLI (either venv; needs numpy, soundfile, pyloudnorm):
  python scripts/gensfx/audio_post.py in.wav out.wav --kind sfx
  python scripts/gensfx/audio_post.py in.wav --kind ambience          # just print the measurements
  python scripts/gensfx/audio_post.py --selftest                      # synthetic sine / noise checks
"""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

import numpy as np

LUFS_TARGET = {"ui": -16.0, "sfx": -16.0, "effort": -18.0, "line": -18.0, "voice": -18.0, "ambience": -26.0}
TRUE_PEAK_DB = -1.0
SILENCE_DB = -50.0
FADE_IN_MS = 5.0
FADE_OUT_MS = 30.0
PRE_PAD_MS = 5.0   # kept before the first loud sample so the fade-in doesn't dull the attack
POST_PAD_MS = 20.0
CROSSFADE_S = 2.0
MAX_LIMIT_DB = 8.0  # most gain reduction the limiter may apply before falling back to plain gain


def _db(v: float) -> float:
    return 20 * math.log10(max(float(v), 1e-12))


def to_mono(x: np.ndarray) -> np.ndarray:
    return x if x.ndim == 1 else x.mean(axis=1).astype(np.float32)


def trim_silence(x: np.ndarray, sr: int, thresh_db: float = SILENCE_DB) -> np.ndarray:
    level = np.abs(x) if x.ndim == 1 else np.abs(x).max(axis=1)
    loud = np.flatnonzero(level > 10 ** (thresh_db / 20))
    if loud.size == 0:
        return x[:0]
    a = max(0, loud[0] - int(sr * PRE_PAD_MS / 1000))
    b = min(len(x), loud[-1] + 1 + int(sr * POST_PAD_MS / 1000))
    return x[a:b]


def fades(x: np.ndarray, sr: int, in_ms: float = FADE_IN_MS, out_ms: float = FADE_OUT_MS) -> np.ndarray:
    y = x.astype(np.float32, copy=True)
    n = len(y)
    fi = min(n, int(sr * in_ms / 1000))
    fo = min(n - fi, int(sr * out_ms / 1000))
    shape = (slice(None),) if y.ndim == 1 else (slice(None), None)
    if fi > 0:
        y[:fi] *= np.linspace(0.0, 1.0, fi, endpoint=False, dtype=np.float32)[shape]
    if fo > 0:
        y[n - fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)[shape]
    return y


def loop_crossfade(x: np.ndarray, sr: int, seconds: float = CROSSFADE_S) -> np.ndarray:
    """Equal-power tail-to-head crossfade: out = x[:L-xf] with its head blended from x[L-xf:].

    Playing `out` on repeat is seamless: out[-1] is x[L-xf-1], and out[0] is (almost entirely) x[L-xf].
    """
    xf = int(sr * seconds)
    if len(x) < 2 * xf:
        raise ValueError(f"clip {len(x) / sr:.2f}s too short for a {seconds}s loop crossfade")
    y = x[: len(x) - xf].astype(np.float32, copy=True)
    tail = x[len(x) - xf:]
    t = np.linspace(0.0, 1.0, xf, endpoint=False, dtype=np.float32)
    g_in, g_out = np.sin(t * np.pi / 2), np.cos(t * np.pi / 2)
    if y.ndim > 1:
        g_in, g_out = g_in[:, None], g_out[:, None]
    y[:xf] = tail * g_out + y[:xf] * g_in
    return y


def integrated_lufs(x: np.ndarray, sr: int) -> float:
    """BS.1770 integrated loudness. Clips shorter than one 400 ms gating block are tiled for measurement."""
    import pyloudnorm as pyln
    if len(x) == 0 or float(np.abs(x).max()) < 1e-6:
        return float("-inf")
    need = int(sr * 0.5)
    if len(x) < need:
        reps = int(math.ceil(need / len(x)))
        x = np.concatenate([x] * reps, axis=0)
    val = pyln.Meter(sr).integrated_loudness(x.astype(np.float64))
    return float(val)


def true_peak_db(x: np.ndarray, sr: int, oversample: int = 4) -> float:
    """Approximate true peak via FFT oversampling (per channel)."""
    if len(x) == 0:
        return float("-inf")
    chans = x[:, None] if x.ndim == 1 else x
    peak = 0.0
    n = len(chans)
    for c in range(chans.shape[1]):
        spec = np.fft.rfft(chans[:, c].astype(np.float64))
        up = np.fft.irfft(spec, n * oversample) * oversample
        peak = max(peak, float(np.abs(up).max()), float(np.abs(chans[:, c]).max()))
    return _db(peak)


def limit(x: np.ndarray, sr: int, ceiling_db: float, max_gr_db: float = MAX_LIMIT_DB,
          lookahead_ms: float = 1.5, release_ms: float = 60.0) -> tuple[np.ndarray, float]:
    """Look-ahead peak limiter (sample peaks, 0.3 dB under the ceiling for inter-sample overs).

    Gain = forward min-filter of the required gain, averaged over the look-ahead window (so it is
    already down when the peak arrives), with an exponential release. Gain reduction is capped at
    max_gr_db; whatever is left over is taken by plain gain in normalize(). Returns (y, max GR dB).
    """
    level = np.abs(x) if x.ndim == 1 else np.abs(x).max(axis=1)
    ceil = 10 ** ((ceiling_db - 0.3) / 20)
    need = np.minimum(1.0, ceil / np.maximum(level, 1e-9))
    need = np.maximum(need, 10 ** (-max_gr_db / 20)).astype(np.float64)
    if need.min() >= 1.0:
        return x, 0.0
    w = max(1, int(sr * lookahead_ms / 1000))
    padded = np.concatenate([need, np.ones(w)])
    gmin = np.lib.stride_tricks.sliding_window_view(padded, w + 1).min(axis=1)[: len(need)]
    smooth = np.convolve(np.concatenate([np.ones(w), gmin]), np.ones(w + 1) / (w + 1), mode="valid")[: len(need)]
    rel = math.exp(-1.0 / (sr * release_ms / 1000))
    env = np.empty_like(smooth)
    e = 1.0
    for i, v in enumerate(smooth):  # clips here are short (ui/sfx/voice), so a Python loop is fine
        e = v if v < e else e * rel + (1 - rel) * v
        env[i] = e
    g = env.astype(np.float32)
    y = x * (g if x.ndim == 1 else g[:, None])
    return y.astype(np.float32), round(-_db(float(env.min())), 1)


def normalize(x: np.ndarray, sr: int, target_lufs: float, ceiling_db: float = TRUE_PEAK_DB,
              limiter: bool = True) -> tuple[np.ndarray, dict]:
    """Gain to the LUFS target; overs above the true-peak ceiling go through the limiter (up to
    MAX_LIMIT_DB of reduction), then any remainder is plain gain, so very peaky clips land under target."""
    before = integrated_lufs(x, sr)
    if not math.isfinite(before):
        return x, {"lufs_in": None, "lufs": None, "gain_db": 0.0, "true_peak_db": None, "peak_limited": False}
    gain = target_lufs - before
    gr = 0.0
    for _ in range(4):  # limiting lowers loudness, so re-gain and re-limit until it converges
        y = x * np.float32(10 ** (gain / 20))
        tp = true_peak_db(y, sr)
        if not (tp > ceiling_db and limiter):
            break
        y, gr = limit(y, sr, ceiling_db)
        tp = true_peak_db(y, sr)
        miss = target_lufs - integrated_lufs(y, sr)
        if abs(miss) < 0.3 or gr >= MAX_LIMIT_DB:
            break
        gain += miss
    trimmed = False
    if tp > ceiling_db:
        drop = ceiling_db - tp - 0.05
        y = y * np.float32(10 ** (drop / 20))
        gain += drop
        tp = true_peak_db(y, sr)
        trimmed = True
    return y.astype(np.float32), {
        "lufs_in": round(before, 1), "lufs": round(integrated_lufs(y, sr), 1), "gain_db": round(gain, 1),
        "true_peak_db": round(tp, 1), "limiter_db": gr, "peak_limited": trimmed,
    }


def max_len_for(kind: str, seconds: float | None) -> float | None:
    """Longest clip kept after the onset for ui/sfx (the generator may render a longer window)."""
    if seconds is None or kind not in ("ui", "sfx"):
        return None
    return max(seconds * 1.5, seconds + 0.3)


def process(x: np.ndarray, sr: int, kind: str, loop: bool | None = None,
            crossfade_s: float = CROSSFADE_S, seconds: float | None = None) -> tuple[np.ndarray, dict]:
    """Full chain for one clip. Returns (samples, info). `loop` defaults to kind == 'ambience'.

    `seconds` (the def's requested length) caps ui/sfx clips at max_len_for() after the onset.
    """
    if kind not in LUFS_TARGET:
        raise ValueError(f"unknown kind {kind!r}")
    x = np.nan_to_num(np.asarray(x, dtype=np.float32))
    info: dict = {"in_seconds": round(len(x) / sr, 3)}
    loop = kind == "ambience" if loop is None else loop
    if kind != "ambience":
        x = to_mono(x)
    if loop:
        x = loop_crossfade(x, sr, crossfade_s)
        info["loop_crossfade_s"] = crossfade_s
    else:
        x = trim_silence(x, sr)
        cap = max_len_for(kind, seconds)
        if cap and len(x) > int(cap * sr):
            x = trim_silence(x[: int(cap * sr)], sr)
            info["capped_s"] = round(cap, 2)
        if len(x) == 0:
            info.update({"seconds": 0.0, "silent": True, "lufs": None})
            return x, info
        x = fades(x, sr)
    x, norm = normalize(x, sr, LUFS_TARGET[kind], limiter=kind != "ambience")
    info.update(norm)
    info["seconds"] = round(len(x) / sr, 3)
    info["channels"] = 1 if x.ndim == 1 else x.shape[1]
    return x, info


# ---------------------------------------------------------------- self-test


def _selftest() -> None:
    sr = 48000
    rng = np.random.default_rng(0)
    # 1) a 0.3 s 440 Hz ping with an exponential decay, padded by 0.4 s of near-silence each side
    t = np.arange(int(sr * 0.3)) / sr
    ping = (0.9 * np.sin(2 * np.pi * 440 * t) * np.exp(-t * 12)).astype(np.float32)
    x = np.concatenate([np.zeros(int(sr * 0.4)), ping, rng.normal(0, 1e-4, int(sr * 0.4))]).astype(np.float32)
    y, info = process(x, sr, "sfx")
    assert 0.3 <= info["seconds"] <= 0.36, info
    assert abs(y[0]) < 1e-3 and abs(y[-1]) < 1e-3, "fades"
    assert info["true_peak_db"] <= TRUE_PEAK_DB + 0.1, info
    assert info["peak_limited"] or abs(info["lufs"] - LUFS_TARGET["sfx"]) < 0.6, info
    print("sfx ping ok:", info)
    # 2) a short noise burst for voice
    burst = (rng.normal(0, 0.05, int(sr * 0.15)) * np.hanning(int(sr * 0.15))).astype(np.float32)
    y, info = process(burst, 24000, "effort")
    assert y.ndim == 1 and info["lufs"] is not None, info
    print("effort burst ok:", info)
    # 3) ambience loop: 6 s of soft stereo noise with a slow swell -> 4 s seamless loop
    swell = (0.6 + 0.4 * np.sin(np.arange(sr * 6) / sr * 2 * np.pi * 0.3))[:, None]
    n = (rng.normal(0, 0.05, (sr * 6, 2)) * swell).astype(np.float32)
    y, info = process(n, sr, "ambience")
    assert abs(info["seconds"] - 4.0) < 1e-3 and y.ndim == 2, info
    seam = float(np.abs(y[0] - y[-1]).max())
    step = float(np.median(np.abs(np.diff(y[:, 0]))))
    assert seam < max(10 * step, 0.02), (seam, step)
    assert abs(info["lufs"] - LUFS_TARGET["ambience"]) < 0.6, info
    print(f"ambience loop ok (seam jump {seam:.4f}, median step {step:.4f}):", info)
    # 4) a spiky click (crest factor ~30 dB) reaches the target through the limiter
    click = np.zeros(int(sr * 0.4), dtype=np.float32)
    click[2000:2040] = 0.9
    click[2040:] += (rng.normal(0, 0.01, len(click) - 2040) * np.exp(-np.arange(len(click) - 2040) / sr * 8))
    y, info = process(click, sr, "sfx")
    assert info["true_peak_db"] <= TRUE_PEAK_DB + 0.1 and info["limiter_db"] > 0, info
    print("spiky click ok:", info)
    # 5) silence -> empty
    y, info = process(np.zeros(sr, dtype=np.float32), sr, "ui")
    assert len(y) == 0 and info["silent"], info
    print("silence ok")
    print("selftest passed")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", nargs="?")
    ap.add_argument("output", nargs="?")
    ap.add_argument("--kind", default="sfx", choices=sorted(LUFS_TARGET))
    ap.add_argument("--loop", action="store_true", help="force the loop crossfade (default: ambience only)")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        _selftest()
        return
    if not args.input:
        ap.error("input wav required (or --selftest)")
    import soundfile as sf
    x, sr = sf.read(args.input, dtype="float32")
    y, info = process(x, sr, args.kind, loop=True if args.loop else None)
    print(info)
    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        sf.write(args.output, y, sr, subtype="PCM_16")
        print("->", args.output)
    elif info.get("silent"):
        sys.exit(1)


if __name__ == "__main__":
    main()
