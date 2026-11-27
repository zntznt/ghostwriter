"""Estimates one at a time on their own thread, newest first per client (a dragged slider)."""
import itertools
import queue
import threading
from concurrent.futures import Future

from tools import core


class Superseded(Exception):
    """A newer request from the same client replaced this one before it ran."""


class Estimator:
    def __init__(self, fn=core.estimate):
        self._fn = fn
        self._queue = queue.PriorityQueue()
        self._seq = itertools.count()
        self._lock = threading.Lock()
        self._queued = {}  # client -> its still-queued future
        threading.Thread(target=self._run, daemon=True).start()

    def submit(self, params: dict, client: str | None = None, low: bool = False) -> Future:
        future = Future()
        with self._lock:
            if client is not None:
                old = self._queued.pop(client, None)
                if old is not None and not old.done():
                    old.set_exception(Superseded())
                self._queued[client] = future
            self._queue.put((1 if low else 0, next(self._seq), params, client, future))
        return future

    def close(self) -> None:
        with self._lock:  # nothing queued may wait forever: cancel it, then stop the thread
            while True:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item[4] is not None:
                    item[4].cancel()
        self._queue.put((-1, next(self._seq), None, None, None))

    def _run(self):
        while True:
            _, _, params, client, future = self._queue.get()
            if future is None:
                return
            with self._lock:
                if self._queued.get(client) is future:
                    del self._queued[client]
                # Superseded, or cancelled by a caller that went away.
                if future.done() or not future.set_running_or_notify_cancel():
                    continue
            try:
                future.set_result(self._fn(params))
            except BaseException as e:
                future.set_exception(e)
