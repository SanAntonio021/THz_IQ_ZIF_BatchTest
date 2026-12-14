"""Run cancellation, pause/resume control and shared execution helpers."""

from __future__ import annotations

import threading
import time


class RunCancelled(Exception):
    """The operator cancelled the channel connection prompt."""


class RunControl:
    def __init__(self):
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()

    def stop(self):
        self._stop_event.set()
        self._pause_event.clear()

    def pause(self):
        if not self.stopped:
            self._pause_event.set()

    def resume(self):
        self._pause_event.clear()

    @property
    def paused(self):
        return self._pause_event.is_set()

    @property
    def stopped(self):
        return self._stop_event.is_set()


class RunCallbacks:
    """Optional callback object. Each method may be omitted by the caller."""

    def log(self, text):
        pass

    def progress(self, done, total, text):
        pass

    def row(self, kind, row):
        pass

    def ask(self, text):
        raise RuntimeError("启用换线提示时需要实现 ask 回调")

    def curve_done(self, kind, info):
        pass


def callback(cb, name, *args, default=None):
    method = getattr(cb, name, None) if cb is not None else None
    return method(*args) if callable(method) else default


def wait_if_paused(control):
    while control.paused and not control.stopped:
        time.sleep(0.05)
    if control.stopped:
        raise StopIteration
