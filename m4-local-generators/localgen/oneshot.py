"""Stateless one-shot generation on the remote API (/v1/oneshot/*): image, Stable Audio 3 sound, MOSS voice.

Made for rooster-router (a client on this Mac relays generation requests from the Domain), but usable by any caller
of the remote API; it inherits that API's network gate and bearer-key auth (localgen/remote_api.py).

What "stateless" means here:
  * Nothing touches the libraries: no asset, version, prompt history, style guide or library reference is read or
    written. Jobs are submitted ephemeral (localgen/jobs.py), so they leave the daemon's job list when they finish.
  * No content in logs: request bodies (prompt, caption, brief, text, reference audio/images) and results are never
    logged. Failures log the job id and the exception type only (jobs.py's ephemeral branch; remote_api.handle()).
    Submits log job id, kind and model.
  * Results live in memory only, in this registry, until fetched (each result index can be fetched once), cancelled /
    deleted, or oneshot_result_ttl_seconds after the job finished, whichever comes first. A daemon restart loses them.

Endpoints (all under /v1/oneshot, JSON unless noted; the contract is ONESHOT-API.md at the repo root):
  POST   /v1/oneshot/image                 Qwen-Image (prompt or brief)           -> 202 {job_id, ...}
  POST   /v1/oneshot/sound                 SA3 ui / sfx / ambience (caption)      -> 202
  POST   /v1/oneshot/voice                 moss-voicegen (voice_brief) | moss-tts (reference_audio) -> 202
  GET    /v1/oneshot/jobs                  one-shot jobs still held
  GET    /v1/oneshot/jobs/<id>[?wait=s]    status + progress (long-poll up to 60 s)
  GET    /v1/oneshot/jobs/<id>/result[?index=i&format=...]   the bytes of result i (then dropped)
  POST   /v1/oneshot/jobs/<id>/cancel      cancel (the status stays readable until the TTL)
  DELETE /v1/oneshot/jobs/<id>             cancel if running and drop everything held for the job now
"""

from __future__ import annotations

import base64
import binascii
import io
import logging
import random
import subprocess
import threading
import time

from . import config
from .jobs import Job

log = logging.getLogger("localgen.oneshot")

VIA = "oneshot"
MAX_TEXT = 4000
MAX_WAIT = 60.0
SWEEP_SECONDS = 5.0
DEFAULT_TIMEOUT = 1800.0
TIMEOUT_RANGE = (10.0, 3600.0)

IMAGE_TYPES = {"png": "image/png", "webp": "image/webp", "jpg": "image/jpeg", "jpeg": "image/jpeg"}
SOUND_TYPES = {"wav": "audio/wav", "mp3": "audio/mpeg", "m4a": "audio/mp4"}

# Image body keys passed through to ImageService.oneshot. project / references (library reads) are refused.
IMAGE_KEYS = ("prompt", "brief", "model", "width", "height", "alpha", "tileable", "seed", "steps", "max_megapixels",
              "instructions", "images", "format", "quality", "raw", "vary", "trim")

SA3_MODELS = ("sa3-small", "sa3-medium")
# SA3 renders up to 120 s (ambience adds a 2 s loop overlap); these keep a single request reasonable.
SA3_SECONDS = {"ui": (0.1, 10.0), "sfx": (0.2, 30.0), "ambience": (4.0, 60.0)}

VOICE_MODELS = {"moss-voicegen": "voicegen", "moss-tts": "tts"}
VOICE_AVAILABILITY = {"moss-voicegen": "moss-voicegenerator", "moss-tts": "moss-tts-v1.5"}
VOICE_KINDS = {"voicegen": ("voice", "line", "effort"), "tts": ("line", "effort")}
VOICE_SECONDS = {"voice": (2.0, 30.0), "line": (0.3, 30.0), "effort": (0.2, 5.0)}
REF_MAX_BYTES = 32 * 1024 * 1024
REF_MIN_SECONDS, REF_MAX_SECONDS = 0.5, 30.0
REF_SAMPLE_RATE = 24000  # only used when ffmpeg has to decode the clip; soundfile-readable clips keep their rate


class OneShotError(Exception):
    def __init__(self, code: int, msg: str, extra: dict | None = None, headers: dict | None = None):
        super().__init__(msg)
        self.code, self.msg, self.extra, self.headers = code, msg, extra or {}, headers or {}


# ---------------------------------------------------------------- validation helpers (messages never echo values)


def _text(body: dict, key: str) -> str:
    v = body.get(key)
    if v is None:
        return ""
    if not isinstance(v, str):
        raise OneShotError(400, f"{key} must be a string")
    v = v.strip()
    if len(v) > MAX_TEXT:
        raise OneShotError(400, f"{key} is longer than {MAX_TEXT} characters")
    return v


def _flag(body: dict, key: str, default: bool = False) -> bool:
    v = body.get(key, default)
    if not isinstance(v, bool):
        raise OneShotError(400, f"{key} must be true or false")
    return v


def _num(body: dict, key: str, lo: float, hi: float, default=None, integer: bool = False):
    v = body.get(key)
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise OneShotError(400, f"{key} must be a number")
    if integer and float(v) != int(v):
        raise OneShotError(400, f"{key} must be an integer")
    if not lo <= v <= hi:
        raise OneShotError(400, f"{key} must be between {lo:g} and {hi:g}")
    return int(v) if integer else float(v)


def _choice(body: dict, key: str, allowed, default):
    v = body.get(key)
    if v is None or v == "":
        return default
    if v not in allowed:
        raise OneShotError(400, f"{key} must be one of {', '.join(allowed)}")
    return v


def _seed(body: dict) -> int:
    s = _num(body, "seed", 0, 2**31 - 1, integer=True)
    return s if s is not None else random.randrange(1, 2**31)


def _progress(job: Job):
    return lambda ev: job.update(**{k: ev[k] for k in ("stage", "step", "total", "detail") if k in ev})


def prepare_reference(data: bytes) -> tuple[bytes, float]:
    """Uploaded voice clip (wav / flac / ogg / mp3 / anything ffmpeg reads from a pipe) -> mono 16-bit WAV bytes,
    trimmed to REF_MAX_SECONDS, all in memory. Errors never include the decoder's output."""
    import numpy as np
    import soundfile as sf

    try:
        x, sr = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
        x = x.mean(axis=1)
    except Exception:
        from .sound.service import FFMPEG

        try:
            r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "quiet", "-i", "pipe:0", "-vn", "-ac", "1",
                                "-ar", str(REF_SAMPLE_RATE), "-f", "f32le", "pipe:1"],
                               input=data, capture_output=True, timeout=60)
        except Exception:
            raise OneShotError(400, "reference_audio could not be decoded as audio") from None
        if r.returncode != 0 or len(r.stdout) < 4:
            raise OneShotError(400, "reference_audio could not be decoded as audio")
        x, sr = np.frombuffer(r.stdout[: len(r.stdout) // 4 * 4], dtype="<f4").astype("float32"), REF_SAMPLE_RATE
    x = np.nan_to_num(x[: int(REF_MAX_SECONDS * sr)])
    secs = len(x) / sr if sr else 0.0
    if secs < REF_MIN_SECONDS:
        raise OneShotError(400, f"reference_audio must be at least {REF_MIN_SECONDS:g} s of audio")
    if not x.size or float(np.abs(x).max()) < 0.01:
        raise OneShotError(400, "reference_audio is silent")
    buf = io.BytesIO()
    sf.write(buf, np.clip(x, -1.0, 1.0), sr, format="WAV", subtype="PCM_16")
    return buf.getvalue(), round(secs, 3)


# ---------------------------------------------------------------- registry


class Entry:
    def __init__(self, job: Job, domain: str, model: str, timeout: float):
        self.job = job  # held here: ephemeral jobs leave the daemon's job list when they finish
        self.domain = domain
        self.model = model
        self.created = time.time()
        self.deadline = self.created + timeout
        self.timeout = timeout
        self.timed_out = False
        self.items: list[dict] | None = None  # set once the job finished: [{data, content_type, meta}]
        self.meta: dict = {}
        self.fetched: set[int] = set()
        self.expires: float | None = None

    def held_bytes(self) -> int:
        return sum(len(it["data"]) for it in self.items or [] if it.get("data") is not None)


def normalize(result: dict | None) -> tuple[list[dict], dict]:
    """A finished job's result -> (items, meta). Our own jobs return {"items", "meta"}; ImageService.oneshot returns
    {"data", "format", "seed", "model", "prompt"}."""
    if not result:
        return [], {}
    if "items" in result:
        return list(result["items"]), dict(result.get("meta") or {})
    fmt = result.get("format") or "png"
    item = {"data": result["data"], "content_type": IMAGE_TYPES.get(fmt, "application/octet-stream"),
            "meta": {"format": "jpg" if fmt == "jpeg" else fmt, "seed": result.get("seed")}}
    meta = {"model": result.get("model"), "seed": result.get("seed"), "revised_prompt": result.get("prompt")}
    return [item], meta


class OneShots:
    def __init__(self, daemon, ttl: float | None = None, max_active: int | None = None,
                 max_held_bytes: int | None = None, max_body: int | None = None):
        self.d = daemon
        self.ttl = float(ttl if ttl is not None else config.get("oneshot_result_ttl_seconds"))
        self.max_active = max(1, int(max_active if max_active is not None else config.get("oneshot_max_active")))
        self.max_held = int(max_held_bytes if max_held_bytes is not None
                            else float(config.get("oneshot_max_held_mb")) * 1024 * 1024)
        self.max_body = int(max_body if max_body is not None else float(config.get("oneshot_max_body_mb")) * 1024 * 1024)
        self.entries: dict[str, Entry] = {}
        self._lock = threading.Lock()

    def start(self) -> None:
        def loop():
            while True:
                time.sleep(SWEEP_SECONDS)
                try:
                    self.sweep()
                except Exception as e:  # noqa: BLE001
                    log.error("one-shot sweep failed: %s", type(e).__name__)

        threading.Thread(target=loop, name="oneshot-sweep", daemon=True).start()

    # ------------------------------------------------------------ bookkeeping

    def _settle(self, e: Entry) -> None:
        """Called with the lock held. Moves a finished job's result into the entry (and off the job)."""
        if e.items is not None or not e.job.done_event.is_set():
            return
        if e.job.status == "done":
            e.items, e.meta = normalize(e.job.result)
        else:
            e.items, e.meta = [], {}
        e.job.result = None
        e.expires = (e.job.finished or time.time()) + self.ttl

    def sweep(self, now: float | None = None) -> None:
        """Cancel jobs past their timeout, drop entries past their TTL or fully fetched."""
        now = now if now is not None else time.time()
        overdue = []
        with self._lock:
            for jid, e in list(self.entries.items()):
                self._settle(e)
                if e.items is None:
                    if now > e.deadline and not e.timed_out:
                        e.timed_out = True
                        overdue.append(e)
                elif e.expires is not None and now > e.expires:
                    self.entries.pop(jid, None)
        for e in overdue:
            log.info("one-shot job %s timed out after %.0fs; cancelling", e.job.id, e.timeout)
            e.job.cancel()

    def active(self) -> int:
        with self._lock:
            return sum(1 for e in self.entries.values() if not e.job.done_event.is_set())

    def held_bytes(self) -> int:
        with self._lock:
            for e in self.entries.values():
                self._settle(e)
            return sum(e.held_bytes() for e in self.entries.values())

    def stats(self) -> dict:
        held = self.held_bytes()
        active = self.active()
        with self._lock:
            n_held = sum(1 for e in self.entries.values() if e.items)
        return {"active": active, "max_active": self.max_active, "held_jobs": n_held, "held_bytes": held,
                "max_held_bytes": self.max_held, "result_ttl_s": self.ttl,
                "accepting": active < self.max_active and held < self.max_held}

    def capacity(self) -> None:
        active = self.active()
        if active >= self.max_active:
            raise OneShotError(429, f"{active} one-shot jobs already queued or running (limit {self.max_active})",
                               headers={"Retry-After": "30"})
        held = self.held_bytes()
        if held >= self.max_held:
            raise OneShotError(503, "too many unfetched one-shot results held in memory; fetch or delete some",
                               {"held_bytes": held, "max_held_bytes": self.max_held}, {"Retry-After": "30"})

    def track(self, job: Job, domain: str, model: str, timeout: float) -> dict:
        e = Entry(job, domain, model, timeout)
        with self._lock:
            self.entries[job.id] = e
        log.info("one-shot %s job %s queued (model %s)", domain, job.id, model)
        return {**self.view(e), "links": {"self": f"/v1/oneshot/jobs/{job.id}",
                                          "result": f"/v1/oneshot/jobs/{job.id}/result",
                                          "cancel": f"/v1/oneshot/jobs/{job.id}/cancel"}}

    def entry(self, job_id: str) -> Entry:
        with self._lock:
            e = self.entries.get(job_id)
            if e:
                self._settle(e)
        if not e:
            raise OneShotError(404, f"unknown one-shot job {job_id} (finished results are held for "
                                    f"{self.ttl:.0f} s and dropped once fetched; nothing survives a daemon restart)")
        return e

    def ahead(self, job: Job) -> int:
        jobs = list(self.d.jobs.jobs.values())
        return sum(1 for j in jobs if j.lane == job.lane and not j.done_event.is_set() and j.created < job.created)

    def view(self, e: Entry) -> dict:
        job = e.job
        status = job.status
        out = {"job_id": job.id, "domain": e.domain, "model": e.model, "status": status,
               "created": round(e.created, 3)}
        now = time.time()
        if job.started:
            out["elapsed_s"] = round((job.finished or now) - job.started, 1)
        if status == "queued":
            out["queued_s"] = round(now - job.created, 1)
            out["ahead"] = self.ahead(job)
        if job.cancel_event.is_set() and not job.done_event.is_set():
            out["cancel_requested"] = True
        if job.progress:
            out["progress"] = {k: v for k, v in job.progress.items() if k in ("stage", "step", "total", "detail")}
        if e.timed_out:
            out["error"], out["error_type"] = f"timed out after {e.timeout:.0f} s (cancelled)", "Timeout"
        elif job.error:
            out["error"], out["error_type"] = job.error, job.error.split(":", 1)[0]
        if e.items is not None:
            out["expires_in_s"] = round(max(0.0, (e.expires or now) - now), 1)
        if status == "done" and e.items is not None:
            items = []
            for i, it in enumerate(e.items):
                d = {"index": i, "content_type": it["content_type"], "fetched": it.get("data") is None}
                if it.get("data") is not None:
                    d["bytes"] = len(it["data"])
                d.update(it.get("meta") or {})
                items.append(d)
            formats = list(SOUND_TYPES) if e.domain in ("sound", "voice") else ["png", "webp", "jpg"]
            out["result"] = {"count": len(items), "remaining": sum(1 for x in items if not x["fetched"]),
                             "items": items, "formats": formats, "url": f"/v1/oneshot/jobs/{job.id}/result",
                             **e.meta}
        return out

    # ------------------------------------------------------------ routing

    def route(self, api, h, method: str, p: list[str], q: dict) -> None:
        if method == "POST" and p == ["image"]:
            return api.send_json(h, 202, self.submit_image(api.body(h, self.max_body)))
        if method == "POST" and p == ["sound"]:
            return api.send_json(h, 202, self.submit_sound(api.body(h, self.max_body)))
        if method == "POST" and p == ["voice"]:
            return api.send_json(h, 202, self.submit_voice(api.body(h, self.max_body)))
        if method == "GET" and p == ["jobs"]:
            with self._lock:
                es = sorted(self.entries.values(), key=lambda e: e.created, reverse=True)
                for e in es:
                    self._settle(e)
            return api.send_json(h, 200, {"jobs": [self.view(e) for e in es], **self.stats()})
        if len(p) >= 2 and p[0] == "jobs":
            e = self.entry(p[1])
            if method == "GET" and len(p) == 2:
                w = q.get("wait", "")
                wait = min(MAX_WAIT, float(w)) if w.replace(".", "", 1).isdigit() else 0
                if wait:
                    e.job.done_event.wait(wait)
                    with self._lock:
                        self._settle(e)
                return api.send_json(h, 200, self.view(e))
            if method == "POST" and p[2:] == ["cancel"]:
                if not e.job.done_event.is_set():
                    e.job.cancel()
                    log.info("one-shot job %s cancelled", e.job.id)
                return api.send_json(h, 200, self.view(e))
            if method == "DELETE" and len(p) == 2:
                if not e.job.done_event.is_set():
                    e.job.cancel()
                with self._lock:
                    self.entries.pop(e.job.id, None)
                    e.items, e.job.result = [], None
                log.info("one-shot job %s deleted", e.job.id)
                return api.send_json(h, 200, {"job_id": e.job.id, "deleted": True})
            if method == "GET" and p[2:] == ["result"]:
                return self.send_result(api, h, e, q)
        raise OneShotError(404, "not found")

    def send_result(self, api, h, e: Entry, q: dict) -> None:
        if e.job.status != "done" or e.items is None:
            raise OneShotError(409, f"job is {e.job.status}, not done", self.view(e))
        idx = q.get("index", "0")
        if not idx.isdigit() or int(idx) >= len(e.items):
            raise OneShotError(400, f"index must be 0..{len(e.items) - 1}")
        i = int(idx)
        it = e.items[i]
        data = it.get("data")
        if data is None:
            raise OneShotError(410, f"result {i} was already fetched (results are handed out once)")
        meta = it.get("meta") or {}
        fmt = (q.get("format") or "").lower()
        ctype = it["content_type"]
        if e.domain == "image":
            from .remote_api import convert_image

            max_side = q.get("max") or ""
            quality = q.get("quality") or ""
            if fmt or max_side:
                fmt = (fmt or meta.get("format") or "png").replace("jpeg", "jpg")
                if fmt not in ("png", "webp", "jpg"):
                    raise OneShotError(400, "format must be one of png, webp, jpg")
                if max_side and (not max_side.isdigit() or not 16 <= int(max_side) <= 8192):
                    raise OneShotError(400, "max must be an integer between 16 and 8192")
                if quality and (not quality.isdigit() or not 1 <= int(quality) <= 100):
                    raise OneShotError(400, "quality must be an integer between 1 and 100")
                data = convert_image(data, fmt, int(max_side) if max_side else None, int(quality or 85))
                ctype = IMAGE_TYPES[fmt]
            fmt = fmt or meta.get("format") or "png"
        else:
            from .remote_api import BITRATE_RE, convert_audio

            fmt = fmt or "wav"
            if fmt not in SOUND_TYPES:
                raise OneShotError(400, f"format must be one of {', '.join(SOUND_TYPES)} (wav is the sample-exact loop)")
            bitrate = q.get("bitrate")
            if bitrate and not BITRATE_RE.match(bitrate):
                raise OneShotError(400, "bitrate looks like 128k")
            if fmt != "wav":
                try:
                    data = convert_audio(data, fmt, bitrate)
                except Exception as ex:  # noqa: BLE001 - never echo encoder output
                    raise OneShotError(500, f"audio conversion to {fmt} failed ({type(ex).__name__})") from None
            ctype = SOUND_TYPES[fmt]
        remaining = sum(1 for j, x in enumerate(e.items) if x.get("data") is not None and j != i)
        extra = {"X-Job-Id": e.job.id, "X-Index": str(i), "X-Count": str(len(e.items)), "X-Remaining": str(remaining),
                 "X-Model": str(e.meta.get("model") or e.model),
                 "Content-Disposition": f"inline; filename=\"{e.job.id}_{i}.{fmt}\""}
        if meta.get("seed") is not None:
            extra["X-Seed"] = str(meta["seed"])
        if e.domain != "image":
            if meta.get("seconds") is not None:
                extra["X-Duration"] = str(meta["seconds"])
            extra["X-Loop"] = "true" if e.meta.get("loop") else "false"
            if e.meta.get("sample_rate"):
                extra["X-Sample-Rate"] = str(e.meta["sample_rate"])
        api.send(h, 200, data, ctype, extra)  # raises on a broken pipe: the result stays fetchable until the TTL
        with self._lock:
            it["data"] = None
            if all(x.get("data") is None for x in e.items):
                self.entries.pop(e.job.id, None)

    # ------------------------------------------------------------ submit: common

    def _timeout(self, body: dict) -> float:
        return _num(body, "timeout", *TIMEOUT_RANGE, DEFAULT_TIMEOUT)

    # ------------------------------------------------------------ image

    def submit_image(self, body: dict) -> dict:
        from .store import StoreError

        for k in ("project", "references"):
            if body.get(k):
                raise OneShotError(400, f"{k} is not supported on one-shot jobs (they never touch the libraries)")
        unknown = sorted(set(body) - set(IMAGE_KEYS) - {"timeout", "project", "references"})
        if unknown:
            raise OneShotError(400, f"unknown field(s): {', '.join(unknown)}")
        params = {k: body[k] for k in IMAGE_KEYS if k in body}
        for k in ("prompt", "brief", "instructions"):
            _text(params, k)
        model = _choice(params, "model", tuple(config.IMAGE_MODELS), "base")
        params["model"] = model
        w = _num(params, "width", 64, 4096, integer=True)
        hgt = _num(params, "height", 64, 4096, integer=True)
        if (w is None) != (hgt is None):
            raise OneShotError(400, "give both width and height, or neither")
        _num(params, "max_megapixels", 0.25, 1.5)
        _num(params, "steps", 1, 100, integer=True)
        _num(params, "quality", 1, 100, integer=True)
        if not isinstance(params.get("vary"), bool):
            _num(params, "vary", 0, 3, integer=True)
        params["seed"] = _seed(params)
        for k in ("alpha", "tileable", "raw"):
            _flag(params, k)
        _flag(params, "trim", True)
        _choice(params, "format", ("png", "webp", "jpg", "jpeg"), "png")
        images = params.get("images") or []
        if not isinstance(images, list) or len(images) > 10 or not all(isinstance(x, str) for x in images):
            raise OneShotError(400, "images must be a list of at most 10 base64 strings")
        resolved, _ = config.resolve_image_model(model)
        if not config.image_model_file(resolved) or not config.snapshot(config.QWEN_BASE_REPO):
            raise OneShotError(503, config.image_model_missing(resolved) if not config.image_model_file(resolved)
                               else "base pipeline not downloaded on this Mac")
        timeout = self._timeout(body)
        self.capacity()
        try:
            job = self.d.image.oneshot(params)
        except (StoreError, ValueError, TypeError, KeyError) as ex:
            raise OneShotError(400, str(ex) if isinstance(ex, StoreError) else f"bad request ({type(ex).__name__})") \
                from None
        return self.track(job, "image", model, timeout)

    # ------------------------------------------------------------ sound (Stable Audio 3)

    def submit_sound(self, body: dict) -> dict:
        from .sound import prompts as SP

        kind = _choice(body, "kind", tuple(SA3_SECONDS), "sfx")
        caption = _text(body, "caption") or _text(body, "prompt")
        if not caption:
            raise OneShotError(400, "give a caption (a short concrete sound-design phrase, sent to SA3 as-is)")
        model = _choice(body, "model", SA3_MODELS, config.DEFAULT_SFX_MODEL[kind])
        m = config.SFX_MODELS[model]
        lo, hi = SA3_SECONDS[kind]
        seconds = _num(body, "seconds", lo, hi, min(hi, max(lo, SP.DEFAULT_SECONDS[kind])))
        count = _num(body, "count", 1, 4, 1, integer=True)
        steps = _num(body, "steps", 1, 100, m["steps"], integer=True)
        cfg = _num(body, "cfg", 1.0, 15.0, float(m["cfg"]))
        negative = _text(body, "negative_prompt") or SP.default_negative(kind, model)
        seed = _seed(body)
        timeout = self._timeout(body)
        if not self.d.sound.models().get(model, {}).get("available"):
            raise OneShotError(503, f"{model} (Stable Audio 3) is not installed on this Mac")
        self.capacity()
        svc = self.d.sound
        req = {"variant": m["variant"], "prompt": caption, "negative_prompt": negative, "kind": kind,
               "seconds": seconds, "seed": seed, "steps": steps, "cfg": cfg, "count": count}

        def run(job: Job) -> dict:
            job.update(stage="waiting for sa3")
            with svc.residency.use("sa3") as eng:
                job.on_cancel.append(eng.cancel)
                job.check_cancel()
                res = eng.call("generate", req, on_event=_progress(job))
            items = []
            for t in res.get("takes") or []:
                if not t.get("wav_b64"):
                    continue
                meta = {k: t[k] for k in ("seed", "seconds", "lufs", "true_peak_db", "reject", "pre_peak") if k in t}
                items.append({"data": base64.b64decode(t["wav_b64"]), "content_type": "audio/wav", "meta": meta})
            if not items:
                reasons = "; ".join(", ".join(t.get("reject") or []) for t in res.get("takes") or [])
                raise RuntimeError(f"no usable take ({reasons or 'empty'})")
            job.update(stage="done")
            return {"items": items, "meta": {
                "model": model, "engine": "sa3", "kind": kind, "loop": kind == "ambience", "seconds": seconds,
                "sample_rate": res.get("sample_rate"), "steps": steps, "cfg": cfg,
                "negative_prompt_active": cfg != 1.0, "license": m["license"]}}

        job = self.d.jobs.submit("oneshot.sound", "gen", run, {"model": model, "via": VIA}, ephemeral=True)
        return self.track(job, "sound", model, timeout)

    # ------------------------------------------------------------ voice (MOSS-VoiceGenerator / MOSS-TTS)

    def submit_voice(self, body: dict) -> dict:
        from .sound import prompts as SP
        from .sound.service import TOKENS_PER_SECOND, max_tokens

        model = body.get("model")
        if model not in VOICE_MODELS:
            raise OneShotError(400, f"model must be one of {', '.join(VOICE_MODELS)}")
        engine = VOICE_MODELS[model]
        kinds = VOICE_KINDS[engine]
        kind = _choice(body, "kind", kinds, kinds[0])
        text = _text(body, "text")
        if not text:
            raise OneShotError(400, "give the text to speak (for an effort: a short vocalisation such as 'Hngh!')")
        lo, hi = VOICE_SECONDS[kind]
        seconds = _num(body, "seconds", lo, hi, SP.DEFAULT_SECONDS[kind])
        count = _num(body, "count", 1, 4, 1, integer=True)
        check = _flag(body, "check", kind in ("voice", "line"))
        wer = _num(body, "wer_threshold", 0.0, 1.0, 0.25)
        seed = _seed(body)
        timeout = self._timeout(body)
        req = {"engine": engine, "text": text, "kind": kind, "seconds": seconds, "whisper": check,
               "wer_threshold": wer}
        ref_secs = None
        if engine == "voicegen":
            brief = _text(body, "voice_brief")
            if not brief:
                raise OneShotError(400, "moss-voicegen needs a voice_brief (who is speaking and how they sound)")
            if body.get("reference_audio"):
                raise OneShotError(400, "reference_audio is for model moss-tts")
            instruction = _text(body, "instruction")
            req["instruction"] = " ".join(x.strip().rstrip(".") + "." for x in [brief, instruction] if x)
            req["max_new_tokens"] = max_tokens(max(seconds, 8.0) if kind == "voice" else seconds, 16)
        else:
            raw = body.get("reference_audio")
            if not raw or not isinstance(raw, str):
                raise OneShotError(400, "moss-tts needs reference_audio: a base64 clip of the voice to clone")
            if body.get("voice_brief") or body.get("instruction"):
                raise OneShotError(400, "voice_brief / instruction are for model moss-voicegen")
            if len(raw) > REF_MAX_BYTES * 4 // 3 + 4:
                raise OneShotError(413, f"reference_audio is larger than {REF_MAX_BYTES // (1024 * 1024)} MB")
            try:
                clip = base64.b64decode(raw, validate=True)
            except (binascii.Error, ValueError):
                raise OneShotError(400, "reference_audio is not valid base64") from None
            wav, ref_secs = prepare_reference(clip)
            req["reference_b64"] = base64.b64encode(wav).decode()
            req["max_new_tokens"] = max_tokens(seconds, 32)
        if kind == "effort":
            req["tokens"] = max(4, round(seconds * TOKENS_PER_SECOND))
        if not self.d.sound.models().get(VOICE_AVAILABILITY[model], {}).get("available"):
            raise OneShotError(503, f"{model} is not installed on this Mac")
        self.capacity()
        svc = self.d.sound

        def run(job: Job) -> dict:
            job.update(stage="waiting for moss-voice")
            with svc.residency.use("moss-voice") as eng:
                job.on_cancel.append(eng.cancel)
                job.check_cancel()
                res = eng.call("generate", {**req, "seed": seed, "count": count}, on_event=_progress(job))
            req.pop("reference_b64", None)  # free the clip as soon as the worker is done with it
            items = []
            for t in res.get("takes") or []:
                if not t.get("wav_b64"):
                    continue
                meta = {k: t[k] for k in ("seed", "seconds", "lufs", "true_peak_db", "reject", "transcript", "wer")
                        if k in t}
                items.append({"data": base64.b64decode(t["wav_b64"]), "content_type": "audio/wav", "meta": meta})
            if not items:
                reasons = "; ".join(", ".join(t.get("reject") or []) for t in res.get("takes") or [])
                raise RuntimeError(f"no usable take ({reasons or 'empty'})")
            job.update(stage="done")
            return {"items": items, "meta": {
                "model": model, "engine": engine, "kind": kind, "loop": False, "seconds": seconds,
                "sample_rate": res.get("sample_rate"), **({"reference_seconds": ref_secs} if ref_secs else {})}}

        job = self.d.jobs.submit("oneshot.voice", "gen", run, {"model": model, "via": VIA}, ephemeral=True)
        return self.track(job, "voice", model, timeout)
