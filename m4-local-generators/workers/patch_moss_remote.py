"""Patch MOSS remote code (trust_remote_code) for Apple MPS. Idempotent; re-run after a model re-download.

MossTTSDelay.generate() indexes logits with boolean masks that are often empty (e.g. `~is_audio` once
every row is in audio mode). On MPS, `index_fill`/`masked_fill` on an empty selection hits an internal
assert ("Placeholder tensor is empty!"). We guard those three statements with `if mask.any():`.
inference_utils.sample_token is also called with zero rows (only some VQ heads are sampling), and
torch.topk/multinomial on an empty tensor fails on MPS, so we return an empty long tensor early.
apply_top_k also gets contiguous input and a device-local arange.
processing_moss_tts._parse_audio_codes passes break *positions* to torch.split, which wants section
*sizes*, so any take with a pad gap between audio segments crashes decode (an upstream bug on every
device). We convert the positions to sizes. The codec's streaming decode then only accepts one
segment per call, so each segment is decoded on its own. The result is identical on CUDA/CPU.

Run: ~/.venvs/moss-voice/bin/python workers/patch_moss_remote.py (moss_voice_worker.py runs it on start)
"""
import shutil
from pathlib import Path

HUB = Path.home() / ".cache/huggingface/hub"
MODULES = Path.home() / ".cache/huggingface/modules/transformers_modules/OpenMOSS_hyphen_Team"
REPOS = ["MOSS-VoiceGenerator", "MOSS-TTS-v1.5"]
MARK = "# [hero-battles mps patch]"
GUARDS = [  # (statement prefix, mask expression)
    ("next_token_logits[0][~is_audio] = ", "(~is_audio).any()"),
    ("next_token_logits[0][is_audio] = ", "is_audio.any()"),
    ("next_text_token[sampling_text_mask] = sample_token(", "sampling_text_mask.any()"),
]


def patch_source(src: str) -> str:
    lines = src.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.lstrip()
        guard = next((m for p, m in GUARDS if stripped.startswith(p)), None)
        if guard is None:
            out.append(line)
            i += 1
            continue
        indent = line[: len(line) - len(stripped)]
        # Collect the whole statement (balanced parentheses).
        stmt = [line]
        depth = line.count("(") - line.count(")")
        while depth > 0:
            i += 1
            stmt.append(lines[i])
            depth += lines[i].count("(") - lines[i].count(")")
        out.append(f"{indent}if {guard}:  {MARK}")
        out.extend("    " + s for s in stmt)
        i += 1
    return "\n".join(out)


TOPK_OLD = """    batch_size, vocab_size = logits.shape
    top_k = min(top_k, vocab_size)"""
TOPK_NEW = f"""    logits = logits.contiguous()  {MARK}
    batch_size, vocab_size = logits.shape
    top_k = min(top_k, vocab_size)"""
ARANGE_OLD = "batch_indices = torch.arange(batch_size).unsqueeze(-1)"
ARANGE_NEW = "batch_indices = torch.arange(batch_size, device=logits.device).unsqueeze(-1)"


SAMPLE_OLD = """    vocab_size = logits.size(-1)

    # ===== Repetition Penalty"""
SAMPLE_NEW = f"""    vocab_size = logits.size(-1)
    if logits.numel() == 0:  {MARK}
        return torch.empty(logits.shape[:-1], dtype=torch.long, device=logits.device)

    # ===== Repetition Penalty"""


SPLIT_OLD = "segments_idx = torch.split(idx, breaks.tolist())"
SPLIT_NEW = (f"segments_idx = torch.split(idx, torch.diff(torch.cat([breaks.new_zeros(1), breaks, "
             f"breaks.new_tensor([idx.numel()])])).tolist())  {MARK}")


DECODE_OLD = "decoded_audio_list = self.decode_audio_codes(audio_codes_list)"
DECODE_NEW = (f"decoded_audio_list = [a for c in audio_codes_list for a in self.decode_audio_codes([c])]  {MARK}")
# (old, new) pairs applied independently, so an already-partly-patched file picks up new fixes.
PROCESSOR_FIXES = [(SPLIT_OLD, SPLIT_NEW), (DECODE_OLD, DECODE_NEW)]


def patch_processor(f: Path) -> None:
    src = f.read_text()
    new = src
    for old, fix in PROCESSOR_FIXES:
        if fix in new:
            continue
        if old not in new:
            raise SystemExit(f"{f}: _parse_audio_codes changed upstream; review by hand")
        new = new.replace(old, fix)
    if new == src:
        print(f"already patched: {f}")
        return
    replace_file(f, new)
    print(f"patched _parse_audio_codes: {f}")


def replace_file(f: Path, new: str) -> None:
    f.unlink()  # snapshot files are symlinks into blobs/, so replace with a real file, keep the blob intact
    f.write_text(new)


def patch_utils(f: Path) -> None:
    src = f.read_text()
    if MARK in src:
        print(f"already patched: {f}")
        return
    if TOPK_OLD not in src or ARANGE_OLD not in src or SAMPLE_OLD not in src:
        raise SystemExit(f"{f}: sampling utils changed upstream; review by hand")
    replace_file(f, src.replace(TOPK_OLD, TOPK_NEW).replace(ARANGE_OLD, ARANGE_NEW).replace(SAMPLE_OLD, SAMPLE_NEW))
    print(f"patched apply_top_k: {f}")


def main() -> None:
    for repo in REPOS:
        for f in (HUB / f"models--OpenMOSS-Team--{repo}").glob("snapshots/*/inference_utils.py"):
            patch_utils(f)
        for f in (HUB / f"models--OpenMOSS-Team--{repo}").glob("snapshots/*/processing_moss_tts.py"):
            patch_processor(f)
        for f in (HUB / f"models--OpenMOSS-Team--{repo}").glob("snapshots/*/modeling_moss_tts.py"):
            src = f.read_text()
            if MARK in src:
                print(f"already patched: {f}")
                continue
            new = patch_source(src)
            n = new.count(MARK)
            if n != len(GUARDS):
                raise SystemExit(f"{f}: expected {len(GUARDS)} guards, applied {n}. Upstream changed; review by hand")
            replace_file(f, new)
            print(f"patched {n} statements: {f}")
        # transformers escapes the repo name for its module cache: "-" -> "_hyphen_", "." -> "_dot_"
        # (MOSS-TTS-v1.5 -> MOSS_hyphen_TTS_hyphen_v1_dot_5). The "." case was missing, so the
        # stale unpatched copy of a re-downloaded TTS-v1.5 revision was never cleared (2026-12-04).
        cached = MODULES / repo.replace("-", "_hyphen_").replace(".", "_dot_")
        if cached.exists():
            shutil.rmtree(cached)  # force transformers to re-copy the patched file
            print(f"cleared module cache {cached}")


if __name__ == "__main__":
    main()
