"""MOSS-SoundEffect-v2.0 worker (ui / sfx / ambience). Runs in ~/.venvs/moss-sfx (torch 2.9, transformers 4.57,
moss_soundeffect_v2 from ~/.cache/moss-tts-src). Generation logic follows hero-battles scripts/gensfx/moss_sfx.py.

ops:
  generate  {prompt, negative_prompt, kind, seconds, seed, steps, cfg, sigma_shift, pad, min_latent, batch, window,
             count}  -> {takes: [{wav_b64 (post-processed), raw_b64, seconds, lufs, true_peak_db, reject}]}
"""

from __future__ import annotations

import io
import math
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from protocol import Channel, b64, serve  # noqa: E402

os.environ.setdefault("TORCHDYNAMO_DISABLE", "1")
os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
sys.path.insert(0, os.environ.get("LOCALGEN_MOSS_SRC", str(Path.home() / ".cache/moss-tts-src")))

import numpy as np  # noqa: E402
import soundfile as sf  # noqa: E402

import audio_post  # noqa: E402
import audio_qc  # noqa: E402

MODEL_ID = "OpenMOSS-Team/MOSS-SoundEffect-v2.0"
MAX_SECONDS = 30
LOOP_CROSSFADE_SECONDS = 2.0

state: dict = {"pipe": None, "torch": None}


def ceil_int(v: float) -> int:
    return int(math.ceil(v - 1e-9))


def ensure(ch: Channel):
    if state["pipe"] is not None:
        return state["pipe"]
    ch.progress(stage="loading", detail=MODEL_ID)
    import torch
    from moss_soundeffect_v2 import MossSoundEffectPipeline
    import mps_compat

    mps_compat.apply()
    dev = "mps" if torch.backends.mps.is_available() else "cpu"
    t0 = time.time()
    pipe = MossSoundEffectPipeline.from_pretrained(MODEL_ID, torch_dtype=torch.float32, device=dev)
    print(f"loaded {MODEL_ID} on {dev} in {time.time() - t0:.1f}s", flush=True)
    state.update(pipe=pipe, torch=torch)
    ch.loaded({"model": MODEL_ID})
    return pipe


def wav_b64(x: np.ndarray, sr: int) -> str:
    buf = io.BytesIO()
    sf.write(buf, np.asarray(x, dtype=np.float32), sr, format="WAV", subtype="PCM_16")
    return b64(buf.getvalue())


def op_generate(msg: dict, ch: Channel) -> dict:
    pipe = ensure(ch)
    torch = state["torch"]
    sr = int(pipe.sample_rate)
    kind = msg["kind"]
    seconds = float(msg["seconds"])
    gen = round(min(seconds + (LOOP_CROSSFADE_SECONDS if kind == "ambience" else 0.0), MAX_SECONDS), 1)
    pad = float(msg.get("pad", 0.5))
    mis = min(MAX_SECONDS, max(int(msg.get("min_latent", 5)), ceil_int(gen), ceil_int(gen + pad)))
    full = msg.get("window") == "full" and kind != "ambience"
    count = int(msg["count"])
    batch = max(1, int(msg.get("batch", 4)))
    prompt = f"{msg['prompt'].strip()} duration: {gen:.1f}s"
    takes = []
    t0 = time.time()
    for c, start in enumerate(range(0, count, batch)):
        ch.check_cancel()
        size = min(batch, count - start)
        seed = int(msg["seed"]) + c
        ch.progress(stage="generating", step=start, total=count)
        audio = pipe(
            prompt=[prompt] * size if size > 1 else prompt, append_duration_suffix=False,
            seconds=mis if full else gen, num_inference_steps=int(msg.get("steps", 50)),
            cfg_scale=float(msg.get("cfg", 4.0)), sigma_shift=float(msg.get("sigma_shift", 5.0)), seed=seed,
            negative_prompt=msg.get("negative_prompt") or "", max_inference_seconds=mis,
            progress_bar_cmd=lambda x, **_: x,
        )
        wavs = audio.detach().float().cpu().numpy()  # (B, C, T)
        if full:
            wavs = wavs[:, :, : max(1, wavs.shape[2] - int(sr * 0.05))]
        for b in range(wavs.shape[0]):
            x = wavs[b].T
            x = x[:, 0] if x.shape[1] == 1 else x
            y, info = audio_post.process(x, sr, kind, seconds=seconds)
            rej = audio_qc.qc(y, sr, kind, seconds, raw=x)
            takes.append({"wav_b64": wav_b64(y, sr), "raw_b64": wav_b64(x, sr), "seed": seed, "batch_index": b,
                          "seconds": info.get("seconds", 0.0), "lufs": info.get("lufs"),
                          "true_peak_db": info.get("true_peak_db"), "reject": rej})
        if torch.backends.mps.is_available():
            torch.mps.empty_cache()
    return {"takes": takes, "sample_rate": sr, "gen_seconds": gen, "max_inference_seconds": mis,
            "elapsed": round(time.time() - t0, 1)}


if __name__ == "__main__":
    serve({"generate": op_generate, "status": lambda m, ch: {"loaded": state["pipe"] is not None}})
