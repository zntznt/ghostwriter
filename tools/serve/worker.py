"""One long-lived build process (spawned, with its own memo), killed to cancel and restarted on the next call."""
import multiprocessing
import os
import signal
import sys
import threading
from typing import Callable


class Cancelled(Exception):
    """kill() stopped the call."""


class JobFailed(Exception):
    """The task failed in the worker: the exception's text, or "worker crashed" when the process died."""


GRACE = 5  # seconds a stopped worker has to quit its game server before its group is killed


def _serve(conn):
    if hasattr(os, "setsid"):
        os.setsid()  # its own process group: stopping it stops the game server it started too
    # SIGTERM unwinds the stack, so Server.__exit__ quits the game and removes its temp dir.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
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
        except Exception as e:  # a failed task, not a dead worker: "worker crashed" is for the process dying
            conn.send(("error", f"{type(e).__name__}: {e}"))
            continue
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
        except JobFailed:  # its answer: the worker is ready for the next task
            raise
        except Exception as e:  # it may still answer, and the next task would take that for its own
            with self._lock:
                killed = self._killed
                self._stop()
            if killed:
                raise Cancelled from None
            if isinstance(e, (EOFError, OSError)):
                raise JobFailed("worker crashed") from None
            raise

    def kill(self) -> None:
        with self._lock:
            self._killed = True
            self._stop()

    def _start(self):
        self._stop()
        conn, child = self._ctx.Pipe()
        proc = self._ctx.Process(target=_serve, args=(child,), daemon=True, name="ghostwriter-build")
        try:
            proc.start()
        except OSError as e:  # out of processes or memory: the next call tries again
            conn.close()
            raise JobFailed(f"the build worker couldn't start: {e}") from None
        finally:
            child.close()  # so the parent's recv sees EOF when the child dies
        self._proc, self._conn = proc, conn

    def _stop(self):
        if self._proc is not None:
            self._proc.terminate()
            self._proc.join(GRACE)
            if hasattr(os, "killpg"):
                try:
                    os.killpg(self._proc.pid, signal.SIGKILL)  # whatever of the group is left
                except (ProcessLookupError, PermissionError):
                    pass
            self._proc.kill()
            self._proc.join(5)
            self._conn.close()
            self._proc = self._conn = None
