"""Stable Audio 3 worker (ui / sfx / ambience), pure MLX. Runs in ~/.venvs/sa3-mlx (mlx, numpy, sentencepiece,
soundfile, pyloudnorm) and imports the Stability MLX port from ~/.cache/sa3-mlx-src (LOCALGEN_SA3_SRC). Weights come
from the HF hub cache (stabilityai/stable-audio-3-optimized, MLX/*.npz; LOCALGEN_SA3_WEIGHTS = that MLX dir).

The generation path is scripts/sa3_mlx.py main() without the per-run model loading: T5Gemma, both DiTs, the SAME
decoders and (for audio-to-audio / inpainting) the SAME encoders stay resident once loaded, the same way
tread-lightly scripts/sfx-gen/sa3_batch.py ran many takes in one process. Same seed + settings = same audio as the
CLI (noise key = seed, sampler seed = seed + 1). Take i uses seed + i.

Variants: sm-sfx (DiT small SFX + SAME-S codec) and medium (DiT medium + SAME-L codec).
Licence: weights = Stability AI Community License (outputs owned by the user; commercial use needs a free
registration, Enterprise licence over $1M revenue); code = MIT.

ops:
  generate  {variant, prompt, negative_prompt, kind, seconds, seed, steps, cfg, count,
             init_audio_b64?, init_noise_level?, inpaint_range? [start, end]}
            -> {takes: [{wav_b64 (post-processed), raw_b64, seed, seconds, lufs, true_peak_db, reject, pre_peak}]}
"""

from __future__ import annotations

import glob
import io
import math
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from protocol import Cancelled, Channel, b64, serve, unb64  # noqa: E402

SA3_SRC = os.environ.get("LOCALGEN_SA3_SRC", str(Path.home() / ".cache/sa3-mlx-src"))
sys.path.insert(0, str(Path(SA3_SRC) / "scripts"))
sys.path.insert(0, SA3_SRC)

import numpy as np  # noqa: E402
import soundfile as sf  # noqa: E402

import audio_post  # noqa: E402
import audio_qc  # noqa: E402

REPO_ID = "stabilityai/stable-audio-3-optimized"
SAMPLE_RATE = 44100
MAX_SECONDS = 120.0
LOOP_CROSSFADE_SECONDS = 2.0  # same as moss_sfx_worker / audio_post.CROSSFADE_S
SFX_TAIL_PAD = 0.5            # ui/sfx render a little longer than asked; audio_post trims + caps (as the bake-off)
VARIANTS = {"sm-sfx": "same-s", "medium": "same-l"}

state: dict = {"m": None, "t5": None, "dit": {}, "cond": {}, "dec": {}, "enc": {}}


def weights_dir() -> Path:
    d = os.environ.get("LOCALGEN_SA3_WEIGHTS")
    if d and Path(d).is_dir():
        return Path(d)
    hub = Path(os.environ.get("HF_HUB_CACHE") or Path.home() / ".cache/huggingface/hub")
    snaps = sorted(glob.glob(str(hub / ("models--" + REPO_ID.replace("/", "--")) / "snapshots/*/MLX")),
                   key=os.path.getmtime)
    if not snaps:
        raise FileNotFoundError(f"{REPO_ID} MLX weights not in {hub}")
    return Path(snaps[-1])


def sa3(ch: Channel):
    """Import the MLX port once; weights resolve from the hub cache (never downloaded here)."""
    if state["m"] is None:
        ch.progress(stage="loading", detail="sa3 mlx modules")
        import sa3_mlx

        wd = weights_dir()

        def ensure_local(rel: str, verbose: bool = True) -> Path:
            p = wd / Path(rel).name
            if not p.exists():
                raise FileNotFoundError(f"SA3 weight missing: {p} (copy it into the HF hub cache; no auto-download)")
            return p

        sa3_mlx.ensure_local = ensure_local
        state["m"] = sa3_mlx
    return state["m"]


def report(ch: Channel) -> None:
    ch.loaded({"model": REPO_ID, "dit": sorted(state["dit"]), "decoders": sorted(state["dec"]),
               "encoders": sorted(state["enc"]), "t5gemma": state["t5"] is not None})


def t5(ch: Channel):
    if state["t5"] is None:
        m = sa3(ch)
        ch.progress(stage="loading", detail="T5Gemma")
        state["t5"] = m.T5Gemma.from_npz(str(m.ensure_local(m.T5GEMMA_NPZ_REL)))
    return state["t5"]


def dit(ch: Channel, variant: str):
    if variant not in state["dit"]:
        m = sa3(ch)
        ch.progress(stage="loading", detail=f"DiT {variant}")
        t0 = time.time()
        # T_lat only sizes an unused zero buffer: the forward pass builds its zeros at the input length.
        model, ckpt = m.load_dit(variant, T_lat=256, dtype=m.mx.float16)
        state["dit"][variant] = model
        state["cond"][variant] = m.load_conditioner_from_npz(ckpt, prefix="cond.")
        print(f"loaded DiT {variant} in {time.time() - t0:.1f}s", flush=True)
    return state["dit"][variant], state["cond"][variant]


def decoder(ch: Channel, name: str):
    if name not in state["dec"]:
        ch.progress(stage="loading", detail=f"decoder {name}")
        m = sa3(ch)
        state["dec"][name] = m.load_decoder(name, m.mx.float32)
    return state["dec"][name]


def encoder(ch: Channel, name: str):
    if name not in state["enc"]:
        ch.progress(stage="loading", detail=f"encoder {name}")
        m = sa3(ch)
        state["enc"][name] = m.load_encoder(name, m.mx.float32)
    return state["enc"][name]


def wav_b64(x: np.ndarray, sr: int) -> str:
    buf = io.BytesIO()
    sf.write(buf, np.asarray(x, dtype=np.float32), sr, format="WAV", subtype="PCM_16")
    return b64(buf.getvalue())


def decode_init_audio(data: bytes) -> np.ndarray:
    """Any audio file (bytes) -> (2, T) float32 at 44.1 kHz, via ffmpeg pipes (nothing touches the disk)."""
    ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    r = subprocess.run([ffmpeg, "-v", "error", "-i", "pipe:0", "-f", "f32le", "-ar", str(SAMPLE_RATE), "-ac", "2",
                        "pipe:1"], input=data, capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg could not decode the init audio: {r.stderr.decode(errors='replace')[:300]}")
    return np.frombuffer(r.stdout, dtype=np.float32).reshape(-1, 2).T.copy()


def free_cache(m) -> None:
    fn = getattr(m.mx, "clear_cache", None) or getattr(getattr(m.mx, "metal", None), "clear_cache", None)
    if fn:
        fn()


def render(ch: Channel, variant: str, prompt: str, negative: str, gen_seconds: float, seed: int, steps: int,
           cfg: float, init_audio: np.ndarray | None, sigma_max: float, inpaint: tuple | None,
           on_step) -> np.ndarray:
    """One take: sa3_mlx.main() steps 1-5 with resident models. Returns (2, T) float32 (unclipped)."""
    m = sa3(ch)
    mx = m.mx
    dtype = mx.float16
    dec_name = VARIANTS[variant]
    T_lat = max(1, math.ceil(gen_seconds * SAMPLE_RATE / m.SAMPLES_PER_LATENT))

    enc = t5(ch)
    model, (padding_emb, secs_embedder) = dit(ch, variant)
    embeds, mask = enc.encode([prompt], max_len=256)
    embeds = embeds.astype(dtype)
    embeds_padded = m.apply_prompt_padding(embeds, mask, padding_emb.astype(dtype))
    seconds_embed = secs_embedder(gen_seconds).astype(dtype)
    cross_attn = mx.concatenate([embeds_padded, seconds_embed], axis=1)
    global_cond = seconds_embed[:, 0, :]
    null_cross_attn = None
    if cfg != 1.0:
        if negative:
            ne, nm = enc.encode([negative], max_len=256)
            np_ = m.apply_prompt_padding(ne.astype(dtype), nm, padding_emb.astype(dtype))
            null_cross_attn = mx.concatenate([np_, seconds_embed], axis=1)
        else:
            null_cross_attn = mx.zeros_like(cross_attn)
        mx.eval(null_cross_attn)
    mx.eval(cross_attn, global_cond)

    init_latents = None
    if init_audio is not None:
        enc_model, pad_mod = encoder(ch, dec_name)
        enc_T_lat = T_lat
        if (T_lat * 16) % pad_mod != 0:
            enc_T_lat = math.ceil((T_lat * 16) / pad_mod) * pad_mod // 16
        target = enc_T_lat * m.SAMPLES_PER_LATENT
        a = init_audio[:, :target] if init_audio.shape[-1] >= target else \
            np.pad(init_audio, ((0, 0), (0, target - init_audio.shape[-1])))
        patches_np = m.patch_audio(a[None, ...].astype(np.float32), patch_size=256)
        init_latents = enc_model(mx.array(patches_np))[..., :T_lat]
        mx.eval(init_latents)
        init_latents = init_latents.astype(dtype)

    sigmas = m.build_pingpong_schedule(steps, sigma_max=sigma_max, use_logsnr_shift=True)
    pure = mx.random.normal((1, 256, T_lat), dtype=dtype, key=mx.random.key(seed))
    noise = init_latents * (1.0 - sigma_max) + pure * sigma_max \
        if init_latents is not None and inpaint is None else pure
    mx.eval(noise)

    local_add_cond = paste_back = None
    if inpaint is not None:
        s0 = max(0, int(round(inpaint[0] * SAMPLE_RATE / m.SAMPLES_PER_LATENT)))
        s1 = min(T_lat, int(round(inpaint[1] * SAMPLE_RATE / m.SAMPLES_PER_LATENT)))
        mask_np = np.ones((1, 1, T_lat), dtype=np.float32)
        mask_np[:, :, s0:s1] = 0.0
        imask = mx.array(mask_np)
        masked = init_latents.astype(mx.float32) * imask
        local_add_cond = mx.concatenate([imask, masked], axis=1).transpose(0, 2, 1).astype(dtype)
        paste_back = (init_latents, imask)

    def model_fn(x, t):
        if cfg == 1.0:
            return model(x, t, cross_attn, global_cond, local_add_cond=local_add_cond)
        x2 = mx.concatenate([x, x], axis=0)
        t2 = mx.concatenate([t, t], axis=0)
        cross2 = mx.concatenate([cross_attn, null_cross_attn], axis=0)
        global2 = mx.concatenate([global_cond, global_cond], axis=0)
        lac2 = None if local_add_cond is None else mx.concatenate([local_add_cond, local_add_cond], axis=0)
        cond_v, uncond_v = mx.split(model(x2, t2, cross2, global2, local_add_cond=lac2), 2, axis=0)
        sigma = t.reshape(-1, 1, 1).astype(mx.float32)
        cond_d = x.astype(mx.float32) - cond_v.astype(mx.float32) * sigma
        uncond_d = x.astype(mx.float32) - uncond_v.astype(mx.float32) * sigma
        diff = cond_d - uncond_d
        # APG 1.0 (the CLI default): keep only the part of the guidance orthogonal to cond_d.
        norm = mx.sqrt((cond_d * cond_d).sum(axis=(-2, -1), keepdims=True))
        unit = cond_d / mx.maximum(norm, 1e-8)
        diff = diff - (diff * unit).sum(axis=(-2, -1), keepdims=True) * unit
        cfg_d = cond_d + (cfg - 1.0) * diff
        return ((x.astype(mx.float32) - cfg_d) / sigma).astype(x.dtype)

    latents = m.sample_flow_pingpong(model_fn, noise, sigmas, seed=seed + 1, paste_back=paste_back, on_step=on_step)
    mx.eval(latents)

    dec, chunk_fn, (chunk, ovl) = decoder(ch, dec_name)
    lat = latents.astype(mx.float32)
    if T_lat > chunk + 2 * ovl:
        patches = chunk_fn(dec, lat, chunk, ovl)
    elif T_lat % 2 == 0:
        patches = dec(lat)
    elif T_lat > 6:
        patches = chunk_fn(dec, lat, 2, 2)
    else:
        patches = dec(mx.concatenate([lat, lat[..., -1:]], axis=-1))[..., : T_lat * 16]
    audio = m.patched_decode(patches, patch_size=256, channels=2)
    mx.eval(audio)
    out = np.array(audio.astype(mx.float32))[0]
    n = int(round(gen_seconds * SAMPLE_RATE))
    out = out[..., :n] if out.shape[-1] > n else out
    if not np.isfinite(out).all():
        raise RuntimeError("SA3 produced non-finite samples")
    return out


def op_generate(msg: dict, ch: Channel) -> dict:
    variant = msg.get("variant") or "sm-sfx"
    if variant not in VARIANTS:
        raise ValueError(f"variant must be one of {', '.join(VARIANTS)}")
    kind = msg["kind"]
    seconds = float(msg["seconds"])
    count = int(msg["count"])
    steps = max(1, int(msg.get("steps") or 8))
    cfg = float(msg.get("cfg") or 1.0)
    sigma_max = float(msg.get("init_noise_level") or 1.0)
    init_audio = decode_init_audio(unb64(msg["init_audio_b64"])) if msg.get("init_audio_b64") else None
    inpaint = tuple(float(v) for v in msg["inpaint_range"]) if msg.get("inpaint_range") else None
    if inpaint is not None and init_audio is None:
        raise ValueError("inpaint_range needs init audio")
    if sigma_max < 0.01:
        raise ValueError("init_noise_level must be >= 0.01")
    if init_audio is not None:  # variations render the reference's own length (plus the loop overlap for ambience)
        gen = seconds + (LOOP_CROSSFADE_SECONDS if kind == "ambience" else 0.0)
    else:
        gen = seconds + (LOOP_CROSSFADE_SECONDS if kind == "ambience" else SFX_TAIL_PAD)
    gen = round(min(max(gen, 0.1), MAX_SECONDS), 2)
    if inpaint is not None and not (0 <= inpaint[0] < inpaint[1] <= gen):
        raise ValueError(f"inpaint_range must satisfy 0 <= start < end <= {gen}")
    prompt = (msg.get("prompt") or "").strip()
    negative = (msg.get("negative_prompt") or "").strip()
    takes = []
    t0 = time.time()
    for i in range(count):
        ch.check_cancel()
        seed = int(msg["seed"]) + i
        ch.progress(stage="generating", step=i, total=count)

        def on_step(s, total, i=i):
            ch.check_cancel()
            ch.progress(stage="sampling", step=i, total=count, detail=f"take {i + 1}/{count} step {s}/{total}")

        t1 = time.time()
        x2 = render(ch, variant, prompt, negative, gen, seed, steps, cfg, init_audio, sigma_max, inpaint, on_step)
        report(ch)
        x = x2.T  # (T, 2)
        pre_peak = float(np.abs(x).max()) if x.size else 0.0
        raw = x * (0.999 / pre_peak) if pre_peak > 0.999 else x  # CFG > 1 overshoots; never hard-clip the raw
        y, info = audio_post.process(x, SAMPLE_RATE, kind, seconds=seconds)
        rej = audio_qc.qc(y, SAMPLE_RATE, kind, seconds, raw=raw)
        takes.append({"wav_b64": wav_b64(y, SAMPLE_RATE) if len(y) else "", "raw_b64": wav_b64(raw, SAMPLE_RATE),
                      "seed": seed, "seconds": info.get("seconds", 0.0), "lufs": info.get("lufs"),
                      "true_peak_db": info.get("true_peak_db"), "reject": rej, "pre_peak": round(pre_peak, 4),
                      "render_s": round(time.time() - t1, 2)})
        free_cache(state["m"])
    return {"takes": takes, "sample_rate": SAMPLE_RATE, "gen_seconds": gen, "variant": variant,
            "decoder": VARIANTS[variant], "elapsed": round(time.time() - t0, 1)}


def op_unload_variant(msg: dict, ch: Channel) -> dict:
    v = msg.get("variant")
    for d in ("dit", "cond"):
        state[d].pop(v, None)
    if v in VARIANTS:
        state["dec"].pop(VARIANTS[v], None)
        state["enc"].pop(VARIANTS[v], None)
    if state["m"]:
        import gc
        gc.collect()
        free_cache(state["m"])
    report(ch)
    return {"dit": sorted(state["dit"])}


if __name__ == "__main__":
    serve({"generate": op_generate, "unload_variant": op_unload_variant,
           "status": lambda m, ch: {"dit": sorted(state["dit"]), "t5gemma": state["t5"] is not None}})
