"""Model engines owned by the daemon, and the residency manager that keeps them under the memory budget.

An engine is either a worker subprocess (a Python script in workers/ running inside the model family's own env,
speaking JSON lines over stdin/stdout) or the director (a llama-server process). Stopping an engine kills its process,
which is the only reliable way to hand MPS / Metal memory back to the system.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from . import config

log = logging.getLogger("localgen.engines")


class EngineError(RuntimeError):
    pass


class Cancelled(RuntimeError):
    pass


class Engine:
    name = "engine"

    def __init__(self, gb: float):
        self.gb = gb
        self.busy = 0
        self.last_used = 0.0
        self.started_at = 0.0
        self._start_lock = threading.Lock()

    def ensure(self) -> None:
        with self._start_lock:
            if not self.running:
                self.start()

    @property
    def running(self) -> bool:  # pragma: no cover - overridden
        return False

    def start(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def stop(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def info(self) -> dict:
        return {"running": self.running, "busy": self.busy > 0, "est_gb": self.gb,
                "idle_s": round(time.time() - self.last_used) if self.running and self.last_used else None}


class WorkerEngine(Engine):
    """A long-lived worker process. One request at a time; cancel() may be called from another thread."""

    def __init__(self, name: str, python_key: str, script: str, gb: float, env: dict | None = None):
        super().__init__(gb)
        self.name = name
        self.python_key = python_key
        self.script = script
        self.env = env or {}
        self.proc: subprocess.Popen | None = None
        self._call_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._next_id = 0
        self.loaded: dict = {}

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        if self.running:
            return
        python = config.get(self.python_key)
        if not Path(python).exists():
            raise EngineError(f"{self.name}: interpreter not found: {python} (set LOCALGEN_{self.python_key.upper()})")
        config.LOGS.mkdir(parents=True, exist_ok=True)
        logf = open(config.LOGS / f"worker-{self.name}.log", "ab", buffering=0)
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "TOKENIZERS_PARALLELISM": "false",
               "PYTORCH_ENABLE_MPS_FALLBACK": "1", **self.env}
        env.pop("PYTHONPATH", None)
        env.pop("VIRTUAL_ENV", None)
        log.info("starting worker %s: %s %s", self.name, python, self.script)
        self.proc = subprocess.Popen([python, "-u", str(config.WORKERS / self.script)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=logf, cwd=str(config.WORKERS), env=env,
                                     start_new_session=True)
        self.started_at = time.time()
        self.loaded = {}
        hello = self._read_line(timeout=120)
        if not hello or hello.get("event") != "ready":
            self.stop()
            raise EngineError(f"{self.name}: worker failed to start (see {config.LOGS}/worker-{self.name}.log)")

    def stop(self) -> None:
        p, self.proc = self.proc, None
        self.loaded = {}
        if p and p.poll() is None:
            log.info("stopping worker %s", self.name)
            try:
                p.stdin.close()
            except Exception:
                pass
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.terminate()
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()

    def _read_line(self, timeout: float | None = None) -> dict | None:
        assert self.proc and self.proc.stdout
        line = self.proc.stdout.readline()
        if not line:
            return None
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            log.warning("%s: non-JSON stdout line: %r", self.name, line[:200])
            return {"event": "noise"}

    def _write(self, obj: dict) -> None:
        with self._write_lock:
            if not self.running:
                raise EngineError(f"{self.name}: worker not running")
            self.proc.stdin.write((json.dumps(obj) + "\n").encode())
            self.proc.stdin.flush()

    def call(self, op: str, params: dict | None = None, on_event: Callable[[dict], None] | None = None) -> dict:
        with self._call_lock:
            self.ensure()
            self._next_id += 1
            rid = self._next_id
            self._write({"id": rid, "op": op, **(params or {})})
            while True:
                msg = self._read_line()
                if msg is None:
                    code = self.proc.poll() if self.proc else None
                    self.stop()
                    raise EngineError(f"{self.name}: worker exited (code {code}); see "
                                      f"{config.LOGS}/worker-{self.name}.log")
                if msg.get("event"):
                    if msg["event"] == "loaded":
                        self.loaded = msg.get("loaded", {})
                    elif on_event:
                        try:
                            on_event(msg)
                        except Exception:  # never let a progress callback kill the call
                            log.exception("progress callback failed")
                    continue
                if msg.get("id") != rid:
                    continue
                if msg.get("ok"):
                    return msg.get("result") or {}
                if msg.get("cancelled"):
                    raise Cancelled(msg.get("error") or "cancelled")
                raise EngineError(msg.get("error") or "worker error")

    def cancel(self) -> None:
        try:
            self._write({"op": "cancel"})
        except Exception:
            pass

    def info(self) -> dict:
        return {**super().info(), "loaded": self.loaded or None}


_libc = None


def sysctl_int(name: str) -> int | None:
    global _libc
    try:
        if _libc is None:
            _libc = ctypes.CDLL(None)
        val = ctypes.c_int64(0)  # int32 sysctls fill the low half (little-endian)
        size = ctypes.c_size_t(ctypes.sizeof(val))
        if _libc.sysctlbyname(name.encode(), ctypes.byref(val), ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
            return None
        return val.value
    except Exception:
        return None


def free_percent() -> int | None:
    """What macOS considers available (free + reclaimable), as a percentage of RAM; None if unknown."""
    return sysctl_int("kern.memorystatus_level")


def free_gb() -> float | None:
    pct, total = free_percent(), sysctl_int("hw.memsize")
    return total * pct / 100 / 2**30 if pct is not None and total else None


class Residency:
    """Keeps resident engines under the memory budget (LRU eviction of idle engines), keeps exclusive engines apart,
    unloads idle ones, and kills the largest engine if the system is about to run out of memory."""

    def __init__(self, engines: dict[str, Engine]):
        self.engines = engines
        self._cv = threading.Condition()
        threading.Thread(target=self._reaper, name="idle-reaper", daemon=True).start()
        threading.Thread(target=self._guard, name="memory-guard", daemon=True).start()

    def used_gb(self, exclude: str | None = None) -> float:
        return sum(e.gb for n, e in self.engines.items() if e.running and n != exclude)

    @staticmethod
    def rivals(name: str) -> set[str]:
        ex = {s.strip() for s in str(config.get("exclusive_engines") or "").split(",") if s.strip()}
        return ex - {name} if name in ex else set()

    @contextmanager
    def use(self, name: str):
        eng = self.engines[name]
        with self._cv:
            eng.busy += 1  # mark first so a concurrent acquire can't evict us
            try:
                if not eng.running:
                    self._make_room(name)
            except BaseException:
                eng.busy -= 1
                raise
        try:
            eng.ensure()
            eng.last_used = time.time()
            yield eng
        finally:
            with self._cv:
                eng.busy -= 1
                eng.last_used = time.time()
                self._cv.notify_all()

    def _make_room(self, name: str) -> None:
        """Called with self._cv held. Returns once `name` can start; waits (up to an hour) for busy engines."""
        budget = float(config.get("memory_budget_gb"))
        headroom = float(config.get("memory_headroom_gb"))
        need = self.engines[name].gb
        rivals = self.rivals(name)
        deadline = time.time() + 3600
        while True:
            others = [e for n, e in self.engines.items() if n != name and e.running]
            idle = [e for e in others if e.busy == 0]
            rival_up = [e for e in others if e.name in rivals]
            free = free_gb()
            over = self.used_gb(exclude=name) + need > budget
            short = free is not None and free < need + headroom
            if not rival_up and not over and not short:
                return
            victim, why = None, ""
            if rival_up:
                idle_rivals = [e for e in rival_up if e.busy == 0]
                if idle_rivals:
                    victim, why = idle_rivals[0], "it never shares memory with"
            elif idle:
                victim = min(idle, key=lambda e: e.last_used)
                why = "over budget for" if over else f"only {free:.0f} GB free for"
            elif not others:  # short, but nothing of ours is resident: the memory is used elsewhere
                log.warning("only %.0f GB free to start %s (~%.0f GB + %.0f headroom) and no engine left to evict; "
                            "starting anyway", free, name, need, headroom)
                return
            if victim:
                log.info("evicting %s (%.0f GB): %s %s (%.0f GB)", victim.name, victim.gb, why, name, need)
                victim.stop()
                self._cv.wait(timeout=1)  # let the OS reclaim the pages before re-measuring
                continue
            if time.time() > deadline:
                raise EngineError(f"{name}: gave up after an hour waiting for "
                                  f"{', '.join(e.name for e in others if e.busy)} to finish and free memory")
            self._cv.wait(timeout=5)

    def unload(self, names: list[str] | None = None) -> list[str]:
        out = []
        with self._cv:
            for n, e in self.engines.items():
                if (names is None or n in names) and e.running and e.busy == 0:
                    e.stop()
                    out.append(n)
        return out

    def _reaper(self) -> None:
        while True:
            time.sleep(30)
            mins = float(config.get("idle_unload_minutes"))
            if mins <= 0:
                continue
            with self._cv:
                for e in self.engines.values():
                    if e.running and e.busy == 0 and time.time() - max(e.last_used, e.started_at) > mins * 60:
                        log.info("unloading idle engine %s", e.name)
                        e.stop()

    def _guard(self) -> None:
        """Last line of defence: an engine using far more than its estimate drove the Mac into a watchdog panic.
        Killing the biggest engine fails its job but keeps the machine up. Not under self._cv: it must act even
        while _make_room or a stop() holds the lock."""
        low_since = None
        while True:
            time.sleep(2)
            floor = float(config.get("memory_guard_free_percent"))
            pct = free_percent()
            if floor <= 0 or pct is None or pct >= floor:
                low_since = None
                continue
            low_since = low_since or time.time()
            running = [e for e in self.engines.values() if e.running]
            if not running or time.time() - low_since < 4:  # ignore a momentary dip
                continue
            victim = max(running, key=lambda e: e.gb)
            log.error("MEMORY GUARD: system free memory %d%% < %g%%; killing %s to avoid a kernel panic",
                      pct, floor, victim.name)
            proc = getattr(victim, "proc", None)
            try:  # SIGKILL, not stop(): a busy worker would take 20 s to notice; its caller sees EOF and cleans up
                if proc and proc.poll() is None:
                    proc.kill()
            except Exception:
                log.exception("memory guard: killing %s failed", victim.name)
            low_since = None

    def status(self) -> dict:
        return {"budget_gb": float(config.get("memory_budget_gb")), "resident_est_gb": self.used_gb(),
                "system_free_percent": free_percent(),
                "engines": {n: e.info() for n, e in self.engines.items()}}
