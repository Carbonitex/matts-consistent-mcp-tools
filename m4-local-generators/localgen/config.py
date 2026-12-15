"""Paths, model registry and tunables. Everything can be overridden with LOCALGEN_* environment variables
or config.json in this folder (same keys as DEFAULTS, lower-case)."""

from __future__ import annotations

import glob
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / ".run"
LOGS = ROOT / ".logs"
WORKERS = ROOT / "workers"
SOCKET = RUN / "daemon.sock"
HUB = Path(os.environ.get("HF_HUB_CACHE") or Path.home() / ".cache" / "huggingface" / "hub")

LIBRARIES = {
    "image": ROOT / "image-generator" / "library",
    "sound": ROOT / "sound-generator" / "library",
}

DEFAULTS: dict = {
    # Memory tier: "auto" picks from installed RAM (< 48 GB: small, < 96 GB: medium, else large); or force one.
    # A tier only changes defaults (see TIERS below); anything set in config.json / LOCALGEN_* still wins.
    "memory_tier": "auto",
    # RAM to plan for (GB); 0 = what this Mac has. Set lower to cap localgen, or to try a smaller tier's limits.
    "memory_ram_gb": 0,
    # Unified memory the daemon may hand to resident models (GB); 0 = RAM minus the tier's reserve
    # (128 GB -> 104, 64 GB -> 52, 32 GB -> 24). Engines are evicted LRU to stay under it.
    "memory_budget_gb": 0,
    # Engines that never share memory: loading one first stops the others (waiting for a busy one to finish).
    # Comma-separated; empty disables. The default director (Qwen4-35B-A3B, ~26-34 GB) and Qwen-Image (up to ~65 GB)
    # fit together on a 128 GB Mac (tested: >= 35% free, no swap growth). With a bigger director set
    # "director,qwen-image": a ~52 GB director next to a rendering Qwen-Image worker exhausted swap and panicked the
    # Mac (watchdog timeout) twice on 2026-10-11.
    "exclusive_engines": "",
    # Before starting an engine, idle engines are also evicted until the OS reports at least its estimate plus this
    # much free (kern.memorystatus_level), whatever the budget arithmetic says.
    "memory_headroom_gb": 12,
    # Emergency brake: if system free memory stays below this percentage, the largest running engine is killed (its
    # job fails) before swap runs out and the kernel panics. 0 disables.
    "memory_guard_free_percent": 6,
    # Unload an engine after this many idle minutes (0 = never).
    "idle_unload_minutes": 20,
    # The daemon exits after this many idle minutes with nothing loaded and no jobs (0 = never).
    "daemon_idle_exit_minutes": 180,
    # Python interpreters for the worker processes (each model family lives in its own env).
    # Qwen-Image worker env: uv venv --python 3.13 .venvs/qwen-image && uv pip install --python
    # .venvs/qwen-image/bin/python -r workers/requirements-qwen-image.txt
    "qwen_image_python": str(ROOT / ".venvs/qwen-image/bin/python"),
    "moss_sfx_python": str(Path.home() / ".venvs/moss-sfx/bin/python"),
    "moss_voice_python": str(Path.home() / ".venvs/moss-voice/bin/python"),
    "moss_src": str(Path.home() / ".cache/moss-tts-src"),
    # Stable Audio 3 (MLX port): venv with mlx/numpy/sentencepiece/soundfile/pyloudnorm, and the copied
    # optimized/mlx source (scripts/ + models/defs/, MIT, LICENSE/NOTICE alongside). Weights: SA3_REPO in the hub cache.
    "sa3_python": str(Path.home() / ".venvs/sa3-mlx/bin/python"),
    "sa3_src": str(Path.home() / ".cache/sa3-mlx-src"),
    # Director (llama.cpp server).
    "llama_server": str(ROOT / "vendor/llama.cpp/build/bin/llama-server"),
    # Qwen4-35B-A3B (Apache-2.0, MoE: 256 experts, 8 active, ~3B active params, vision). On an M4 Max: ~70 tok/s,
    # ~5 s per image prompt (vision included). Tested alternatives (see README): Muse Glimmer 30B (dense, ~13 s),
    # the same model on MLX (~6 s), Qwen3.8-Flash-Next GSQ-RCO (~10 s, ~52 GB).
    "director_repo": "unsloth/Qwen4-35B-A3B-GGUF",
    "director_quant": "UD-Q4_K_XL",  # GGUF in a <quant>/ folder, or a top-level file whose name contains it
    "director_mmproj": "mmproj-BF16.gguf",  # vision projector glob in director_repo ("" = none)
    # Speculative decoding: drafter file glob in director_repo and its --spec-type ("" = off). Off by default:
    # Qwen4-35B-A3B's DFlash drafter made it ~10% slower (3B active params are already cheap per token). Worth it on
    # dense models, e.g. Muse Glimmer 30B: "dflash-kquant.gguf", ~15% faster.
    "director_draft": "",
    "director_draft_type": "draft-dflash",
    # For models that reason before every answer whatever the template says (Muse Glimmer): when a call doesn't ask
    # for reasoning, pre-fill an empty reasoning block and continue from the answer. Qwen models honour
    # enable_thinking=false, so it stays off.
    "director_skip_reasoning_prefill": False,
    # Extra llama-server load flags. The Qwen3.8-Flash-Next GSQ-RCO quants want "--load-mode mmap --lazy-mode on"
    # (keeps their 29 GB n-gram shard on disk); on other models they slow prompt processing ~2.5x.
    "director_load_args": "",
    "director_gb": 36.0,  # resident memory estimate used for eviction (model + mmproj + drafter + KV cache)
    "director_port": 8739,
    "director_ctx": 32768,
    "director_extra_args": "",
    # Localhost gallery (read-only web UI over both libraries); 0 disables it.
    "gallery_port": 8740,
    # Public one-shot API: ONLY POST /generate-image (+ GET /health), no auth. 0 disables.
    # Loopback by default; set public_api_host to "0.0.0.0" to serve it on every IPv4 interface (e.g. your LAN).
    "public_api_port": 8741,
    "public_api_host": "127.0.0.1",
    # Public requests allowed in flight at once (queued + rendering); more get 503.
    "public_api_max_inflight": 4,
    # Remote JSON API (localgen/remote_api.py): submit / poll / fetch image and sound jobs, results kept in the libraries.
    # Bound broadly, but only loopback and remote_api_allow peers get an answer, and every non-loopback request needs
    # the bearer key in remote_api_key_file ("" = .secrets/remote-api.key, created 0600 on first start). 0 disables.
    "remote_api_port": 8742,
    "remote_api_host": "0.0.0.0",
    "remote_api_allow": "",  # extra peers allowed besides loopback, comma-separated CIDRs (e.g. a VPN subnet)
    "remote_api_key_file": "",
    "remote_api_max_active": 6,  # remote jobs queued + running at once; more get 429
    # Stateless one-shot jobs on the remote API (/v1/oneshot/*, localgen/oneshot.py): nothing is written to the
    # libraries, results are held in memory only until fetched or until this TTL after the job finishes.
    # (oneshot_max_held_mb counts only finished, unfetched results.)
    "oneshot_max_active": 8,            # one-shot jobs queued + running at once; more get 429
    "oneshot_result_ttl_seconds": 600,  # finished results (and failed/cancelled job status) are dropped after this
    "oneshot_max_held_mb": 1024,        # unfetched result bytes held at once; new one-shot jobs get 503 above it
    "oneshot_max_body_mb": 48,          # request body cap for one-shot submits (reference images / voice clips)
    # Extra Qwen-Image 2.1 transformer GGUFs, added next to base / turbo (a JSON object in config.json or
    # LOCALGEN_EXTRA_IMAGE_MODELS): {"name": {"repo": "owner/repo-GGUF", "pattern": "file-glob-*.gguf",
    # "steps": 40, "cfg": 1.0, "label": "shown in the web UI", "about": "shown by list_models"}}.
    # Only repo and pattern are required. Fine-tunes of Qwen-Image 2.1 only (the text encoder / VAE come from base).
    "extra_image_models": {},
    # Model preselected on the generator web page.
    "webui_default_model": "base",
    # ---- Qwen-Image memory settings (the small tier changes these)
    # Expand the GGUF transformer to bf16 once (~14 GB, ~3x faster per step) instead of keeping it quantized.
    "image_dequantize": True,
    # Keep the 17.5 GB text encoder loaded between jobs. false: it is dropped when denoising starts and reloaded
    # (a few seconds from disk) at the start of the next job.
    "image_text_encoder_resident": True,
    # Transformer quant to load, e.g. "Q4_K_M" (file qwen-image-2.1[-turbo]-Q4_K_M.gguf); "" = the downloaded one.
    "image_quant": "",
    # Render "base" requests with turbo instead (8 steps instead of 40), noted in the result.
    "image_force_turbo": False,
    "image_max_megapixels": 1.0,       # default render size cap
    "image_megapixels_cap": 2.0,       # hard cap on requested max_megapixels
    "image_condition_resolution": 1024,  # max side reference images are resized to (activations grow with it)
    "qwen_image_gb": 64.0,             # resident memory estimate for the Qwen-Image worker
}

# Per-tier defaults, applied under config.json / LOCALGEN_*. "large" is the plain DEFAULTS above.
TIERS: dict[str, dict] = {
    # 32 GB Macs. Never more than one big model at a time; quantized Q4 transformer (~4 GB) with turbo's 8 steps to
    # make up for quantized steps being ~3x slower; text encoder only while encoding; smaller renders; the 3-bit
    # director with its Engram table left on SSD.
    "small": {
        "memory_reserve_gb": 8,
        "exclusive_engines": "director,qwen-image",
        "image_dequantize": False, "image_text_encoder_resident": False, "image_quant": "Q4_K_M",
        "image_force_turbo": True, "image_max_megapixels": 0.6, "image_megapixels_cap": 0.75,
        "image_condition_resolution": 512, "qwen_image_gb": 18.0,
        "director_quant": "UD-IQ3_XXS", "director_load_args": "--load-mode mmap --lazy-mode on",
        "director_gb": 18.0, "director_ctx": 16384,
    },
    # 64 GB Macs: the full-speed image pipeline, but the director and Qwen-Image take turns.
    "medium": {
        "memory_reserve_gb": 12,
        "exclusive_engines": "director,qwen-image",
        "director_load_args": "--load-mode mmap --lazy-mode on", "director_gb": 30.0, "qwen_image_gb": 48.0,
    },
    "large": {"memory_reserve_gb": 24},
}


def total_ram_gb() -> float:
    forced = os.environ.get("LOCALGEN_MEMORY_RAM_GB") or _file_config().get("memory_ram_gb")
    if forced and float(forced) > 0:
        return float(forced)
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30
    except (ValueError, OSError):
        return 128.0


def _file_config() -> dict:
    p = ROOT / "config.json"
    if p.exists():
        try:
            return {k.lower(): v for k, v in json.loads(p.read_text()).items()}
        except Exception:
            return {}
    return {}


def tier() -> str:
    t = str(os.environ.get("LOCALGEN_MEMORY_TIER") or _file_config().get("memory_tier") or "auto").lower()
    if t in TIERS:
        return t
    ram = total_ram_gb()
    return "small" if ram < 48 else "medium" if ram < 96 else "large"


def get(key: str):
    env = os.environ.get("LOCALGEN_" + key.upper())
    base = DEFAULTS[key]
    default = TIERS[tier()].get(key, base) if key != "memory_tier" else base
    val = env if env is not None else _file_config().get(key, default)
    if key == "memory_budget_gb" and not float(val):
        return int(round(total_ram_gb() - TIERS[tier()]["memory_reserve_gb"]))
    if isinstance(base, bool):
        return str(val).lower() in ("1", "true", "yes", "on")
    if isinstance(base, int) and not isinstance(val, int):
        return int(float(val))
    if isinstance(base, float):
        return float(val)
    return val


def snapshot(repo: str) -> Path | None:
    """Newest local snapshot dir of an HF repo, or None."""
    d = HUB / ("models--" + repo.replace("/", "--")) / "snapshots"
    if not d.is_dir():
        return None
    snaps = sorted(d.iterdir(), key=lambda p: p.stat().st_mtime)
    return snaps[-1] if snaps else None


def snapshots(repo: str) -> list[Path]:
    """All local snapshot dirs of an HF repo, newest first (a file downloaded after the repo was updated lands in a
    new snapshot, while earlier files stay in the old one)."""
    d = HUB / ("models--" + repo.replace("/", "--")) / "snapshots"
    return sorted(d.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True) if d.is_dir() else []


def _hub_hits(repo: str, pattern: str) -> list[str]:
    seen, hits = set(), []
    for snap in snapshots(repo):
        for f in sorted(glob.glob(str(snap / pattern))):
            rel = os.path.relpath(f, snap)
            if rel not in seen:
                seen.add(rel)
                hits.append(f)
    return hits


def hub_file(repo: str, pattern: str) -> str | None:
    hits = _hub_hits(repo, pattern)
    return hits[0] if hits else None


# Best first: when several quants of a model are downloaded and none is configured, use the best one.
QUANT_RANK = ["BF16", "F16", "Q8_0", "Q6_K_XL", "Q6_K", "Q5_K_M", "Q5_K_S", "Q4_K_M", "Q4_K_S", "Q3_K_XL", "Q3_K_M",
              "Q3_K_S", "Q2_K"]


def best_quant_file(repo: str, pattern: str) -> str | None:
    hits = _hub_hits(repo, pattern)
    rank = lambda f: next((i for i, q in enumerate(QUANT_RANK) if f"-{q}." in Path(f).name), len(QUANT_RANK))
    return min(hits, key=rank) if hits else None


# ---------------------------------------------------------------- Qwen-Image 2.1 variants

QWEN_BASE_REPO = "unsloth/Qwen-Image-2.1"  # text encoder, VAE, processor, scheduler, transformer config

# Turbo's 8-step schedule from Qwen/Qwen-Image-2.1-Turbo model_index.json (sample_sigmas). The GGUF repo ships only
# the transformer, so the schedule is passed explicitly at call time.
TURBO_SIGMAS = [1.0, 0.978453, 0.95418, 0.926626, 0.89508, 0.845148, 0.704534, 0.414568]

IMAGE_MODELS: dict[str, dict] = {
    "base": {
        "repo": "unsloth/Qwen-Image-2.1-GGUF", "pattern": "qwen-image-2.1-*.gguf",
        "steps": 40, "cfg": 1.0, "sigmas": None,
        "label": "base · 40 steps · ~3-4 min",
        "about": "Qwen-Image-2.1 (40 steps). Best quality, ~3-4 min per 1 MP image.",
    },
    "turbo": {
        "repo": "unsloth/Qwen-Image-2.1-Turbo-GGUF", "pattern": "qwen-image-2.1-turbo-*.gguf",
        "steps": 8, "cfg": 1.0, "sigmas": TURBO_SIGMAS,
        # Turbo's own scheduler config: no resolution-dependent shift, so the distilled sigmas are used as-is.
        "scheduler_overrides": {"use_dynamic_shifting": False, "shift_terminal": None},
        "about": "Qwen-Image-2.1-Turbo (8-step distilled). ~45 s per image at 768px; good for drafts and iteration.",
        "label": "turbo · 8 steps · ~45 s",
    },
}


def _extra_image_models() -> dict[str, dict]:
    raw = get("extra_image_models")
    if isinstance(raw, str):
        raw = json.loads(raw) if raw.strip() else {}
    out = {}
    for name, m in (raw or {}).items():
        if name in IMAGE_MODELS or not m.get("repo") or not m.get("pattern"):
            raise ValueError(f"extra_image_models: {name!r} clashes with a built-in model or lacks repo/pattern")
        steps = int(m.get("steps", 40))
        out[name] = {"repo": m["repo"], "pattern": m["pattern"], "steps": steps, "cfg": float(m.get("cfg", 1.0)),
                     "sigmas": None, "label": m.get("label") or f"{name} · {steps} steps",
                     "about": m.get("about") or f"{m['repo']} ({steps} steps)."}
    return out


IMAGE_MODELS.update(_extra_image_models())


def image_model_file(name: str) -> str | None:
    m = IMAGE_MODELS[name]
    quant = get("image_quant")
    if quant and "*" in m["pattern"]:
        return hub_file(m["repo"], m["pattern"].replace("*", quant))
    return best_quant_file(m["repo"], m["pattern"])


def image_model_missing(name: str) -> str:
    """Why image_model_file(name) found nothing, with the download command."""
    m = IMAGE_MODELS[name]
    quant = get("image_quant")
    pattern = m["pattern"].replace("*", quant) if quant and "*" in m["pattern"] else m["pattern"]
    return f"model {name} is not downloaded: hf download {m['repo']} --include '{pattern}'"


def resolve_image_model(name: str) -> tuple[str, str | None]:
    """The model to actually render with, and a note when it differs from the one asked for."""
    if name == "base" and get("image_force_turbo"):
        return "turbo", f"base was rendered with turbo (memory tier {tier()}: image_force_turbo)"
    return name, None


def resolve_megapixels(requested) -> tuple[float, str | None]:
    """Render size cap: the request (or the tier default), clamped to image_megapixels_cap."""
    want = float(requested) if requested else float(get("image_max_megapixels"))
    cap = float(get("image_megapixels_cap"))
    if want > cap:
        return cap, f"max_megapixels {want:g} capped at {cap:g} (memory tier {tier()})"
    return want, None


# ---------------------------------------------------------------- sound-effect models (ui / sfx / ambience)

SA3_REPO = "stabilityai/stable-audio-3-optimized"  # MLX/*.npz (not gated)
SA3_LICENSE = ("Stability AI Community License; outputs owned by user; commercial use needs free registration, "
               "Enterprise licence over $1M revenue")
MOSS_SFX_REPO = "OpenMOSS-Team/MOSS-SoundEffect-v2.0"
MOSS_SFX_LICENSE = "Apache-2.0"

# model name (generate_sounds `model`) -> engine + defaults. SA3 is the default for ui/sfx/ambience (blind test for
# Tread Lightly, 2026-11-29: SA3 ~4/5 vs MOSS ~1.2/5); MOSS-SoundEffect-v2 is the legacy opt-in ("moss").
SFX_MODELS: dict[str, dict] = {
    "sa3-small": {
        "engine": "sa3", "variant": "sm-sfx", "decoder": "same-s", "steps": 8, "cfg": 1.0,
        "files": ["MLX/dit_sm-sfx_f16.npz", "MLX/same_s_decoder_f32.npz", "MLX/same_s_encoder_f32.npz",
                  "MLX/t5gemma_f16.npz"],
        "repo": SA3_REPO, "license": SA3_LICENSE,
        "about": "Stable Audio 3 Small SFX (MLX, 8 steps, CFG 1, SAME-S codec). Default for ui / sfx; ~1 s per take.",
    },
    "sa3-medium": {
        "engine": "sa3", "variant": "medium", "decoder": "same-l", "steps": 8, "cfg": 1.0,
        "files": ["MLX/dit_medium_f16.npz", "MLX/same_l_decoder_f32.npz", "MLX/same_l_encoder_f32.npz",
                  "MLX/t5gemma_f16.npz"],
        "repo": SA3_REPO, "license": SA3_LICENSE,
        "about": "Stable Audio 3 Medium (MLX, 8 steps, CFG 1, SAME-L codec). Default for ambience and for "
                 "audio-to-audio variations (init_ref); ~1-2 s per take.",
    },
    "moss": {
        "engine": "moss-sfx", "steps": 50, "cfg": 4.0, "repo": MOSS_SFX_REPO, "license": MOSS_SFX_LICENSE,
        "about": "MOSS-SoundEffect-v2 (legacy; 50 steps, CFG 4 + negative prompt). Opt-in with model=\"moss\".",
    },
}
DEFAULT_SFX_MODEL = {"ui": "sa3-small", "sfx": "sa3-small", "ambience": "sa3-medium"}
VARIATION_SFX_MODEL = "sa3-medium"  # init_ref variations: SA3 Medium a2a at 0.4-0.6 rated 3-5/5


def sa3_weights_dir() -> Path | None:
    snap = snapshot(SA3_REPO)
    return snap / "MLX" if snap and (snap / "MLX").is_dir() else None


# ---------------------------------------------------------------- director

def director_files() -> dict:
    repo = get("director_repo")
    quant = get("director_quant")
    return {
        "model": (hub_file(repo, f"{quant}/*-00001-of-*.gguf") or hub_file(repo, f"{quant}/*.gguf")
                  or hub_file(repo, f"*-{quant}-00001-of-*.gguf") or hub_file(repo, f"*-{quant}.gguf")),
        "mmproj": hub_file(repo, get("director_mmproj")) if get("director_mmproj") else None,
        "draft": hub_file(repo, get("director_draft")) if get("director_draft") else None,
    }


# ---------------------------------------------------------------- resident-memory estimates (GB) for eviction

ENGINE_GB = {
    "director": float(get("director_gb")),  # set with director_gb (it depends on the model and quant)
    # Large tier: text encoder bf16 (17.5) + bf16 transformer (~14) + VAE + activations. Measured phys_footprint at
    # 832x1216: 42 GB with a plain prompt, 65 GB with one reference image; MPS keeps most of it cached.
    "qwen-image": float(get("qwen_image_gb")),
    "moss-sfx": 12.0,      # MOSS-SoundEffect-v2 fp32
    "moss-voice": 22.0,    # MOSS-TTS-v1.5 8B bf16 (or VoiceGenerator 1.7B fp32) + faster-whisper
    # Stable Audio 3 MLX, both variants resident (T5Gemma 0.6 + DiTs 0.9/2.9 + SAME-S/L codecs 0.4/3.4 GB):
    # measured max RSS 9.0 GB after sm-sfx + medium t2a, a2a, inpaint and a 10 s ambience render.
    "sa3": 11.0,
}
