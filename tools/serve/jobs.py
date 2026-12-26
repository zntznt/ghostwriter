"""Build and validate jobs, one at a time in queue order on the build worker; finished
builds remembered by their settings. Observe jobs each run on their own thread."""
import queue
import threading
import uuid

from tools import core, observe
from tools.serve.worker import BuildWorker, Cancelled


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

    def observe(self, host: str, port: int, password: str, seconds: float = 30, area=None, suggest: int = 0,
                target: str = "actual", belt: str = "turbo-transport-belt", research: str = "auto") -> str:
        """Watch the game at host:port for `seconds` on a thread of its own; cancel closes its connection."""
        def number(v):
            return isinstance(v, (int, float)) and not isinstance(v, bool)

        if not number(seconds) or not seconds > 0:
            raise ValueError("seconds is a number above 0")
        if isinstance(suggest, bool) or not isinstance(suggest, int) or suggest < 0:
            raise ValueError("suggest is a whole number from 0")
        if not all(isinstance(v, str) for v in (target, belt, research)):
            raise ValueError("target, belt and research are text")
        research = observe.suggest_research(target, belt, research)
        if area is not None and not (isinstance(area, list) and len(area) == 4 and all(map(number, area))):
            raise ValueError("area is [x1, y1, x2, y2]")
        id = self._add("observe", None, None, state="running")
        with self._lock:
            job = self._jobs[id]
            job["thread"] = threading.Thread(
                target=self._observe, name="ghostwriter-observe", daemon=True,
                args=(job, host, port, password),
                kwargs=dict(seconds=seconds, area=area, suggest=suggest, target=target, belt=belt, research=research))
            job["thread"].start()
        return id

    def _observe(self, job, *args, **kwargs):
        def opened(rcon):
            with self._lock:
                job["rcon"] = rcon
                if job["state"] != "running":  # cancelled while connecting
                    rcon.close()

        try:
            result, error = observe.observe_target(*args, opened=opened, **kwargs), None
        except Exception as e:  # ObserveError's plain words; anything else (a stuck game, a NotRun) by its text
            result, error = None, str(e)
        with self._lock:
            job["rcon"] = None
            if job["state"] == "running":  # else cancel() closed the connection and set the state
                job["state"], job["result"], job["error"] = ("done", result, None) if error is None else ("failed", None, error)

    def get(self, id: str) -> dict:
        with self._lock:
            job = self._jobs[id]
            return {"id": id, "kind": job["kind"], "state": job["state"], "phase": job["phase"],
                    "result": _public(job["result"]), "error": job["error"]}

    def cancel(self, id: str) -> dict:
        with self._lock:
            job = self._jobs[id]
            if job["state"] in ("queued", "running"):
                if job["kind"] == "observe":
                    # shortcut: a reply already on its way finishes before the thread sees the closed socket;
                    # shut the socket down first if a stuck game must stop the thread at once.
                    if job["rcon"] is not None:
                        job["rcon"].close()
                elif job["state"] == "running":
                    self._worker.kill()
                job["state"] = "cancelled"
        return self.get(id)

    def close(self) -> None:
        with self._lock:
            ids = [id for id, job in self._jobs.items() if job["thread"] and job["state"] == "running"]
            threads = [self._jobs[id]["thread"] for id in ids]
            for job in self._jobs.values():
                if job["state"] == "queued":
                    job["state"] = "cancelled"
        for id in ids:
            self.cancel(id)
        self._queue.put(None)
        self._worker.kill()
        self._thread.join(10)
        for thread in threads:
            thread.join(10)

    def _add(self, kind, task, key, state="queued", result=None) -> str:
        id = uuid.uuid4().hex
        job = {"kind": kind, "state": state, "phase": None, "result": result, "error": None, "task": task, "key": key,
               "rcon": None, "thread": None}  # an observe job's connection and thread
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
            except Exception as e:  # JobFailed, or anything else: this thread runs every later job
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
