"""JSON-lines protocol shared by the worker scripts (stdlib only: it runs inside every model env).

Daemon -> worker (stdin):  {"id": n, "op": "...", ...params}   or   {"op": "cancel"}
Worker -> daemon (stdout): {"event": "ready"} once at start
                           {"id": n, "event": "progress", ...} any number of times
                           {"event": "loaded", "loaded": {...}} when the resident model set changes
                           {"id": n, "ok": true, "result": {...}}  |  {"id": n, "ok": false, "error": "..."}

stdout is the protocol channel, so sys.stdout is re-pointed at stderr (the worker log) before anything can print.

Media never touches the disk: inputs arrive and outputs leave as base64 in the messages (*_b64 fields), and the daemon
encrypts them into the library.
"""

from __future__ import annotations

import base64
import json
import queue
import sys
import threading
import traceback
from typing import Callable


class Cancelled(Exception):
    pass


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def unb64(s: str) -> bytes:
    return base64.b64decode(s)


class Channel:
    def __init__(self):
        self._out = sys.stdout
        sys.stdout = sys.stderr
        self._lock = threading.Lock()
        self.requests: queue.Queue = queue.Queue()
        self.cancel = threading.Event()
        self.rid: int | None = None
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self) -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("op") == "cancel":
                self.cancel.set()
            else:
                self.requests.put(msg)
        self.requests.put(None)  # stdin closed: the daemon wants us gone

    def send(self, obj: dict) -> None:
        with self._lock:
            self._out.write(json.dumps(obj, default=str) + "\n")
            self._out.flush()

    def progress(self, **kw) -> None:
        self.send({"id": self.rid, "event": "progress", **kw})

    def loaded(self, loaded: dict) -> None:
        self.send({"event": "loaded", "loaded": loaded})

    def check_cancel(self) -> None:
        if self.cancel.is_set():
            raise Cancelled("cancelled")


def serve(handlers: dict[str, Callable[[dict, Channel], dict]]) -> None:
    ch = Channel()
    ch.send({"event": "ready"})
    while True:
        msg = ch.requests.get()
        if msg is None:
            return
        ch.rid = msg.get("id")
        ch.cancel.clear()
        op = msg.get("op")
        try:
            if op not in handlers:
                raise ValueError(f"unknown op {op!r}")
            result = handlers[op](msg, ch)
            ch.send({"id": ch.rid, "ok": True, "result": result})
        except Cancelled as e:
            ch.send({"id": ch.rid, "ok": False, "cancelled": True, "error": str(e)})
        except Exception as e:
            traceback.print_exc()
            ch.send({"id": ch.rid, "ok": False, "error": f"{type(e).__name__}: {e}"})
