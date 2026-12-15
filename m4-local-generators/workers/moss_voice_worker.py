"""MOSS voice worker: MOSS-VoiceGenerator (voice design from a text brief), MOSS-TTS-v1.5 (cloning a reference take)
and faster-whisper (transcripts / WER checks). Runs in ~/.venvs/moss-voice (torch 2.9.1, transformers 5.0, moss-tts,
faster-whisper). Engine logic follows hero-battles scripts/gensfx/moss_voice.py; only one MOSS checkpoint is resident
at a time.

ops:
  generate    {engine: "tts"|"voicegen", text, instruction?, reference_b64?: wav, tokens?: int, kind, seconds, seed,
               batch, max_new_tokens, sampling?: {...}, whisper: bool, wer_threshold, count}
              -> {takes: [{wav_b64, raw_b64, seconds, lufs, true_peak_db, transcript?, wer?, reject}]}
  transcribe  {audios_b64: [...]} -> {transcripts: [...]}
"""

from __future__ import annotations

import io
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from protocol import Channel, b64, serve, unb64  # noqa: E402

os.environ.setdefault("TORCHDYNAMO_DISABLE", "1")
os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")

import numpy as np  # noqa: E402
import soundfile as sf  # noqa: E402

import audio_post  # noqa: E402
import audio_qc  # noqa: E402

VOICEGEN = "OpenMOSS-Team/MOSS-VoiceGenerator"
TTS = "OpenMOSS-Team/MOSS-TTS-v1.5"
REPOS = {"tts": TTS, "voicegen": VOICEGEN}
TOKENS_PER_SECOND = 12.5
SAMPLING = {  # model-card defaults (the models are sensitive to these)
    VOICEGEN: dict(audio_temperature=1.5, audio_top_p=0.6, audio_top_k=50, audio_repetition_penalty=1.1),
    TTS: dict(audio_temperature=1.7, audio_top_p=0.8, audio_top_k=25, audio_repetition_penalty=1.0),
}

MEM: dict[str, bytes] = {}  # in-memory audio handed to the MOSS processor under a fake path (never written to disk)

state: dict = {"repo": None, "model": None, "processor": None, "dtype": None, "whisper": None, "patched": False}


def _soundfile_torchaudio_load() -> None:
    """torchaudio 2.9 loads through torchcodec, which can't load Homebrew's FFmpeg 8; the MOSS processor only calls
    torchaudio.load(path) for reference wavs, so read those with soundfile
    (from MEM when the "path" is an in-memory key)."""
    import torch
    import torchaudio

    def load(path, *_, **__):
        src = io.BytesIO(MEM[str(path)]) if str(path) in MEM else str(path)
        data, sr = sf.read(src, dtype="float32", always_2d=True)
        return torch.from_numpy(data.T.copy()), sr

    torchaudio.load = load


def ensure(repo: str, ch: Channel):
    import torch

    if state["repo"] == repo and state["model"] is not None:
        return state["model"], state["processor"]
    if not state["patched"]:
        import patch_moss_remote  # idempotent MPS fixes to the trust_remote_code files

        patch_moss_remote.main()
        _soundfile_torchaudio_load()
        state["patched"] = True
    if state["model"] is not None:
        state.update(model=None, processor=None, repo=None)
        torch.mps.empty_cache() if torch.backends.mps.is_available() else None
    from transformers import AutoModel, AutoProcessor

    dev = "mps" if torch.backends.mps.is_available() else "cpu"
    dtype_name = "bf16" if (repo == TTS and dev != "cpu") else "fp32"
    dtype = {"bf16": torch.bfloat16, "fp32": torch.float32}[dtype_name]
    ch.progress(stage="loading", detail=f"{repo} ({dtype_name})")
    t0 = time.time()
    pkw = {"normalize_inputs": True} if repo == VOICEGEN else {}
    processor = AutoProcessor.from_pretrained(repo, trust_remote_code=True, **pkw)
    processor.audio_tokenizer = processor.audio_tokenizer.to(dev)
    try:
        model = AutoModel.from_pretrained(repo, trust_remote_code=True, attn_implementation="sdpa", torch_dtype=dtype)
    except Exception as e:
        print(f"warn: sdpa failed ({e}); retrying eager", flush=True)
        model = AutoModel.from_pretrained(repo, trust_remote_code=True, attn_implementation="eager", torch_dtype=dtype)
    model = model.to(dev).eval()
    print(f"loaded {repo} on {dev} ({dtype_name}) in {time.time() - t0:.1f}s", flush=True)
    state.update(repo=repo, model=model, processor=processor, dtype=dtype_name, device=dev)
    ch.loaded({"model": repo, "dtype": dtype_name, **({"whisper": True} if state["whisper"] else {})})
    return model, processor


def whisper():
    if state["whisper"] is None:
        import warnings

        warnings.filterwarnings("ignore", category=RuntimeWarning, module="faster_whisper")
        from faster_whisper import WhisperModel

        state["whisper"] = WhisperModel("small", device="cpu", compute_type="int8")
    return state["whisper"]


def transcribe(audio: bytes) -> str:
    segs, _ = whisper().transcribe(io.BytesIO(audio), language="en", beam_size=5, vad_filter=False)
    return " ".join(s.text.strip() for s in segs).strip()


def wav_bytes(x: np.ndarray, sr: int) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, np.asarray(x, dtype=np.float32), sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def op_generate(msg: dict, ch: Channel) -> dict:
    import torch

    repo = REPOS[msg["engine"]]
    model, processor = ensure(repo, ch)
    dev = state["device"]
    sr = int(processor.model_config.sampling_rate)
    kw = {}
    if msg.get("instruction"):
        kw["instruction"] = msg["instruction"]
    MEM.clear()
    if msg.get("reference_b64"):
        MEM["mem://reference.wav"] = unb64(msg["reference_b64"])
        kw["reference"] = ["mem://reference.wav"]
    if msg.get("tokens"):
        kw["tokens"] = int(msg["tokens"])
    message = processor.build_user_message(text=msg["text"], **kw)
    sampling = {**SAMPLING[repo], **(msg.get("sampling") or {})}
    count = int(msg["count"])
    batch = max(1, int(msg.get("batch", 2)))
    kind, seconds = msg["kind"], float(msg.get("seconds") or 3.0)
    takes = []
    t0 = time.time()
    for c, start in enumerate(range(0, count, batch)):
        ch.check_cancel()
        size = min(batch, count - start)
        ch.progress(stage="generating", step=start, total=count)
        torch.manual_seed(int(msg["seed"]) + c)
        enc = processor([[message]] * size, mode="generation")
        with torch.no_grad():
            outputs = model.generate(input_ids=enc["input_ids"].to(dev), attention_mask=enc["attention_mask"].to(dev),
                                     max_new_tokens=int(msg["max_new_tokens"]), **sampling)
        decoded = processor.decode(outputs)
        for m in decoded:
            entry = {"seed": int(msg["seed"]) + c}
            if m is None or not m.audio_codes_list:
                takes.append({**entry, "seconds": 0.0, "reject": ["no audio decoded"]})
                continue
            segs = []
            for wav in m.audio_codes_list:
                wav = wav.detach().float().cpu().numpy() if hasattr(wav, "detach") else wav
                segs.append(wav.reshape(-1) if wav.ndim > 1 and min(wav.shape) == 1 else wav)
            x = segs[0] if len(segs) == 1 else np.concatenate(segs, axis=-1)
            y, info = audio_post.process(x, sr, kind if kind in audio_post.LUFS_TARGET else "line")
            final = wav_bytes(y, sr)
            entry.update(wav_b64=b64(final), raw_b64=b64(wav_bytes(x, sr)))
            rej = audio_qc.qc(y, sr, kind, seconds, raw=x)
            entry.update({"seconds": info.get("seconds", 0.0), "lufs": info.get("lufs"),
                          "true_peak_db": info.get("true_peak_db")})
            if msg.get("whisper") and not any(r.startswith(("silent", "empty")) for r in rej):
                text = transcribe(final)
                w = audio_qc.wer(msg["text"], text)
                entry.update({"transcript": text, "wer": round(w, 3)})
                if w > float(msg.get("wer_threshold", 0.25)):
                    rej.append(f"WER {w:.2f}")
            entry["reject"] = rej
            takes.append(entry)
        if dev == "mps":
            torch.mps.empty_cache()
    return {"takes": takes, "sample_rate": sr, "model": repo, "dtype": state["dtype"], "sampling": sampling,
            "elapsed": round(time.time() - t0, 1)}


def op_transcribe(msg: dict, ch: Channel) -> dict:
    out = []
    audios = msg["audios_b64"]
    for i, a in enumerate(audios):
        ch.check_cancel()
        ch.progress(stage="transcribing", step=i, total=len(audios))
        out.append(transcribe(unb64(a)))
    return {"transcripts": out}


if __name__ == "__main__":
    serve({"generate": op_generate, "transcribe": op_transcribe,
           "status": lambda m, ch: {"model": state["repo"], "whisper": state["whisper"] is not None}})
