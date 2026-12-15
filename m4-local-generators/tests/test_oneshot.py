"""One-shot API tests (/v1/oneshot/*, /v1/unload, /v1/health) with every engine stubbed: no model is loaded, no
library is opened, nothing is written. Run from the repo root:

    .venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import base64
import io
import json
import logging
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import numpy as np
import soundfile as sf

from localgen import config
from localgen.jobs import Job, Jobs
from localgen.oneshot import OneShots, prepare_reference
from localgen.remote_api import RemoteAPI

SECRET = "SECRET-CONTENT-7f3a"  # planted in every prompt / caption / text / brief; must never reach a log line
KEY = "k" * 32


def wav_bytes(seconds: float = 1.0, sr: int = 24000, amp: float = 0.3, channels: int = 1) -> bytes:
    t = np.arange(int(seconds * sr)) / sr
    x = (amp * np.sin(2 * np.pi * 220 * t)).astype("float32")
    if channels == 2:
        x = np.stack([x, x], axis=1)
    buf = io.BytesIO()
    sf.write(buf, x, sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


class ForbiddenStore:
    """Any library access fails the test."""

    def __getattr__(self, name):
        raise AssertionError(f"one-shot path touched the library (store.{name})")


class FakeEngine:
    def __init__(self, name: str):
        self.name = name
        self.running = False
        self.busy = 0
        self.calls: list[tuple[str, dict]] = []
        self.fail: Exception | None = None
        self.delay = 0.0
        self.takes = None
        self.cancelled = threading.Event()

    def cancel(self):
        self.cancelled.set()

    def call(self, op, params, on_event=None):
        self.calls.append((op, params))
        if on_event:
            on_event({"event": "progress", "stage": "sampling", "step": 0, "total": params.get("count", 1),
                      "detail": "take 1/1 step 1/8", "prompt_echo": params.get("prompt")})
        end = time.time() + self.delay
        while time.time() < end:
            if self.cancelled.is_set():
                from localgen.engines import Cancelled
                raise Cancelled("cancelled")
            time.sleep(0.01)
        if self.fail:
            raise self.fail
        takes = self.takes or [{"wav_b64": base64.b64encode(wav_bytes(0.5)).decode(), "raw_b64": "",
                                "seed": params.get("seed"), "seconds": 0.5, "lufs": -16.0, "true_peak_db": -1.0,
                                "reject": []} for _ in range(int(params.get("count", 1)))]
        return {"takes": takes, "sample_rate": 44100}


class FakeResidency:
    def __init__(self, engines):
        self.engines = engines

    @contextmanager
    def use(self, name):
        e = self.engines[name]
        e.busy += 1
        e.running = True
        try:
            yield e
        finally:
            e.busy -= 1

    def unload(self, names=None):
        out = []
        for n, e in self.engines.items():
            if (names is None or n in names) and e.running and e.busy == 0:
                e.running = False
                out.append(n)
        return out

    def status(self):
        return {"system_free_percent": 50,
                "engines": {n: {"running": e.running, "busy": e.busy > 0, "est_gb": 1.0, "idle_s": None,
                                "loaded": {"dit": ["sm-sfx"]} if e.running else None}
                            for n, e in self.engines.items()}}


class FakeSound:
    def __init__(self, residency):
        self.residency = residency
        self.store = ForbiddenStore()
        self.available = True

    def models(self, params=None):
        a = self.available
        return {"sa3-small": {"available": a}, "sa3-medium": {"available": a}, "moss-soundeffect": {"available": a},
                "moss-voicegenerator": {"available": a}, "moss-tts-v1.5": {"available": a}}


class FakeImage:
    def __init__(self, jobs):
        self.jobs = jobs
        self.store = ForbiddenStore()
        self.last_params = None

    def models(self, params=None):
        return {n: {"available": True} for n in config.IMAGE_MODELS}

    def oneshot(self, params, prompt_only=False):
        self.last_params = params

        def run(job: Job):
            job.update(stage="sampling", step=3, total=8)
            return {"data": b"\x89PNG-fake", "format": "png", "seed": params["seed"], "model": params["model"],
                    "prompt": "revised " + (params.get("prompt") or "")}

        return self.jobs.submit("api.generate-image", "gen", run, {"model": params["model"]}, ephemeral=True)


class FakeDaemon:
    def __init__(self):
        self.engines = {n: FakeEngine(n) for n in ("director", "qwen-image", "moss-sfx", "moss-voice", "sa3")}
        self.residency = FakeResidency(self.engines)
        self.jobs = Jobs()
        self.sound = FakeSound(self.residency)
        self.image = FakeImage(self.jobs)
        self.started = time.time()
        self.last_request = time.time()


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(self.format(record))  # includes formatted exc_info tracebacks


class OneShotAPITest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        key_file = Path(self.tmp.name) / "key"
        key_file.write_text(KEY + "\n")
        self.d = FakeDaemon()
        self.port = free_port()
        self.patches = [mock.patch.object(config, "image_model_file", lambda name: "/fake/model.gguf"),
                        mock.patch.object(config, "snapshot", lambda repo: Path("/fake"))]
        for p in self.patches:
            p.start()
        self.api = RemoteAPI(self.d, "127.0.0.1", self.port, "10.77.0.0/24", key_file, 6)
        self.api.oneshot.ttl = 30
        self.api.start()
        self.logs = LogCapture()
        self.logs.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
        root = logging.getLogger("localgen")
        root.addHandler(self.logs)
        self._level = root.level
        root.setLevel(logging.DEBUG)

    def tearDown(self):
        root = logging.getLogger("localgen")
        root.removeHandler(self.logs)
        root.setLevel(self._level)
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    # ------------------------------------------------------------ http helpers

    def req(self, method, path, body=None, raw=False):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method,
                                   headers={"Authorization": f"Bearer {KEY}",
                                            **({"Content-Type": "application/json"} if data else {})})
        try:
            with urllib.request.urlopen(r, timeout=30) as resp:
                payload = resp.read()
                return resp.status, (payload if raw else json.loads(payload)), dict(resp.headers)
        except urllib.error.HTTPError as e:
            payload = e.read()
            try:
                return e.code, json.loads(payload), dict(e.headers)
            except ValueError:
                return e.code, payload, dict(e.headers)

    def wait_done(self, job_id):
        code, v, _ = self.req("GET", f"/v1/oneshot/jobs/{job_id}?wait=20")
        self.assertEqual(code, 200)
        return v

    def assert_no_secret_logged(self):
        for line in self.logs.lines:
            self.assertNotIn(SECRET, line)
            self.assertNotIn("UklGR", line)  # base64 of a RIFF/WAV header: no audio in the logs either

    # ------------------------------------------------------------ sound

    def test_sound_roundtrip_fetch_once(self):
        code, v, _ = self.req("POST", "/v1/oneshot/sound",
                              {"kind": "ambience", "caption": f"rain {SECRET}", "seconds": 10, "count": 2, "seed": 7})
        self.assertEqual(code, 202, v)
        self.assertIn(v["status"], ("queued", "running", "done"))
        v = self.wait_done(v["job_id"])
        self.assertEqual(v["status"], "done")
        self.assertEqual(v["model"], "sa3-medium")  # ambience default
        res = v["result"]
        self.assertEqual(res["count"], 2)
        self.assertTrue(res["loop"])
        self.assertEqual(res["items"][0]["content_type"], "audio/wav")
        self.assertNotIn("prompt_echo", json.dumps(v))
        op, params = self.d.engines["sa3"].calls[-1]
        self.assertEqual((op, params["kind"], params["variant"], params["count"]), ("generate", "ambience", "medium", 2))
        code, data, hdr = self.req("GET", f"/v1/oneshot/jobs/{v['job_id']}/result?index=0", raw=True)
        self.assertEqual(code, 200)
        self.assertEqual(data[:4], b"RIFF")
        self.assertEqual(hdr["X-Loop"], "true")
        self.assertEqual(hdr["X-Remaining"], "1")
        self.assertNotIn("X-Prompt", hdr)
        code, body, _ = self.req("GET", f"/v1/oneshot/jobs/{v['job_id']}/result?index=0")
        self.assertEqual(code, 410)
        code, _, _ = self.req("GET", f"/v1/oneshot/jobs/{v['job_id']}/result?index=1", raw=True)
        self.assertEqual(code, 200)
        code, _, _ = self.req("GET", f"/v1/oneshot/jobs/{v['job_id']}")  # all fetched -> dropped
        self.assertEqual(code, 404)
        self.assert_no_secret_logged()

    def test_sound_validation(self):
        for body, code in [({"kind": "sfx"}, 400), ({"kind": "speech", "caption": "x"}, 400),
                           ({"caption": "x", "model": "moss"}, 400), ({"caption": "x", "seconds": 999}, 400),
                           ({"caption": "x", "count": 9}, 400), ({"caption": "x", "seed": "1"}, 400),
                           ({"caption": "x", "count": 1.5}, 400)]:
            c, v, _ = self.req("POST", "/v1/oneshot/sound", body)
            self.assertEqual(c, code, (body, v))
        self.d.sound.available = False
        c, v, _ = self.req("POST", "/v1/oneshot/sound", {"caption": "x"})
        self.assertEqual(c, 503)

    def test_failure_logs_no_content(self):
        self.d.engines["sa3"].fail = RuntimeError(f"worker choked on {SECRET}")
        code, v, _ = self.req("POST", "/v1/oneshot/sound", {"caption": f"boom {SECRET}"})
        self.assertEqual(code, 202)
        v = self.wait_done(v["job_id"])
        self.assertEqual(v["status"], "failed")
        self.assertEqual(v["error_type"], "RuntimeError")
        self.assert_no_secret_logged()
        self.assertTrue(any(v["job_id"] in line and "RuntimeError" in line for line in self.logs.lines))

    def test_unexpected_handler_error_logs_type_only(self):
        with mock.patch.object(OneShots, "submit_sound", side_effect=ValueError(f"bad {SECRET}")):
            code, v, _ = self.req("POST", "/v1/oneshot/sound", {"caption": f"x {SECRET}"})
        self.assertEqual(code, 500)
        self.assert_no_secret_logged()
        self.assertTrue(any("ValueError" in line for line in self.logs.lines))

    def test_cancel_and_delete(self):
        self.d.engines["sa3"].delay = 5
        code, v, _ = self.req("POST", "/v1/oneshot/sound", {"caption": "slow"})
        jid = v["job_id"]
        time.sleep(0.2)
        code, v, _ = self.req("POST", f"/v1/oneshot/jobs/{jid}/cancel")
        self.assertEqual(code, 200)
        v = self.wait_done(jid)
        self.assertEqual(v["status"], "cancelled")
        code, v, _ = self.req("GET", f"/v1/oneshot/jobs/{jid}/result")
        self.assertEqual(code, 409)
        code, v, _ = self.req("DELETE", f"/v1/oneshot/jobs/{jid}")
        self.assertEqual((code, v.get("deleted")), (200, True))
        code, _, _ = self.req("GET", f"/v1/oneshot/jobs/{jid}")
        self.assertEqual(code, 404)

    def test_timeout_and_ttl_sweep(self):
        self.d.engines["sa3"].delay = 5
        code, v, _ = self.req("POST", "/v1/oneshot/sound", {"caption": "slow", "timeout": 10})
        jid = v["job_id"]
        time.sleep(0.2)
        self.api.oneshot.sweep(now=time.time() + 11)  # past the deadline -> cancelled
        v = self.wait_done(jid)
        self.assertEqual(v["status"], "cancelled")
        self.assertEqual(v["error_type"], "Timeout")
        self.api.oneshot.sweep(now=time.time() + 31)  # past the TTL -> dropped
        code, _, _ = self.req("GET", f"/v1/oneshot/jobs/{jid}")
        self.assertEqual(code, 404)

    def test_capacity_limits(self):
        self.api.oneshot.max_active = 1
        self.d.engines["sa3"].delay = 2
        c1, v1, _ = self.req("POST", "/v1/oneshot/sound", {"caption": "a"})
        c2, v2, h2 = self.req("POST", "/v1/oneshot/sound", {"caption": "b"})
        self.assertEqual((c1, c2), (202, 429))
        self.assertIn("Retry-After", h2)
        self.req("DELETE", f"/v1/oneshot/jobs/{v1['job_id']}")
        self.d.engines["sa3"].delay = 0
        self.api.oneshot.max_active = 8
        self.api.oneshot.max_held = 10  # bytes
        c, v, _ = self.req("POST", "/v1/oneshot/sound", {"caption": "c"})
        self.wait_done(v["job_id"])
        c, v, _ = self.req("POST", "/v1/oneshot/sound", {"caption": "d"})
        self.assertEqual(c, 503)

    def test_sound_mp3_conversion(self):
        code, v, _ = self.req("POST", "/v1/oneshot/sound", {"caption": "x"})
        v = self.wait_done(v["job_id"])
        with mock.patch("localgen.remote_api.convert_audio", return_value=b"ID3fake") as conv:
            code, data, hdr = self.req("GET", f"/v1/oneshot/jobs/{v['job_id']}/result?format=mp3", raw=True)
        self.assertEqual((code, data, hdr["Content-Type"]), (200, b"ID3fake", "audio/mpeg"))
        conv.assert_called_once()

    # ------------------------------------------------------------ voice

    def test_voice_design(self):
        code, v, _ = self.req("POST", "/v1/oneshot/voice",
                              {"model": "moss-voicegen", "voice_brief": f"old sailor {SECRET}",
                               "text": f"Ahoy {SECRET}", "instruction": "gruff"})
        self.assertEqual(code, 202, v)
        v = self.wait_done(v["job_id"])
        self.assertEqual(v["status"], "done")
        op, p = self.d.engines["moss-voice"].calls[-1]
        self.assertEqual((p["engine"], p["kind"], p["whisper"]), ("voicegen", "voice", True))
        self.assertTrue(p["instruction"].endswith("gruff."))
        self.assertNotIn("reference_b64", p)
        self.assert_no_secret_logged()

    def test_voice_tts_with_uploaded_reference(self):
        clip = base64.b64encode(wav_bytes(3.0, sr=44100, channels=2)).decode()
        code, v, _ = self.req("POST", "/v1/oneshot/voice",
                              {"model": "moss-tts", "text": f"Hello {SECRET}", "reference_audio": clip,
                               "kind": "line", "count": 2})
        self.assertEqual(code, 202, v)
        v = self.wait_done(v["job_id"])
        self.assertEqual(v["status"], "done", v)
        self.assertEqual(v["result"]["count"], 2)
        self.assertAlmostEqual(v["result"]["reference_seconds"], 3.0, places=2)
        op, p = self.d.engines["moss-voice"].calls[-1]
        self.assertEqual(p["engine"], "tts")
        ref = sf.info(io.BytesIO(base64.b64decode(p["reference_b64"])))
        self.assertEqual(ref.channels, 1)
        self.assert_no_secret_logged()

    def test_voice_validation(self):
        good = base64.b64encode(wav_bytes(1.0)).decode()
        silent = base64.b64encode(wav_bytes(1.0, amp=0.0)).decode()
        short = base64.b64encode(wav_bytes(0.1)).decode()
        cases = [({"text": "x"}, 400),
                 ({"model": "moss-voicegen", "text": "x"}, 400),  # no voice_brief
                 ({"model": "moss-tts", "text": "x"}, 400),  # no reference
                 ({"model": "moss-tts", "text": "x", "reference_audio": "!!notb64"}, 400),
                 ({"model": "moss-tts", "text": "x", "reference_audio": silent}, 400),
                 ({"model": "moss-tts", "text": "x", "reference_audio": short}, 400),
                 ({"model": "moss-tts", "text": "x", "reference_audio": good, "kind": "voice"}, 400),
                 ({"model": "moss-tts", "text": "x", "reference_audio": good, "voice_brief": "y"}, 400),
                 ({"model": "moss-voicegen", "voice_brief": "y", "text": "x", "reference_audio": good}, 400),
                 ({"model": "moss-voicegen", "voice_brief": "y"}, 400)]  # no text
        for body, want in cases:
            c, v, _ = self.req("POST", "/v1/oneshot/voice", body)
            self.assertEqual(c, want, (list(body), v))

    def test_reference_garbage_falls_back_and_fails_cleanly(self):
        from localgen.oneshot import OneShotError

        with self.assertRaises(OneShotError) as cm:
            prepare_reference(b"this is not audio " + SECRET.encode())
        self.assertEqual(cm.exception.code, 400)
        self.assertNotIn(SECRET, cm.exception.msg)

    # ------------------------------------------------------------ image

    def test_image_roundtrip(self):
        code, v, _ = self.req("POST", "/v1/oneshot/image",
                              {"prompt": f"a cat {SECRET}", "model": "turbo", "width": 512, "height": 512})
        self.assertEqual(code, 202, v)
        v = self.wait_done(v["job_id"])
        self.assertEqual(v["status"], "done")
        self.assertEqual(v["result"]["revised_prompt"], f"revised a cat {SECRET}")  # to the caller only
        self.assertEqual(v["progress"]["step"], 3)
        self.assertIn("seed", self.d.image.last_params)
        code, data, hdr = self.req("GET", f"/v1/oneshot/jobs/{v['job_id']}/result", raw=True)
        self.assertEqual((code, data, hdr["Content-Type"]), (200, b"\x89PNG-fake", "image/png"))
        self.assertEqual(hdr["X-Model"], "turbo")
        self.assert_no_secret_logged()

    def test_image_refuses_library_access(self):
        for body in ({"prompt": "x", "project": "hero"}, {"prompt": "x", "references": ["a@1"]},
                     {"prompt": "x", "model": "nope"}, {"prompt": "x", "width": 512},
                     {"prompt": "x", "bogus": 1}):
            c, v, _ = self.req("POST", "/v1/oneshot/image", body)
            self.assertEqual(c, 400, (body, v))

    # ------------------------------------------------------------ health / unload / old routes

    def test_health_fields(self):
        code, v, _ = self.req("GET", "/v1/health")
        self.assertEqual(code, 200)
        for k in ("ok", "busy", "queue_length", "lanes", "loaded", "engines", "models", "remote"):
            self.assertIn(k, v)  # existing fields unchanged
        self.assertEqual(set(v["models"]["sound"]), {"ambience", "sfx", "ui"})
        self.assertEqual(v["models"]["sa3"], {"sa3-small": True, "sa3-medium": True})
        self.assertEqual(v["models"]["voice"], {"moss-voicegen": True, "moss-tts": True})
        self.assertIn("busy", v["lanes"]["gen"])
        self.assertIn("queue_length", v["lanes"]["gen"])
        self.assertIn("loaded", v["engines"]["sa3"])
        g = v["generators"]
        for name in ("image/qwen-image-turbo", "sound/sa3-small", "sound/sa3-medium", "voice/moss-voicegen",
                     "voice/moss-tts"):
            self.assertTrue(g[name]["available"], name)
            self.assertIn("loaded", g[name])
            self.assertIn("busy", g[name])
        self.assertIn("accepting", v["oneshot"])

    def test_health_reports_busy_lane(self):
        self.d.engines["sa3"].delay = 2
        code, j, _ = self.req("POST", "/v1/oneshot/sound", {"caption": "x"})
        time.sleep(0.3)
        code, v, _ = self.req("GET", "/v1/health")
        self.assertTrue(v["lanes"]["gen"]["busy"])
        self.assertTrue(v["lanes"]["gen"]["running"]["oneshot"])
        self.assertTrue(v["generators"]["sound/sa3-small"]["busy"])
        self.assertTrue(v["generators"]["sound/sa3-small"]["loaded"])
        self.req("DELETE", f"/v1/oneshot/jobs/{j['job_id']}")

    def test_unload(self):
        self.d.engines["sa3"].running = True
        self.d.engines["director"].running = True
        code, v, _ = self.req("POST", "/v1/unload", {"engines": ["sa3"]})
        self.assertEqual((code, v["unloaded"]), (200, ["sa3"]))
        self.assertIn("director", v["loaded"])
        code, v, _ = self.req("POST", "/v1/unload", {"engines": ["nope"]})
        self.assertEqual(code, 400)
        code, v, _ = self.req("POST", "/v1/unload")
        self.assertEqual(v["unloaded"], ["director"])

    def test_auth_still_required(self):
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}/v1/oneshot/jobs",
                                   headers={"Authorization": "Bearer wrong-key-wrong-key"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(r, timeout=10)
        self.assertEqual(cm.exception.code, 401)

    def test_small_body_limit_kept_for_library_routes(self):
        code, v, _ = self.req("POST", "/v1/sound", {"caption": "x" * 70000})
        self.assertEqual(code, 413)


if __name__ == "__main__":
    unittest.main()
