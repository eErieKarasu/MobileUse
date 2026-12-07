"""Wake local state probes on Android window events, with a bounded polling fallback."""
from contextlib import ExitStack, contextmanager
from time import monotonic

from mobile.adb import DeviceError, DeviceOffline, DeviceUnauthorized


class ChangeWatch:
    def __init__(self, signal, control, remaining):
        self.signal = signal
        self.control = control
        self.remaining = remaining

    def wait(self, seconds):
        """Give a visual transition its render time. Window events cannot shorten it."""
        self.control.wait(min(seconds, self.remaining()))
        self.remaining()

    def _wait_for_hint(self, seconds):
        if self.signal is None:
            self.wait(seconds)
            return False
        end = monotonic() + seconds
        while (delay := end - monotonic()) > 0:
            self.control.check()
            if self.signal.wait(min(delay, self.remaining(), 0.05)):
                self.signal.clear()
                return True
        return False

    def wait_until(self, probe, *, timeout=3.0, interval=0.4):
        """Run a read-only probe now, after hints or missed-event timeouts, and at expiry."""
        if interval <= 0:
            raise ValueError("A state probe needs a positive polling interval")
        budget = min(timeout, self.remaining())
        end = monotonic() + budget
        final = budget <= 0
        while True:
            self.control.check()
            self.remaining()
            result = probe()
            self.control.check()
            self.remaining()
            if result or final:
                return result or None
            budget = min(budget, end - monotonic())
            if budget > 0:
                delay = min(interval, budget)
                if not self._wait_for_hint(delay):
                    budget -= delay
            final = budget <= 0 or monotonic() >= end


@contextmanager
def watch_changes(device, control, remaining):
    """Subscribe before dispatch so a notification during the input is retained."""
    remaining()
    with ExitStack() as resources:
        watch = getattr(device, "watch_ui_events", None)
        try:
            signal = resources.enter_context(watch()) if callable(watch) else None
        except (DeviceOffline, DeviceUnauthorized):
            raise
        except (DeviceError, OSError):
            remaining()
            signal = None
        yield ChangeWatch(signal, control, remaining)
