"""The shared localgen daemon: owns every model process, the job queues and the asset libraries.

The stdio MCP servers (one per Claude session, per service) are thin clients that talk to this one process over a unix
socket (.run/daemon.sock), so several sessions share one copy of each model and jobs outlive the session that
started them. The MCP servers start the daemon on demand; it exits after LOCALGEN_DAEMON_IDLE_EXIT_MINUTES with no
models loaded and no jobs.

Protocol: POST /rpc {"method": "image.generate", "params": {...}} -> {"ok": true, "result": ...} | {"ok": false, "error"}
"""

from __future__ import annotations

import json
import logging
import os
import signal
import socketserver
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler

from . import config
from .crypto import LibraryKeys, master_key
from .director import Director
from .engines import Residency, WorkerEngine
from .image.service import ImageService
from .jobs import Jobs
from .sound.service import SoundService
from .store import Store, StoreError

log = logging.getLogger("localgen.daemon")


class Daemon:
    def __init__(self):
        moss_env = {"TORCHDYNAMO_DISABLE": "1"}
        self.engines = {
            "director": Director(config.ENGINE_GB["director"]),
            "qwen-image": WorkerEngine("qwen-image", "qwen_image_python", "qwen_image_worker.py",
                                       config.ENGINE_GB["qwen-image"],
                                       env={"LOCALGEN_IMAGE_DEQUANTIZE": "1" if config.get("image_dequantize") else "0",
                                            "LOCALGEN_IMAGE_TE_RESIDENT":
                                                "1" if config.get("image_text_encoder_resident") else "0",
                                            "LOCALGEN_IMAGE_CONDITION_RESOLUTION":
                                                str(config.get("image_condition_resolution"))}),
            "moss-sfx": WorkerEngine("moss-sfx", "moss_sfx_python", "moss_sfx_worker.py", config.ENGINE_GB["moss-sfx"],
                                     env={**moss_env, "LOCALGEN_MOSS_SRC": config.get("moss_src")}),
            "moss-voice": WorkerEngine("moss-voice", "moss_voice_python", "moss_voice_worker.py",
                                       config.ENGINE_GB["moss-voice"], env=moss_env),
            # Stable Audio 3 (MLX): the default ui / sfx / ambience model; holds both variants once used.
            "sa3": WorkerEngine("sa3", "sa3_python", "sa3_worker.py", config.ENGINE_GB["sa3"],
                                env={"LOCALGEN_SA3_SRC": config.get("sa3_src"),
                                     **({"LOCALGEN_SA3_WEIGHTS": str(config.sa3_weights_dir())}
                                        if config.sa3_weights_dir() else {})}),
        }
        self.residency = Residency(self.engines)
        self.jobs = Jobs()
        self.image = ImageService(open_store("image", self.gallery_url()), self.residency, self.jobs)
        self.sound = SoundService(open_store("sound", self.gallery_url()), self.residency, self.jobs)
        self.started = time.time()
        self.last_request = time.time()
        self.methods = {
            "ping": lambda p: {"pong": True, "pid": os.getpid()},
            "status": self.status,
            "unload": lambda p: {"unloaded": self.residency.unload(p.get("engines") or None)},
            "job.get": self.job_get,
            "job.list": lambda p: {"jobs": self.jobs.list(bool(p.get("active_only")))},
            "job.cancel": self.job_cancel,
            "shutdown": self.shutdown,
            "gallery": lambda p: {"url": self.gallery_url()},
        }
        for prefix, svc in (("image", self.image), ("sound", self.sound)):
            for name in ("add", "analyze", "prompts", "generate", "remove", "list", "get", "update", "export",
                         "configure_project", "models", "play", "download", "trash", "thumbs"):
                fn = getattr(svc, name, None)
                if fn is not None:
                    self.methods[f"{prefix}.{name}"] = fn

    def status(self, p: dict) -> dict:
        return {
            "pid": os.getpid(), "uptime_s": round(time.time() - self.started),
            **self.residency.status(),
            "jobs": self.jobs.list(active_only=True),
            "image_models": self.image.models(),
            "sound_models": self.sound.models(),
            "gallery": self.gallery_url(),
            "libraries": {"image": {"path": str(config.LIBRARIES["image"]), **self.image.store.stats()},
                          "sound": {"path": str(config.LIBRARIES["sound"]), **self.sound.store.stats()},
                          "encryption": "SQLCipher database + AES-256-GCM blobs; key in the macOS Keychain"},
            "logs": str(config.LOGS),
        }

    def gallery_url(self, p: dict | None = None) -> str | None:
        port = int(config.get("gallery_port"))
        return f"http://127.0.0.1:{port}" if port else None

    def job_get(self, p: dict) -> dict:
        wait = float(p.get("wait_seconds") or 0)
        job = self.jobs.wait(p["job_id"], wait) if wait > 0 else self.jobs.get(p["job_id"])
        return job.to_dict()

    def job_cancel(self, p: dict) -> dict:
        job = self.jobs.get(p["job_id"])
        job.cancel()
        return job.to_dict(full=False)

    def shutdown(self, p: dict) -> dict:
        threading.Thread(target=self._exit, daemon=True).start()
        return {"stopping": True}

    def _exit(self) -> None:
        time.sleep(0.2)
        for e in self.engines.values():
            try:
                e.stop()
            except Exception:
                pass
        try:
            config.SOCKET.unlink()
        except FileNotFoundError:
            pass
        os._exit(0)

    def call(self, method: str, params: dict):
        self.last_request = time.time()
        fn = self.methods.get(method)
        if not fn:
            raise StoreError(f"unknown method {method}")
        return fn(params or {})

    def idle_watch(self) -> None:
        while True:
            time.sleep(60)
            mins = float(config.get("daemon_idle_exit_minutes"))
            if mins <= 0:
                continue
            busy = self.jobs.active() or any(e.running for e in self.engines.values())
            if not busy and time.time() - self.last_request > mins * 60:
                log.info("idle for %.0f min with nothing loaded: exiting", mins)
                self._exit()


def open_store(domain: str, gallery: str | None) -> Store:
    """Open a library with its Keychain-derived keys. A new key is only ever generated when no encrypted library
    exists yet (a missing key with existing data is an error, not a reason to start over)."""
    root = config.LIBRARIES[domain]
    encrypted = [p for p in config.LIBRARIES.values() if (p / "library.db").exists()
                 and (p / "library.db").read_bytes()[:16] != b"SQLite format 3\x00"]
    keys = LibraryKeys(master_key(create=not encrypted), domain)
    return Store(root, keys, url_base=f"{gallery}/file/{domain}" if gallery else None)


class Handler(BaseHTTPRequestHandler):
    daemon_obj: Daemon

    def log_message(self, fmt, *args):  # quiet
        pass

    def address_string(self):
        return "uds"

    def _send(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/ping":
            self._send(200, {"ok": True, "result": {"pong": True, "pid": os.getpid()}})
        else:
            self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        if self.path != "/rpc":
            return self._send(404, {"ok": False, "error": "not found"})
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            method = req.get("method", "")
            result = self.daemon_obj.call(method, req.get("params") or {})
            self._send(200, {"ok": True, "result": result})
        except (StoreError, KeyError, ValueError) as e:
            msg = str(e) if not isinstance(e, KeyError) else f"missing or unknown key: {e}"
            self._send(200, {"ok": False, "error": msg})
        except Exception as e:
            log.error("rpc failed: %s", traceback.format_exc())
            self._send(200, {"ok": False, "error": f"{type(e).__name__}: {e}"})


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    os.umask(0o077)  # everything the daemon creates (db, blobs, socket, logs) is private to this user
    config.RUN.mkdir(parents=True, exist_ok=True)
    config.LOGS.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(config.LOGS / "daemon.log"), logging.StreamHandler(sys.stderr)])
    import httpx

    def other_alive() -> bool:
        if not config.SOCKET.exists():
            return False
        try:
            httpx.Client(transport=httpx.HTTPTransport(uds=str(config.SOCKET)), timeout=2).get("http://d/ping")
            return True
        except Exception:
            return False

    if other_alive():
        # Another instance (e.g. one an MCP server auto-started) owns the socket. Under launchd (KeepAlive) exiting
        # would just respawn us every 10 s, so wait and take over when it goes away.
        log.info("another daemon is running; waiting to take over")
        while other_alive():
            time.sleep(15)
    if config.SOCKET.exists():
        config.SOCKET.unlink()
    d = Daemon()
    Handler.daemon_obj = d
    if int(config.get("gallery_port")):
        from .gallery import Gallery
        try:
            gal = Gallery(d, int(config.get("gallery_port")))
            gal.start()
            log.info("gallery on %s", d.gallery_url())
        except OSError as e:
            log.warning("gallery not started (port %s): %s", config.get("gallery_port"), e)
        else:
            if int(config.get("public_api_port")):
                host, port = config.get("public_api_host"), int(config.get("public_api_port"))
                try:
                    gal.start_public(host, port, int(config.get("public_api_max_inflight")))
                    log.info("PUBLIC one-shot API (no auth) on %s:%d/generate-image", host, port)
                except OSError as e:
                    log.warning("public API not started (%s:%d): %s", host, port, e)
    if int(config.get("remote_api_port")):
        try:  # fail soft: the daemon, gallery and MCP socket never depend on the remote API
            from .remote_api import start_remote_api
            start_remote_api(d)
        except Exception as e:  # noqa: BLE001
            log.warning("remote API not started: %s: %s", type(e).__name__, e)
    srv = Server(str(config.SOCKET), Handler)
    os.chmod(config.SOCKET, 0o600)
    (config.RUN / "daemon.pid").write_text(str(os.getpid()))
    signal.signal(signal.SIGTERM, lambda *a: d._exit())
    threading.Thread(target=d.idle_watch, daemon=True).start()
    log.info("localgen daemon %d listening on %s", os.getpid(), config.SOCKET)
    try:
        srv.serve_forever()
    finally:
        d._exit()


if __name__ == "__main__":
    main()
