"""Authenticated JSON API for remote callers (e.g. another machine over a VPN tunnel).

Listens on remote_api_host:remote_api_port (default 0.0.0.0:8742, IPv4). Binding broadly means the tunnel interface may
come and go; access is decided per connection instead:

  1. network: the peer must be loopback or inside remote_api_allow (CIDRs, default none), and must
     have connected to a loopback or tunnel address of this Mac. Anything else (the LAN, the internet) is closed before
     a byte of HTTP is read.
  2. key: every request that does not come from loopback needs the bearer key (Authorization: Bearer <key>, or
     X-API-Key). The key is generated once into remote_api_key_file (default .secrets/remote-api.key, mode 0600, dir
     0700) and re-read when the file changes, so it can be rotated without a restart. It is never logged.
     Key-less loopback requests must also look like a local tool, not a browser page: a loopback Host header, no
     Origin, no cross-site Sec-Fetch-Site, and JSON bodies (forces a CORS preflight that is never approved).

Endpoints (all JSON unless noted):
  GET  /v1/health                      daemon up, engines loaded, queue, busy
  POST /v1/image                       submit an image job        -> 202 {job_id, ...}
  POST /v1/sound                       submit an sfx/ui/ambience job -> 202 {job_id, ...}
  GET  /v1/jobs                        jobs submitted through this API (still in memory)
  GET  /v1/jobs/<id>[?wait=s]          job status (long-poll up to 60 s)
  POST /v1/jobs/<id>/cancel            cancel (also DELETE /v1/jobs/<id>)
  GET  /v1/jobs/<id>/result            the bytes: image ?format=png|webp|jpg&max=<px>&quality=
                                       sound ?format=wav|mp3|m4a
  GET  /v1/assets/<image|sound>/<project>/<id>[?version=N&format=...]   same, by library id (survives daemon restarts)
  POST /v1/unload                      stop idle engines now ({"engines": [...]} or all idle ones)
  /v1/oneshot/...                      stateless image / SA3 sound / voice jobs: nothing stored, results held in
                                       memory until fetched (localgen/oneshot.py, ONESHOT-API.md)

Results are stored in the normal encrypted libraries under the caller's project, tagged "remote-api" (plus the
caller's tags), so they show in the gallery and the MCP tools, and can be listed or pruned by tag. The API only reads
assets it created (tagged "remote-api"), and only sees or cancels its own jobs. Jobs run on the shared "gen" lane, so
they queue behind whatever is already rendering.
"""

from __future__ import annotations

import base64
import hmac
import io
import ipaddress
import json
import logging
import os
import random
import re
import secrets
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import config
from .jobs import Job
from .oneshot import OneShotError, OneShots
from .store import Ref, StoreError

log = logging.getLogger("localgen.remote")

API_TAG = "remote-api"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,39}$")
BITRATE_RE = re.compile(r"^\d{2,3}k$")
MAX_BODY = 64 * 1024
MAX_TEXT = 4000
MAX_WAIT = 60.0
SOUND_KINDS = ("ambience", "sfx", "ui")
SECONDS_RANGE = {"ambience": (6.0, 28.0), "sfx": (0.2, 20.0), "ui": (0.1, 5.0)}  # worker max 30 s incl. 2 s crossfade
IMAGE_TYPES = {"png": "image/png", "webp": "image/webp", "jpg": "image/jpeg"}
SOUND_TYPES = {"wav": "audio/wav", "mp3": "audio/mpeg", "m4a": "audio/mp4"}
LOOPBACK = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))


class ApiError(Exception):
    def __init__(self, code: int, msg: str, extra: dict | None = None, headers: dict | None = None):
        super().__init__(msg)
        self.code, self.msg, self.extra, self.headers = code, msg, extra or {}, headers or {}


# ---------------------------------------------------------------- key


def key_path() -> Path:
    p = str(config.get("remote_api_key_file") or "").strip()
    return Path(p).expanduser() if p else config.ROOT / ".secrets" / "remote-api.key"


def ensure_key(path: Path) -> None:
    """Create the key file once (0600 in a 0700 directory). An existing key is kept as it is."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    if path.exists():
        os.chmod(path, 0o600)
        return
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(secrets.token_urlsafe(32) + "\n")
    log.info("remote API: generated a new key file at %s", path)


class KeyFile:
    """The bearer key, re-read whenever the file changes. A missing or short file denies every keyed request."""

    def __init__(self, path: Path):
        self.path = path
        self._stamp: tuple | None = None
        self._key: bytes | None = None
        self._lock = threading.Lock()

    def check(self, given: str) -> bool:
        try:
            st = self.path.stat()
        except OSError:
            return False
        with self._lock:
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            if stamp != self._stamp:
                try:
                    k = self.path.read_text().strip()
                except OSError:
                    k = ""
                self._key, self._stamp = (k.encode() if len(k) >= 16 else None), stamp
            key = self._key
        return bool(key) and hmac.compare_digest(given.encode(), key)


# ---------------------------------------------------------------- conversions


def convert_image(data: bytes, fmt: str, max_side: int | None, quality: int) -> bytes:
    if fmt == "png" and not max_side:
        return data
    from PIL import Image

    im = Image.open(io.BytesIO(data))
    im.load()
    if max_side and max(im.size) > max_side:
        im.thumbnail((max_side, max_side), Image.LANCZOS)
    buf = io.BytesIO()
    if fmt == "png":
        im.save(buf, "PNG")
    elif fmt == "webp":
        im.save(buf, "WEBP", quality=quality, method=4)
    else:
        (im if im.mode == "RGB" else im.convert("RGB")).save(buf, "JPEG", quality=quality)
    return buf.getvalue()


_AAC: list[str] = []


def aac_encoder(ffmpeg: str) -> str:
    """Apple's AudioToolbox AAC encoder when ffmpeg has it (exact 2112-frame priming that Apple decoders trim)."""
    if not _AAC:
        try:
            out = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True,
                                 timeout=20).stdout
        except Exception:
            out = ""
        _AAC.append("aac_at" if " aac_at " in out else "aac")
    return _AAC[0]


def convert_audio(wav: bytes, fmt: str, bitrate: str | None) -> bytes:
    """WAV is the stored file (sample-exact loop). mp3 / m4a are encoded in memory through pipes (decrypted media never
    touches the disk); a pipe can't hold a seekable MP4, so m4a is fragmented MP4 (AAC), and both lossy formats add a
    few ms of encoder padding, which matters only when looping."""
    if fmt == "wav":
        return wav
    from .sound.service import FFMPEG

    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-vn"]
    if fmt == "mp3":
        cmd += ["-c:a", "libmp3lame", "-b:a", bitrate or "192k", "-f", "mp3", "pipe:1"]
    else:
        cmd += ["-c:a", aac_encoder(FFMPEG), "-b:a", bitrate or "160k", "-f", "mp4",
                "-movflags", "+frag_keyframe+empty_moov+default_base_moof", "pipe:1"]
    r = subprocess.run(cmd, input=wav, capture_output=True, timeout=180)
    if r.returncode != 0 or not r.stdout:
        raise ApiError(500, f"audio conversion to {fmt} failed: {r.stderr.decode(errors='replace').strip()[:200]}")
    return r.stdout


# ---------------------------------------------------------------- request helpers


def _text(body: dict, key: str) -> str:
    v = body.get(key)
    if v is None:
        return ""
    if not isinstance(v, str):
        raise ApiError(400, f"{key} must be a string")
    v = v.strip()
    if len(v) > MAX_TEXT:
        raise ApiError(400, f"{key} is longer than {MAX_TEXT} characters")
    return v


def _flag(body: dict, key: str) -> bool:
    v = body.get(key, False)
    if not isinstance(v, bool):
        raise ApiError(400, f"{key} must be true or false")
    return v


def _num(body: dict, key: str, lo: float, hi: float, default=None, integer: bool = False):
    v = body.get(key)
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ApiError(400, f"{key} must be a number")
    if not lo <= v <= hi:
        raise ApiError(400, f"{key} must be between {lo:g} and {hi:g}")
    return int(v) if integer else float(v)


def _q_int(q: dict, key: str, lo: int, hi: int) -> int | None:
    v = q.get(key)
    if v in (None, ""):
        return None
    if not v.isdigit() or not lo <= int(v) <= hi:
        raise ApiError(400, f"{key} must be an integer between {lo} and {hi}")
    return int(v)


def _bearer(h) -> str:
    auth = h.headers.get("Authorization", "")
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    return h.headers.get("X-API-Key", "").strip()


# ---------------------------------------------------------------- the API


class RemoteAPI:
    def __init__(self, daemon, host: str, port: int, allow: str, key_file: Path, max_active: int):
        self.d = daemon
        self.host, self.port = host, port
        self.nets = [ipaddress.ip_network(x.strip(), strict=False) for x in allow.split(",") if x.strip()]
        self.keys = KeyFile(key_file)
        self.max_active = max(1, max_active)
        self.loopback_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.remote: dict[str, dict] = {}  # job_id -> {"domain", "project", "id", "kind"}
        self._lock = threading.Lock()
        self._noted: dict[str, float] = {}  # rate-limits refusal log lines per peer
        self.oneshot = OneShots(daemon)  # stateless /v1/oneshot/* jobs (results in memory only)

    # ------------------------------------------------------------ server

    def start(self) -> None:
        api = self

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

            def verify_request(self, request, client_address):
                return api.peer_allowed(request, client_address)

        class Handler(BaseHTTPRequestHandler):
            server_version = "localgen"
            sys_version = ""
            timeout = 90  # socket ops; long-polls do not read the socket

            def log_message(self, *a):
                pass

            def do_GET(self):
                api.handle(self, "GET")

            def do_POST(self):
                api.handle(self, "POST")

            def do_DELETE(self):
                api.handle(self, "DELETE")

        srv = Server((self.host, self.port), Handler)
        threading.Thread(target=srv.serve_forever, name="remote-api", daemon=True).start()
        self.oneshot.start()

    def note(self, peer: str, msg: str) -> None:
        now = time.time()
        if now - self._noted.get(peer, 0) > 600:
            self._noted[peer] = now
            log.warning("remote API: %s (%s; further ones from this address muted for 10 min)", msg, peer)

    def in_nets(self, ip) -> bool:
        return any(ip.version == n.version and ip in n for n in self.nets)

    def peer_allowed(self, request, client_address) -> bool:
        try:
            src = ipaddress.ip_address(client_address[0])
            dst = ipaddress.ip_address(request.getsockname()[0])
        except (ValueError, OSError):
            return False
        if src.is_loopback:
            return dst.is_loopback
        if self.in_nets(src) and self.in_nets(dst):
            return True
        self.note(str(src), f"refused a connection to {dst} from outside the allowed networks")
        return False

    def authorize(self, h, method: str) -> None:
        given = _bearer(h)
        if given:
            if self.keys.check(given):
                return
            self.note(h.client_address[0], "rejected a request with a wrong key")
            raise ApiError(401, "invalid key", headers={"WWW-Authenticate": 'Bearer realm="localgen"'})
        src = ipaddress.ip_address(h.client_address[0])
        browserish = (h.headers.get("Origin") is not None
                      or h.headers.get("Sec-Fetch-Site", "none") not in ("none", "same-origin")
                      or h.headers.get("Host", "") not in self.loopback_hosts)
        if src.is_loopback and not browserish:
            return
        raise ApiError(401, "a bearer key is required", headers={"WWW-Authenticate": 'Bearer realm="localgen"'})

    def handle(self, h, method: str) -> None:
        try:
            self.authorize(h, method)
            self.d.last_request = time.time()
            self.route(h, method)
        except (ApiError, OneShotError) as e:
            self.send_json(h, e.code, {"error": e.msg, **e.extra}, e.headers)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            path = urlparse(h.path).path
            # One-shot requests leave no content in the logs: a traceback can quote the prompt or text.
            log.error("remote API %s %s failed: %s", method, path, type(e).__name__,
                      exc_info=not path.startswith("/v1/oneshot"))
            try:
                self.send_json(h, 500, {"error": f"internal error ({type(e).__name__})"})
            except OSError:
                pass

    # ------------------------------------------------------------ plumbing

    def send(self, h, code: int, data: bytes, ctype: str, extra: dict | None = None) -> None:
        h.send_response(code)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Length", str(len(data)))
        h.send_header("Cache-Control", "no-store")
        h.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            h.send_header(k, v)
        h.end_headers()
        h.wfile.write(data)

    def send_json(self, h, code: int, obj: dict, extra: dict | None = None) -> None:
        self.send(h, code, json.dumps(obj, default=str).encode(), "application/json", extra)

    def body(self, h, limit: int = MAX_BODY) -> dict:
        n = int(h.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        if n > limit:
            raise ApiError(413, f"body larger than {limit} bytes")
        if h.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            raise ApiError(415, "Content-Type must be application/json")
        try:
            obj = json.loads(h.rfile.read(n))
        except ValueError:
            raise ApiError(400, "body is not valid JSON") from None
        if not isinstance(obj, dict):
            raise ApiError(400, "body must be a JSON object")
        return obj

    def route(self, h, method: str) -> None:
        u = urlparse(h.path)
        parts = [unquote(p) for p in u.path.split("/") if p]
        q = {k: v[-1] for k, v in parse_qs(u.query).items()}
        if parts[:1] != ["v1"]:
            raise ApiError(404, "not found (the API lives under /v1)")
        p = parts[1:]
        if method == "GET" and p == ["health"]:
            return self.send_json(h, 200, self.health())
        if method == "POST" and p == ["image"]:
            return self.send_json(h, 202, self.submit_image(self.body(h)))
        if method == "POST" and p == ["sound"]:
            return self.send_json(h, 202, self.submit_sound(self.body(h)))
        if method == "POST" and p == ["unload"]:
            return self.send_json(h, 200, self.unload(self.body(h)))
        if p[:1] == ["oneshot"]:
            return self.oneshot.route(self, h, method, p[1:], q)
        if method == "GET" and p == ["jobs"]:
            return self.send_json(h, 200, {"jobs": [self.view(j) for j in self.own_jobs()]})
        if len(p) >= 2 and p[0] == "jobs":
            job = self.job(p[1])
            if method == "GET" and len(p) == 2:
                w = q.get("wait", "")
                wait = min(MAX_WAIT, float(w)) if w.replace(".", "", 1).isdigit() else 0
                if wait:
                    job.done_event.wait(wait)
                return self.send_json(h, 200, self.view(job))
            if (method == "POST" and p[2:] == ["cancel"]) or (method == "DELETE" and len(p) == 2):
                if not job.done_event.is_set():
                    job.cancel()
                    log.info("remote API: cancelled job %s", job.id)
                return self.send_json(h, 200, self.view(job))
            if method == "GET" and p[2:] == ["result"]:
                if job.status != "done" or not job.result:
                    raise ApiError(409, f"job is {job.status}, not done", self.view(job))
                info = self.remote[job.id]
                return self.send_media(h, info["domain"], job.result["project"], job.result["id"],
                                       job.result["version"], q)
        if method == "GET" and len(p) == 4 and p[0] == "assets" and p[1] in ("image", "sound"):
            return self.send_media(h, p[1], p[2], p[3], _q_int(q, "version", 1, 10**9), q)
        raise ApiError(404, "not found")

    # ------------------------------------------------------------ jobs

    def own_jobs(self) -> list[Job]:
        with self._lock:
            known = {jid: self.d.jobs.jobs.get(jid) for jid in list(self.remote)}
            for jid, j in known.items():
                if j is None:  # aged out of the daemon's job list
                    self.remote.pop(jid, None)
        return sorted((j for j in known.values() if j), key=lambda j: j.created, reverse=True)

    def job(self, job_id: str) -> Job:
        j = self.d.jobs.jobs.get(job_id)
        if not j or job_id not in self.remote:
            raise ApiError(404, f"unknown job {job_id} (jobs are kept in memory; after a daemon restart fetch the "
                                "result by library id: /v1/assets/<domain>/<project>/<id>)")
        return j

    def ahead(self, job: Job) -> int:
        """Jobs in the same lane that will run before this one (including the one running now)."""
        jobs = list(self.d.jobs.jobs.values())
        return sum(1 for j in jobs if j.lane == job.lane and not j.done_event.is_set() and j.created < job.created)

    def view(self, job: Job) -> dict:
        info = self.remote.get(job.id, {})
        d = job.to_dict(full=False)
        out = {"job_id": job.id, "domain": info.get("domain"), "kind": info.get("kind"), "status": job.status,
               "project": info.get("project"), "id": info.get("id"), "elapsed_s": d.get("elapsed_s")}
        if job.status == "queued":
            out["queued_s"] = d.get("queued_s")
            out["ahead"] = self.ahead(job)
        if job.progress:
            out["progress"] = {k: v for k, v in job.progress.items() if k in ("stage", "step", "total")}
        if job.error:
            out["error"] = job.error
        if job.status == "done" and job.result:
            fmts = list(IMAGE_TYPES if info.get("domain") == "image" else SOUND_TYPES)
            out["result"] = {**job.result, "url": f"/v1/jobs/{job.id}/result", "formats": fmts,
                             "asset_url": f"/v1/assets/{info.get('domain')}/{quote(job.result['project'])}/"
                                          f"{quote(job.result['id'])}?version={job.result['version']}"}
        return out

    def capacity(self) -> None:
        active = sum(1 for j in self.own_jobs() if not j.done_event.is_set())
        if active >= self.max_active:
            raise ApiError(429, f"{active} remote jobs already queued or running (limit {self.max_active})",
                           headers={"Retry-After": "60"})

    def naming(self, body: dict, domain: str) -> tuple[str, str, list[str]]:
        project = _text(body, "project") or "remote"
        if not NAME_RE.match(project):
            raise ApiError(400, "project must be 1-80 characters of letters, digits, '.', '_' or '-'")
        asset_id = _text(body, "id") or f"{domain}-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
        if not NAME_RE.match(asset_id):
            raise ApiError(400, "id must be 1-80 characters of letters, digits, '.', '_' or '-'")
        tags = body.get("tags") or []
        if not isinstance(tags, list) or len(tags) > 8 or not all(isinstance(t, str) and TAG_RE.match(t) for t in tags):
            raise ApiError(400, "tags must be a list of at most 8 short names (letters, digits, '.', '_', ':', '-')")
        return project, asset_id, tags

    def tag_asset(self, store, project: str, asset_id: str, tags: list[str]) -> list[str]:
        a = store.get(project, asset_id)
        if a and API_TAG not in a["tags"]:
            raise ApiError(409, f"{project}:{asset_id} already exists and was not made through this API; "
                                "pick another id")
        merged = list(dict.fromkeys([*(a["tags"] if a else []), API_TAG, *tags]))
        return merged

    def track(self, job: Job, domain: str, kind: str, project: str, asset_id: str) -> dict:
        with self._lock:
            self.remote[job.id] = {"domain": domain, "kind": kind, "project": project, "id": asset_id}
        log.info("remote API: %s job %s queued (%s:%s)", kind, job.id, project, asset_id)
        return {**self.view(job), "links": {"self": f"/v1/jobs/{job.id}", "result": f"/v1/jobs/{job.id}/result",
                                            "cancel": f"/v1/jobs/{job.id}/cancel"}}

    # ------------------------------------------------------------ health

    def health(self) -> dict:
        jobs = list(self.d.jobs.jobs.values())
        lanes: dict[str, dict] = {}
        for lane in self.d.jobs.queues:
            cur = self.d.jobs.current.get(lane)
            running = None if cur is None else {
                "kind": cur.kind, "remote": cur.id in self.remote,
                "elapsed_s": round(time.time() - (cur.started or time.time()), 1)}
            if running is not None:
                running["oneshot"] = cur.id in self.oneshot.entries
            queued = sum(1 for j in jobs if j.lane == lane and j.status == "queued")
            lanes[lane] = {"running": running, "queued": queued,
                           "busy": running is not None, "queue_length": queued}
        res = self.d.residency.status()
        engines = {n: {"running": e["running"], "busy": e["busy"], "loaded": e["running"],
                       "detail": e.get("loaded"), "est_gb": e.get("est_gb"), "idle_s": e.get("idle_s")}
                   for n, e in res["engines"].items()}
        image_models = {n: m["available"] for n, m in self.d.image.models().items()}
        sm = self.d.sound.models()
        active_remote = sum(1 for j in self.own_jobs() if not j.done_event.is_set())
        have_base = bool(config.snapshot(config.QWEN_BASE_REPO))
        gens = {f"image/qwen-image-{n}": ("image", "qwen-image", ok and have_base, "/v1/oneshot/image")
                for n, ok in image_models.items()}
        gens.update({f"sound/{n}": ("sound", "sa3", bool(sm.get(n, {}).get("available")), "/v1/oneshot/sound")
                     for n in ("sa3-small", "sa3-medium")})
        gens["voice/moss-voicegen"] = ("voice", "moss-voice", bool(sm.get("moss-voicegenerator", {}).get("available")),
                                       "/v1/oneshot/voice")
        gens["voice/moss-tts"] = ("voice", "moss-voice", bool(sm.get("moss-tts-v1.5", {}).get("available")),
                                  "/v1/oneshot/voice")
        generators = {name: {"kind": kind, "engine": eng, "available": ok,
                             "loaded": bool(engines.get(eng, {}).get("running")),
                             "busy": bool(engines.get(eng, {}).get("busy")),
                             "memory_gb": config.ENGINE_GB.get(eng), "lane": "gen", "endpoint": ep}
                      for name, (kind, eng, ok, ep) in gens.items()}
        return {
            "ok": True, "service": "localgen", "api": 1, "pid": os.getpid(),
            "uptime_s": round(time.time() - self.d.started),
            "busy": any(v["running"] for v in lanes.values()) or any(e["busy"] for e in engines.values()),
            "queue_length": sum(v["queued"] for v in lanes.values()),
            "lanes": lanes,
            "loaded": [n for n, e in engines.items() if e["running"]],
            "engines": engines,
            "system_free_percent": res.get("system_free_percent"),
            "models": {"image": image_models,
                       # POST /v1/sound (library path) still renders with MOSS-SoundEffect:
                       "sound": {k: bool(sm.get("moss-soundeffect", {}).get("available")) for k in SOUND_KINDS},
                       "sa3": {n: bool(sm.get(n, {}).get("available")) for n in ("sa3-small", "sa3-medium")},
                       "voice": {"moss-voicegen": bool(sm.get("moss-voicegenerator", {}).get("available")),
                                 "moss-tts": bool(sm.get("moss-tts-v1.5", {}).get("available"))}},
            "generators": generators,
            "remote": {"active": active_remote, "max_active": self.max_active,
                       "accepting": active_remote < self.max_active},
            "oneshot": self.oneshot.stats(),
        }

    # ------------------------------------------------------------ unload

    def unload(self, body: dict) -> dict:
        """Stop idle engines now (the MCP tools' unload_models). Busy engines are skipped, not interrupted."""
        names = body.get("engines")
        known = list(self.d.engines)
        if names is not None:
            if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
                raise ApiError(400, "engines must be a list of engine names")
            bad = [n for n in names if n not in known]
            if bad:
                raise ApiError(400, f"unknown engine(s) {', '.join(bad)}; known: {', '.join(known)}")
        wanted = names if names else known
        busy = [n for n in wanted if self.d.engines[n].running and self.d.engines[n].busy]
        unloaded = self.d.residency.unload(names or None)
        if unloaded:
            log.info("remote API: unloaded %s", ", ".join(unloaded))
        return {"unloaded": unloaded, "busy": busy,
                "loaded": [n for n, e in self.d.engines.items() if e.running]}

    # ------------------------------------------------------------ image

    def submit_image(self, body: dict) -> dict:
        from .image import prompts as IP
        from .image.service import VARY_HINTS, VARY_TEMPERATURE, VARY_TEXT, render_size

        svc, store = self.d.image, self.d.image.store
        prompt, brief = _text(body, "prompt"), _text(body, "brief")
        if not prompt and not brief:
            raise ApiError(400, "give a prompt (used as-is) or a brief (the director writes the prompt)")
        instructions = _text(body, "instructions")
        model = body.get("model") or "turbo"
        if model not in config.IMAGE_MODELS:
            raise ApiError(400, f"model must be one of {', '.join(config.IMAGE_MODELS)}")
        model, _ = config.resolve_image_model(model)
        gguf = config.image_model_file(model)
        base_dir = config.snapshot(config.QWEN_BASE_REPO)
        if not gguf or not base_dir:
            raise ApiError(503, config.image_model_missing(model) if not gguf else "base pipeline not downloaded")
        w = _num(body, "width", 64, 4096, integer=True)
        h = _num(body, "height", 64, 4096, integer=True)
        if (w is None) != (h is None):
            raise ApiError(400, "give both width and height, or neither")
        target = (w, h) if w else None
        alpha, tileable = _flag(body, "alpha"), _flag(body, "tileable")
        max_mp = config.resolve_megapixels(_num(body, "max_megapixels", 0.25, 1.5))[0]
        rw, rh = render_size(target, max_mp)
        seed = _num(body, "seed", 0, 2**31 - 1, integer=True)
        seed = seed if seed is not None else random.randrange(1, 2**31)
        vary = _num(body, "vary", 0, 3, 0, integer=True)
        negative = _text(body, "negative_prompt")
        project, asset_id, tags = self.naming(body, "image")
        m = config.IMAGE_MODELS[model]
        self.capacity()
        tags = self.tag_asset(store, project, asset_id, tags)
        style = store.project(project)["style_guide"]
        store.upsert(project, asset_id, prompt=prompt or None, brief=brief or None, negative_prompt=negative or None,
                     spec={"width": w, "height": h, "alpha": alpha, "tileable": tileable, "model": model},
                     tags=tags, prompt_author=API_TAG)

        def run(job: Job) -> dict:
            p = prompt
            if not p:
                job.update(stage="writing prompt")
                lines = [
                    f"PROJECT STYLE GUIDE:\n{style.strip()}" if style else "",
                    f"ASSET: {project}:{asset_id}",
                    f"BRIEF: {brief}",
                    f"OUTPUT: {f'{w}x{h} px' if target else 'size not fixed'}; "
                    f"{'TRANSPARENT background (alpha)' if alpha else 'opaque'}"
                    f"{'; TILEABLE seamless texture' if tileable else ''}.",
                    "No reference images: the prompt must stand alone.",
                    f"EXTRA INSTRUCTIONS: {instructions}" if instructions else "",
                    VARY_TEXT.get(vary, ""),
                    ("If they fit the brief, lean towards: " + "; ".join(random.sample(VARY_HINTS, 2))
                     + " (ignore any that conflict with it).") if vary >= 3 else "",
                    "Write the final Qwen-Image prompt now.",
                ]
                res = svc.director(lambda d: d.chat(IP.PROMPT_SYSTEM, "\n\n".join(x for x in lines if x), [],
                                                    schema=IP.PROMPT_SCHEMA, temperature=VARY_TEMPERATURE[vary],
                                                    seed=random.randrange(2**31)))
                p = res["prompt"].strip()
                store.upsert(project, asset_id, prompt=p, prompt_author="director", prompt_meta={"via": API_TAG})
            if alpha:
                p = IP.ensure_alpha(p)
            if tileable:
                p = IP.ensure_tile(p)
            job.check_cancel()
            (v,) = store.reserve_versions(project, asset_id, 1)
            job.update(stage="waiting for qwen-image")
            with svc.residency.use("qwen-image") as eng:
                job.on_cancel.append(eng.cancel)
                job.check_cancel()
                res = eng.call("generate", {
                    "variant": model, "gguf": gguf, "base": str(base_dir), "prompt": p, "negative_prompt": negative,
                    "width": rw, "height": rh, "steps": m["steps"], "cfg": m["cfg"], "sigmas": m["sigmas"],
                    "scheduler_overrides": m.get("scheduler_overrides"), "seed": seed, "images_b64": [],
                    "alpha": alpha, "tileable": tileable, "target": list(target) if target else None, "trim": True,
                }, on_event=lambda ev: job.update(**{k: ev[k] for k in ("stage", "step", "total") if k in ev}))
            params_rec = {"model": model, "prompt": p, "negative_prompt": negative, "refs": [], "alpha": alpha,
                          "tileable": tileable, "target": list(target) if target else None, "render": [rw, rh],
                          "seed": seed, "steps": m["steps"], "cfg": m["cfg"], "transformer": Path(gguf).name,
                          "via": API_TAG}
            ver = store.add_version(project, asset_id, v, base64.b64decode(res["png_b64"]), ".png",
                                    base64.b64decode(res["raw_b64"]), "generated", params=params_rec,
                                    metrics={"seconds": res["seconds"], "size": res["size"], "mode": res["mode"],
                                             **res.get("notes", {})})
            job.update(stage="done")
            return {"ref": ver["ref"], "project": project, "id": asset_id, "version": v, "model": model,
                    "prompt": p, "seed": seed, "size": res["size"], "mode": res["mode"],
                    "render_seconds": res["seconds"]}

        job = self.d.jobs.submit("remote.image", "gen", run, {"project": project, "id": asset_id, "model": model,
                                                              "via": API_TAG})
        return self.track(job, "image", "image", project, asset_id)

    # ------------------------------------------------------------ sound

    def submit_sound(self, body: dict) -> dict:
        from .sound import prompts as SP

        svc, store = self.d.sound, self.d.sound.store
        kind = body.get("kind") or "ambience"
        if kind not in SOUND_KINDS:
            raise ApiError(400, f"kind must be one of {', '.join(SOUND_KINDS)}")
        caption = _text(body, "caption") or _text(body, "prompt")
        brief = _text(body, "brief")
        if not caption and not brief:
            raise ApiError(400, "give a caption (sent to MOSS as-is) or a brief (the director writes the caption)")
        instructions = _text(body, "instructions")
        lo, hi = SECONDS_RANGE[kind]
        seconds = _num(body, "seconds", lo, hi)
        count = _num(body, "count", 1, 4, 1, integer=True)
        seed = _num(body, "seed", 0, 2**31 - 1, integer=True)
        seed = seed if seed is not None else random.randrange(1, 2**31)
        negative = _text(body, "negative_prompt")
        if not svc.models().get("moss-soundeffect", {}).get("available"):
            raise ApiError(503, "MOSS-SoundEffect is not downloaded on this Mac")
        project, asset_id, tags = self.naming(body, "sound")
        self.capacity()
        tags = self.tag_asset(store, project, asset_id, tags)
        style = store.project(project)["style_guide"]
        store.upsert(project, asset_id, prompt=caption or None, brief=brief or None, negative_prompt=negative or None,
                     spec={"kind": kind, "seconds": seconds}, tags=tags, prompt_author=API_TAG)

        def run(job: Job) -> dict:
            cap, neg, secs = caption, negative, seconds
            if not cap:
                job.update(stage="writing prompt")
                lines = [
                    f"PROJECT STYLE GUIDE ({project}):\n{style.strip()}" if style else "",
                    f"SOUND: {project}:{asset_id}  kind={kind}" + (f"  seconds={secs}" if secs else ""),
                    f"BRIEF: {brief}",
                    f"EXTRA INSTRUCTIONS: {instructions}" if instructions else "",
                    "Write it now.",
                ]
                res = svc.director(lambda d: d.chat(SP.PROMPT_SYSTEM_MOSS, "\n\n".join(x for x in lines if x),
                                                    schema=SP.PROMPT_SCHEMA, temperature=0.7))
                cap = (res.get("prompt") or "").strip()
                if not cap:
                    raise StoreError("the director returned an empty caption")
                neg = neg or (res.get("negative_prompt") or "").strip()
                if not secs:
                    secs = min(hi, max(lo, float(res.get("seconds") or SP.DEFAULT_SECONDS[kind])))
                store.upsert(project, asset_id, prompt=cap, negative_prompt=neg or None, spec={"seconds": secs},
                             prompt_author="director", prompt_meta={"via": API_TAG})
            secs = secs or SP.DEFAULT_SECONDS[kind]
            neg = neg or SP.default_negative(kind, "moss")
            job.check_cancel()
            job.update(stage="waiting for moss-sfx")
            with svc.residency.use("moss-sfx") as eng:
                job.on_cancel.append(eng.cancel)
                job.check_cancel()
                res = eng.call("generate", {"prompt": cap, "negative_prompt": neg, "kind": kind, "seconds": secs,
                                            "seed": seed, "steps": 50, "cfg": 4.0, "count": count},
                               on_event=lambda ev: job.update(**{k: ev[k] for k in ("stage", "step", "total")
                                                                 if k in ev}))
            takes = [t for t in res["takes"] if t.get("wav_b64")]
            if not takes:
                raise StoreError("no usable take: " + "; ".join(", ".join(t.get("reject") or []) for t in res["takes"]))
            versions = store.reserve_versions(project, asset_id, len(takes))
            out = []
            for v, t in zip(versions, takes):
                metrics = {k: t[k] for k in ("seconds", "lufs", "true_peak_db", "reject") if k in t}
                params_rec = {"engine": "moss-sfx", "prompt": cap, "negative_prompt": neg, "seed": t.get("seed"),
                              "kind": kind, "seconds": secs, "steps": 50, "cfg": 4.0, "via": API_TAG}
                ver = store.add_version(project, asset_id, v, base64.b64decode(t["wav_b64"]), ".wav",
                                        base64.b64decode(t["raw_b64"]), "generated", params=params_rec, metrics=metrics)
                out.append({"ref": ver["ref"], "version": v, **metrics})
            best = next((t for t in out if not t.get("reject")), out[0])
            job.update(stage="done")
            return {"ref": best["ref"], "project": project, "id": asset_id, "version": best["version"],
                    "kind": kind, "loop": kind == "ambience", "caption": cap, "seconds": best.get("seconds"),
                    "lufs": best.get("lufs"), "reject": best.get("reject") or [], "sample_rate": res.get("sample_rate"),
                    "takes": out if len(out) > 1 else None}

        job = self.d.jobs.submit("remote.sound", "gen", run, {"project": project, "id": asset_id, "kind": kind,
                                                              "via": API_TAG})
        return self.track(job, "sound", kind, project, asset_id)

    # ------------------------------------------------------------ media

    def send_media(self, h, domain: str, project: str, asset_id: str, version: int | None, q: dict) -> None:
        store = self.d.image.store if domain == "image" else self.d.sound.store
        a = store.get(project, asset_id)
        if not a or API_TAG not in a["tags"]:
            raise ApiError(404, f"no {domain} {project}:{asset_id} made through this API")
        try:
            v = store.resolve(Ref(project, asset_id, version))
        except StoreError as e:
            raise ApiError(404, str(e)) from None
        data = store.data(v)
        name = f"{project}_{asset_id}_v{v['version']}"
        extra = {"X-Ref": quote(v["ref"], safe=":@"), "X-Version": str(v["version"])}
        if domain == "image":
            fmt = (q.get("format") or "png").lower().replace("jpeg", "jpg")
            if fmt not in IMAGE_TYPES:
                raise ApiError(400, f"format must be one of {', '.join(IMAGE_TYPES)}")
            max_side = _q_int(q, "max", 16, 8192) or _q_int(q, "max_side", 16, 8192)
            quality = _q_int(q, "quality", 1, 100) or 85
            out = convert_image(data, fmt, max_side, quality)
            ctype = IMAGE_TYPES[fmt]
        else:
            fmt = (q.get("format") or "wav").lower()
            if fmt not in SOUND_TYPES:
                raise ApiError(400, f"format must be one of {', '.join(SOUND_TYPES)} (wav is the sample-exact loop)")
            bitrate = q.get("bitrate")
            if bitrate and not BITRATE_RE.match(bitrate):
                raise ApiError(400, "bitrate looks like 128k")
            out = convert_audio(data, fmt, bitrate)
            ctype = SOUND_TYPES[fmt]
            extra["X-Loop"] = "true" if a["spec"].get("kind") == "ambience" else "false"
            if v["metrics"].get("seconds") is not None:
                extra["X-Duration"] = str(v["metrics"]["seconds"])
        extra["Content-Disposition"] = f"inline; filename*=UTF-8''{quote(name)}.{fmt}"
        self.send(h, 200, out, ctype, extra)


def start_remote_api(daemon) -> RemoteAPI | None:
    """Called by the daemon at startup. Raises on a bad config or a busy port (the daemon logs it and carries on)."""
    port = int(config.get("remote_api_port"))
    if not port:
        return None
    path = key_path()
    ensure_key(path)
    api = RemoteAPI(daemon, str(config.get("remote_api_host")), port, str(config.get("remote_api_allow")), path,
                    int(config.get("remote_api_max_active")))
    api.start()
    log.info("remote API on %s:%d (loopback + %s; bearer key file %s)", api.host, port,
             ",".join(map(str, api.nets)) or "loopback only", path)
    return api
