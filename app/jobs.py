"""Long-running background jobs with progress, published as `job` events."""
from __future__ import annotations

import logging
import threading
import time
import traceback
import uuid
from typing import Callable, Optional

from .events import BUS

_log = logging.getLogger(__name__)


class JobCancelled(Exception):
    pass


class Job:
    def __init__(self, kind: str, server_id: Optional[str] = None, install_id: Optional[str] = None,
                 cancellable: bool = False):
        self.id = "jb_" + uuid.uuid4().hex[:10]
        self.kind = kind
        self.server_id = server_id
        self.install_id = install_id
        self.install_ids: list[str] = []
        self.groups: list[dict] = []
        self.phases: list[str] = []
        self.state = "queued"
        self.progress: Optional[float] = None
        self.step = ""
        self.step_params: dict = {}
        self.message = ""
        self.eta_s: Optional[float] = None
        self.started = time.time()
        self.finished: Optional[float] = None
        self.error: Optional[str] = None
        self.error_key: Optional[str] = None
        self.result: Optional[dict] = None
        self.cancellable = cancellable
        self._cancel = threading.Event()
        self._last_pub = 0.0

    def to_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "server_id": self.server_id, "install_id": self.install_id,
                "state": self.state, "progress": self.progress, "step": self.step, "message": self.message,
                "install_ids": list(self.install_ids), "groups": [dict(g) for g in self.groups],
                "phases": list(self.phases),
                "params": self.step_params,
                "eta_s": self.eta_s, "started": self.started, "finished": self.finished, "error": self.error,
                "error_key": self.error_key, "result": self.result, "cancellable": self.cancellable}

    def publish(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_pub < 0.25:   # throttle progress spam
            return
        self._last_pub = now
        BUS.publish("job", self.to_dict(), self.server_id)

    def update(self, progress: Optional[float] = None, step: Optional[str] = None,
               message: Optional[str] = None, eta_s: Optional[float] = None, params=None) -> None:
        if progress is not None:
            self.progress = max(0.0, min(100.0, float(progress)))
        if step is not None:
            changed = step != self.step or (params or {}) != self.step_params
            self.step_params = dict(params or {})
            self.step = step
        else:
            changed = False
        if message is not None:
            self.message = message
        if eta_s is not None:
            self.eta_s = eta_s
        self.publish(force=changed)

    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def check_cancel(self) -> None:
        if self._cancel.is_set():
            raise JobCancelled()

    def wait(self, timeout: Optional[float] = None) -> bool:
        """Block until finished (for tests / chained flows)."""
        end = None if timeout is None else time.time() + timeout
        while self.finished is None:
            if end is not None and time.time() > end:
                return False
            time.sleep(0.05)
        return True


class JobFailed(Exception):
    """Raise inside a job function for an expected, user-explainable failure."""

    def __init__(self, message: str, key: Optional[str] = None, **params):
        super().__init__(message)
        self.key = key
        self.params = params


class JobRegistry:
    def __init__(self, keep: int = 200):
        self._lock = threading.Lock()
        self._jobs: dict[str, Job] = {}
        self._keep = keep
        self.history = None

    def create(self, kind: str, server_id: Optional[str] = None, install_id: Optional[str] = None,
               cancellable: bool = False) -> Job:
        job = Job(kind, server_id, install_id, cancellable)
        with self._lock:
            self._jobs[job.id] = job
            if len(self._jobs) > self._keep:
                done = [j for j in self._jobs.values() if j.finished]
                for j in sorted(done, key=lambda j: j.finished)[: len(self._jobs) - self._keep]:
                    self._jobs.pop(j.id, None)
        job.publish(force=True)
        return job

    def run(self, job: Job, fn: Callable[[Job], Optional[dict]], sync: bool = False) -> Job:
        def runner():
            job.state = "running"
            if self.history:
                self.history.record(job)
            job.publish(force=True)
            try:
                job.check_cancel()
                res = fn(job)
                job.result = res if isinstance(res, dict) else ({"value": res} if res is not None else None)
                job.state = "done"
                job.progress = 100.0 if job.progress is not None else None
            except JobCancelled:
                job.state = "cancelled"
            except JobFailed as e:
                job.state = "failed"
                job.error = str(e)
                job.error_key = e.key
                job.result = {"params": e.params} if e.params else job.result
            except Exception as e:  # unexpected
                job.state = "failed"
                job.error = f"{type(e).__name__}: {e}"
                _log.error("job %s (%s) crashed:\n%s", job.id, job.kind, traceback.format_exc())
            finally:
                for group in job.groups:
                    if group["state"] == "queued":
                        group["state"] = "skipped"
                job.finished = time.time()
                job.eta_s = None
                if self.history:
                    self.history.record(job)
                job.publish(force=True)

        if sync:
            runner()
        else:
            threading.Thread(target=runner, name=f"job-{job.kind}-{job.id}", daemon=True).start()
        return job

    def get(self, jid: str) -> Optional[Job]:
        with self._lock:
            return self._jobs.get(jid)

    def list(self, active_only: bool = False, server_id: Optional[str] = None) -> list[dict]:
        with self._lock:
            jobs = list(self._jobs.values())
        if active_only:
            jobs = [j for j in jobs if j.finished is None]
        if server_id:
            jobs = [j for j in jobs if j.server_id == server_id]
        return [j.to_dict() for j in sorted(jobs, key=lambda j: j.started)]

    def cancel(self, jid: str) -> bool:
        j = self.get(jid)
        if j and j.cancellable and j.finished is None:
            j._cancel.set()
            return True
        return False


JOBS = JobRegistry()
