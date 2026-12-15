"""Qwen-Image 2.1 worker. Runs inside Unsloth Studio's Python env (diffusers with QwenImage21Pipeline + gguf + torch MPS)
and reuses Studio's GGUF loading shims, exactly like hero-battles scripts/genart/qwen_image.py.

The text encoder (Qwen3-VL-8B), VAE and processor load once from the base repo; the GGUF transformer is swapped per
variant (base / turbo), so switching variants costs one transformer load, not a full pipeline load.

ops:
  generate  {variant, gguf, base, prompt, negative_prompt?, width, height, steps, cfg, sigmas?, scheduler_overrides?,
             seed, images_b64?: [png/jpg base64], alpha, tileable, target?: [w, h], trim}
            -> {png_b64 (post-processed), raw_b64 (untouched model output), seconds, size, mode, notes}
  status    {}
"""

from __future__ import annotations

import gc
import io
import logging
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from protocol import Channel, b64, serve, unb64  # noqa: E402

os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")

import torch  # noqa: E402
import diffusers  # noqa: E402
from PIL import Image  # noqa: E402

import image_post  # noqa: E402

log = logging.getLogger("qwen-image-worker")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stderr)

DTYPE = torch.bfloat16
DEVICE = "mps" if torch.backends.mps.is_available() else "cpu"
DEQUANTIZE = os.environ.get("LOCALGEN_IMAGE_DEQUANTIZE", "1") != "0"

state: dict = {"pipe": None, "base": None, "gguf": None, "variant": None, "schedulers": {}}


def _shims() -> None:
    from studio.backend.core.inference import diffusion as studio

    studio._register_unregistered_single_file_classes(log)
    studio._install_gguf_prefix_strip(diffusers.QwenImage21Transformer2DModel, log)
    studio._install_gguf_dim_restore(log)


def _load_transformer(gguf: str, base: str):
    t0 = time.time()
    tr = diffusers.QwenImage21Transformer2DModel.from_single_file(
        gguf, config=base, subfolder="transformer", torch_dtype=DTYPE,
        quantization_config=diffusers.GGUFQuantizationConfig(compute_dtype=DTYPE), local_files_only=True,
    )
    log.info("transformer %s loaded in %.1fs", Path(gguf).name, time.time() - t0)
    if DEQUANTIZE:
        # diffusers' GGUFLinear dequantizes every weight on every forward pass, which on MPS costs ~3x per step
        # (Q8_0 turbo: ~16 s/step vs ~5 s/step dense). Expand once to plain bf16 nn.Linear: ~14 GB instead of 7.6.
        from diffusers.quantizers.gguf.utils import _dequantize_gguf_and_restore_linear

        t1 = time.time()
        from diffusers.quantizers.gguf.utils import GGUFParameter, dequantize_gguf_tensor

        tr = _dequantize_gguf_and_restore_linear(tr) or tr
        # Non-Linear tensors (norm weights ...) stored as BF16/quantized in some GGUFs stay
        # GGUFParameters holding raw bytes (4096 bf16 values -> 8192 bytes); expand those too.
        for mod in tr.modules():
            for pname, param in list(mod.named_parameters(recurse=False)):
                if isinstance(param, GGUFParameter):
                    mod._parameters[pname] = torch.nn.Parameter(dequantize_gguf_tensor(param).to(DTYPE),
                                                                requires_grad=False)
        tr.hf_quantizer = None
        tr.is_quantized = False
        tr.to(DTYPE)
        log.info("dequantized to %s in %.1fs", DTYPE, time.time() - t1)
    return tr


def _free() -> None:
    gc.collect()
    if DEVICE == "mps":
        torch.mps.empty_cache()


def ensure(variant: str, gguf: str, base: str, ch: Channel) -> object:
    pipe = state["pipe"]
    if pipe is not None and state["base"] == base and state["gguf"] == gguf:
        return pipe
    if pipe is None or state["base"] != base:
        state["pipe"] = None
        _free()
        _shims()
        ch.progress(stage="loading", detail=f"Qwen-Image pipeline + {variant} transformer")
        t0 = time.time()
        tr = _load_transformer(gguf, base)
        pipe = diffusers.QwenImage21Pipeline.from_pretrained(base, transformer=tr, torch_dtype=DTYPE,
                                                             local_files_only=True)
        pipe.to(DEVICE)
        pipe.set_progress_bar_config(disable=True)
        state["schedulers"] = {"default": pipe.scheduler}
        log.info("pipeline loaded in %.1fs", time.time() - t0)
    else:
        ch.progress(stage="loading", detail=f"swapping transformer -> {variant}")
        pipe.transformer = None
        _free()
        pipe.transformer = _load_transformer(gguf, base).to(DEVICE)
    state.update(pipe=pipe, base=base, gguf=gguf, variant=variant)
    ch.loaded({"variant": variant, "transformer": Path(gguf).name})
    return pipe


def scheduler_for(pipe, overrides: dict | None):
    if not overrides:
        return state["schedulers"]["default"]
    key = repr(sorted(overrides.items()))
    if key not in state["schedulers"]:
        base_cfg = state["schedulers"]["default"].config
        state["schedulers"][key] = type(state["schedulers"]["default"]).from_config(base_cfg, **overrides)
    return state["schedulers"][key]


def op_generate(msg: dict, ch: Channel) -> dict:
    pipe = ensure(msg["variant"], msg["gguf"], msg["base"], ch)
    pipe.scheduler = scheduler_for(pipe, msg.get("scheduler_overrides"))
    sigmas = msg.get("sigmas")
    steps = len(sigmas) if sigmas else int(msg.get("steps") or 40)
    cfg = float(msg.get("cfg") or 1.0)
    w, h = int(msg["width"]), int(msg["height"])

    marks = [time.time()]

    def on_step(p, i, t, kw):
        marks.append(time.time())
        ch.progress(stage="denoising", step=i + 1, total=steps)
        if ch.cancel.is_set():
            p._interrupt = True
        return kw

    kwargs = dict(prompt=msg["prompt"], width=w, height=h, num_inference_steps=steps, true_cfg_scale=cfg,
                  generator=torch.Generator("cpu").manual_seed(int(msg["seed"])), callback_on_step_end=on_step)
    if sigmas:
        kwargs["sigmas"] = sigmas
    if cfg > 1.0 and msg.get("negative_prompt"):
        kwargs["negative_prompt"] = msg["negative_prompt"]
    images = msg.get("images_b64") or []
    if images:
        conds = []
        for data in images:
            im = Image.open(io.BytesIO(unb64(data)))
            im.load()
            conds.append(im.convert("RGBA"))
        kwargs["image"] = conds
        kwargs["output_resolution"] = max(512, min(1024, max(w, h)))
    ch.progress(stage="denoising", step=0, total=steps)
    t0 = time.time()
    img = pipe(**kwargs).images[0]
    dt = time.time() - t0
    step_s = [round(b - a, 2) for a, b in zip(marks, marks[1:])]
    log.info("%dx%d %d steps in %.1fs (first step incl. prompt encode %.1fs, steps %s, decode %.1fs)", w, h, steps, dt,
             step_s[0] if step_s else 0, step_s[1:], time.time() - marks[-1] if len(marks) > 1 else 0)
    _free()
    ch.check_cancel()
    target = tuple(msg["target"]) if msg.get("target") else None
    final, notes = image_post.postprocess(img, alpha=bool(msg.get("alpha")), tileable=bool(msg.get("tileable")),
                                          target=target, trim=bool(msg.get("trim", True)))
    raw_buf, out_buf = io.BytesIO(), io.BytesIO()
    img.save(raw_buf, "PNG")
    final.save(out_buf, "PNG")
    return {"seconds": round(dt, 1), "render": [w, h], "size": list(final.size), "mode": final.mode, "notes": notes,
            "steps": steps, "png_b64": b64(out_buf.getvalue()), "raw_b64": b64(raw_buf.getvalue())}


def op_status(msg: dict, ch: Channel) -> dict:
    return {"variant": state["variant"], "gguf": state["gguf"], "device": DEVICE}


if __name__ == "__main__":
    serve({"generate": op_generate, "status": op_status})
