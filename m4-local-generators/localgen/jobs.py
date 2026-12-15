"""Background jobs. Each lane runs its jobs one at a time in FIFO order: "gen" for image/sound generation, "director"
for LLM work (prompt writing, analysis), so a long render batch never blocks a quick analysis."""

from __future__ import annotations

import logging
import queue
import threading
import time
import traceback
import uuid
from typing import Callable

from .engines import Cancelled

log = logging.getLogger("localgen.jobs")

KEEP_FINISHED = 200


class Job:
    def __init__(self, kind: str, lane: str, fn: Callable[["Job"], dict], meta: dict | None = None,
                 ephemeral: bool = False):
        self.id = uuid.uuid4().hex[:10]
        self.ephemeral = ephemeral  # forgotten as soon as it finishes (no history, result only to the caller)
        self.kind = kind
        self.lane = lane
        self.fn = fn
        self.meta = meta or {}
        self.status = "queued"
        self.progress: dict = {}
        self.result: dict | None = None
        self.error: str | None = None
        self.created = time.time()
        self.started: float | None = None
        self.finished: float | None = None
        self.cancel_event = threading.Event()
        self.done_event = threading.Event()
        self.on_cancel: list[Callable[[], None]] = []

    def update(self, **kw) -> None:
        self.progress.update(kw)

    def check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise Cancelled("cancelled")

    def cancel(self) -> None:
        self.cancel_event.set()
        for cb in list(self.on_cancel):
            try:
                cb()
            except Exception:
                pass

    def to_dict(self, full: bool = True) -> dict:
        d = {"job_id": self.id, "kind": self.kind, "status": self.status, **self.meta}
        if self.progress:
            d["progress"] = self.progress
        el = (self.finished or time.time()) - (self.started or self.created)
        d["elapsed_s"] = round(el, 1) if self.started else 0
        if self.status == "queued":
            d["queued_s"] = round(time.time() - self.created, 1)
        if self.error:
            d["error"] = self.error
        if full and self.result is not None:
            d["result"] = self.result
        return d


class Jobs:
    def __init__(self, lanes: tuple[str, ...] = ("gen", "director")):
        self.jobs: dict[str, Job] = {}
        self.queues: dict[str, queue.Queue] = {}
        self.current: dict[str, Job | None] = {}
        self._lock = threading.Lock()
        for lane in lanes:
            self.queues[lane] = queue.Queue()
            self.current[lane] = None
            threading.Thread(target=self._run, args=(lane,), name=f"lane-{lane}", daemon=True).start()

    def submit(self, kind: str, lane: str, fn: Callable[[Job], dict], meta: dict | None = None,
               ephemeral: bool = False) -> Job:
        job = Job(kind, lane, fn, meta, ephemeral)
        with self._lock:
            self.jobs[job.id] = job
            done = [j for j in self.jobs.values() if j.done_event.is_set()]
            for j in sorted(done, key=lambda j: j.finished or 0)[:-KEEP_FINISHED]:
                self.jobs.pop(j.id, None)
        self.queues[lane].put(job)
        return job

    def _run(self, lane: str) -> None:
        q = self.queues[lane]
        while True:
            job: Job = q.get()
            if job.cancel_event.is_set():
                job.status, job.finished = "cancelled", time.time()
                job.done_event.set()
                self._forget(job)
                continue
            self.current[lane] = job
            job.status, job.started = "running", time.time()
            try:
                job.result = job.fn(job)
                job.status = "cancelled" if job.cancel_event.is_set() else "done"
            except Cancelled:
                job.status = "cancelled"
            except Exception as e:
                if job.ephemeral:  # API requests leave no content in the logs (errors can quote prompts)
                    log.error("job %s (%s) failed: %s", job.id, job.kind, type(e).__name__)
                else:
                    log.error("job %s (%s) failed: %s", job.id, job.kind, traceback.format_exc())
                job.status, job.error = "failed", f"{type(e).__name__}: {e}"
            finally:
                job.finished = time.time()
                self.current[lane] = None
                job.done_event.set()
                self._forget(job)

    def _forget(self, job: Job) -> None:
        if job.ephemeral:
            with self._lock:
                self.jobs.pop(job.id, None)

    def get(self, job_id: str) -> Job:
        j = self.jobs.get(job_id)
        if not j:
            raise KeyError(f"unknown job {job_id}")
        return j

    def wait(self, job_id: str, timeout: float) -> Job:
        j = self.get(job_id)
        j.done_event.wait(max(0.0, timeout))
        return j

    def list(self, active_only: bool = False) -> list[dict]:
        js = sorted(self.jobs.values(), key=lambda j: j.created, reverse=True)
        if active_only:
            js = [j for j in js if not j.done_event.is_set()]
        return [j.to_dict(full=False) for j in js[:50]]

    def active(self) -> int:
        return sum(1 for j in self.jobs.values() if not j.done_event.is_set())
