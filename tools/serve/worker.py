"""One long-lived build process (spawned, with its own memo), killed to cancel and restarted on the next call."""
import multiprocessing
import threading
from typing import Callable


class Cancelled(Exception):
    """kill() stopped the call."""


class JobFailed(Exception):
    """The task failed in the worker: the ValueError's text, or "worker crashed"."""


def _serve(conn):
    from tools import core

    while True:
        try:
            task = conn.recv()
        except EOFError:
            return
        try:
            if task["op"] == "build":
                result = core.run_build(task["name"], task["params"], task["validate"],
                                        lambda p: conn.send(("phase", p)))
            else:
                result = core.run_validate(task.get("items"), task.get("entry"))
        except ValueError as e:
            conn.send(("error", str(e)))
            continue
        # Anything else ends the process: the parent reports "worker crashed".
        conn.send(("done", result))


class BuildWorker:
    def __init__(self):
        self._ctx = multiprocessing.get_context("spawn")
        self._lock = threading.Lock()
        self._proc = self._conn = None
        self._killed = False

    def call(self, task: dict, phase: Callable[[str], None]) -> dict:
        with self._lock:
            if self._proc is None or not self._proc.is_alive():
                self._start()
            self._killed = False
            conn = self._conn
        try:
            conn.send(task)
            while True:
                kind, value = conn.recv()
                if kind == "phase":
                    phase(value)
                elif kind == "error":
                    raise JobFailed(value)
                else:
                    return value
        except (EOFError, OSError):
            with self._lock:
                killed = self._killed
                self._stop()
            if killed:
                raise Cancelled from None
            raise JobFailed("worker crashed") from None

    def kill(self) -> None:
        with self._lock:
            self._killed = True
            self._stop()

    def _start(self):
        self._stop()
        self._conn, child = self._ctx.Pipe()
        self._proc = self._ctx.Process(target=_serve, args=(child,), daemon=True, name="ghostwriter-build")
        self._proc.start()
        child.close()  # so the parent's recv sees EOF when the child dies

    def _stop(self):
        if self._proc is not None:
            self._proc.kill()
            self._proc.join(5)
            self._conn.close()
            self._proc = self._conn = None
