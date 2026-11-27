"""Build and validate jobs, one at a time in queue order on the build worker; finished
builds remembered by their settings."""
import queue
import threading
import uuid

from tools import core
from tools.serve.worker import BuildWorker, Cancelled, JobFailed


def _public(result):
    return None if result is None else {k: v for k, v in result.items() if not k.startswith("_")}


class Jobs:
    def __init__(self, worker=None):
        self._worker = worker or BuildWorker()
        self._lock = threading.Lock()
        self._jobs = {}  # id -> job, with its task and remembered key
        self._remembered = {}  # build_key -> result
        self._queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def build(self, name: str, params: dict, validate: bool = False) -> str:
        key = core.build_key(name, params)
        with self._lock:
            known = self._remembered.get(key)
        # A remembered build that wasn't validated is built again when asked to validate.
        if known is not None and (not validate or known["check"] is not None):
            return self._add("build", None, None, state="done", result={**known, "remembered": True})
        return self._add("build", {"op": "build", "name": name, "params": params, "validate": validate}, key)

    def validate(self, job: str | None = None, entry: str | None = None) -> str:
        if (job is None) == (entry is None):
            raise ValueError("validate takes a job or a library entry")
        if entry is not None:
            core.entry_path(entry)  # refused here, before anything reads it
            return self._add("validate", {"op": "validate", "entry": entry}, None)
        with self._lock:
            source = self._jobs[job]
            if source["kind"] != "build" or source["state"] != "done":
                raise ValueError(f"job {job} is not a finished build")
            items = source["result"]["_items"]
        return self._add("validate", {"op": "validate", "items": items}, None)

    def get(self, id: str) -> dict:
        with self._lock:
            job = self._jobs[id]
            return {"id": id, "kind": job["kind"], "state": job["state"], "phase": job["phase"],
                    "result": _public(job["result"]), "error": job["error"]}

    def cancel(self, id: str) -> dict:
        with self._lock:
            job = self._jobs[id]
            if job["state"] in ("queued", "running"):
                if job["state"] == "running":
                    self._worker.kill()
                job["state"] = "cancelled"
        return self.get(id)

    def close(self) -> None:
        with self._lock:
            for job in self._jobs.values():
                if job["state"] == "queued":
                    job["state"] = "cancelled"
        self._queue.put(None)
        self._worker.kill()
        self._thread.join(10)

    def _add(self, kind, task, key, state="queued", result=None) -> str:
        id = uuid.uuid4().hex
        job = {"kind": kind, "state": state, "phase": None, "result": result, "error": None, "task": task, "key": key}
        with self._lock:
            self._jobs[id] = job
        if state == "queued":
            self._queue.put(job)
        return id

    def _run(self):
        while (job := self._queue.get()) is not None:
            with self._lock:
                if job["state"] != "queued":  # cancelled while queued
                    continue
                job["state"] = "running"

            def phase(name, job=job):
                with self._lock:
                    job["phase"] = name

            try:
                result = self._worker.call(job["task"], phase)
            except Cancelled:
                continue  # cancel() already set the state
            except JobFailed as e:
                with self._lock:
                    if job["state"] == "running":
                        job["state"], job["error"] = "failed", str(e)
                continue
            with self._lock:
                # shortcut: a cancel just before the worker started the task lets it run to the end, unused;
                # make the start and the kill one step if that wait matters.
                if job["state"] != "running":
                    continue
                if job["kind"] == "build":
                    result = {**result, "remembered": False}
                    self._remembered[job["key"]] = result
                job["state"], job["result"] = "done", result
