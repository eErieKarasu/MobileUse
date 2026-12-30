"""Cancellation and exclusive device input for a phone turn."""
from contextlib import ExitStack, contextmanager
from threading import Event, Lock


class ChatHalted(Exception):
    """Only host-authored, user-facing stop messages belong here."""


class ChatControl:
    """Serialize a single device input with cancellation and input lease release."""

    def __init__(self):
        self._stop = Event()
        self._live = None
        self._dispatch_lock = Lock()
        self._lease = ExitStack()

    @property
    def stopped(self):
        return self._stop.is_set()

    def check(self):
        if self.stopped:
            raise ChatHalted("已停止。")
        if self._live:
            self._live.check()

    @contextmanager
    def observe_live(self, live, deadline):
        if live is None:
            yield
            return
        with live.running(deadline):
            self._live = live
            try:
                yield
                self.check()
            finally:
                self._live = None

    def request_stop(self):
        self._stop.set()

    def stop(self):
        self.request_stop()
        live = self._live
        if live:
            live.close_stream()
        # An input already in flight may finish; a pending model reply never
        # owns this mutex and cannot issue input once the lease is released.
        with self._dispatch_lock:
            self._lease.close()

    @contextmanager
    def own_device(self, device):
        with self._dispatch_lock:
            self.check()
            self._lease.enter_context(device.acquire_input_control())
        try:
            yield
        finally:
            with self._dispatch_lock:
                self._lease.close()

    def dispatch(self, send):
        with self._dispatch_lock:
            self.check()
            if self._live:
                self._live.begin_input()
            send()

    def wait(self, seconds):
        self._stop.wait(seconds)
        self.check()
