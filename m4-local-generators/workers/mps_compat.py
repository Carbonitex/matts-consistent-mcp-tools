"""MPS shims for MOSS-SoundEffect-v2 (import before running the pipeline).

MPS supports neither float64 nor complex128. The DiT computes its timestep embedding in float64
(swapped for a float32 version; timesteps ≤ 1000, so precision is fine) and builds its RoPE tables
as complex128 (downcast to complex64).
"""
import torch


def _sinusoidal_embedding_1d(dim, position):
    pos = position.to(torch.float32)
    freqs = torch.pow(10000.0, -torch.arange(dim // 2, dtype=torch.float32, device=position.device).div(dim // 2))
    sinusoid = torch.outer(pos, freqs)
    x = torch.cat([torch.cos(sinusoid), torch.sin(sinusoid)], dim=1)
    return x.to(position.dtype)


def _wrap_freqs(orig):
    # RoPE tables are built in float64 → complex128, then registered as buffers and moved to the
    # device. MPS has no complex128, so build on CPU exactly as before and downcast to complex64.
    def precompute_freqs_cis(*args, **kwargs):
        return orig(*args, **kwargs).to(torch.complex64)
    precompute_freqs_cis._mps_wrapped = True
    return precompute_freqs_cis


def apply() -> None:
    from moss_soundeffect_v2.diffsynth.models import wan_audio_dit, wan_video_dit
    from moss_soundeffect_v2.diffsynth.pipelines import wan_audio
    for mod in (wan_video_dit, wan_audio_dit, wan_audio):
        if hasattr(mod, "sinusoidal_embedding_1d"):
            mod.sinusoidal_embedding_1d = _sinusoidal_embedding_1d
        pf = getattr(mod, "precompute_freqs_cis", None)
        if pf is not None and not getattr(pf, "_mps_wrapped", False):
            mod.precompute_freqs_cis = _wrap_freqs(pf)
