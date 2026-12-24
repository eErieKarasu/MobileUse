"""Observe the foreground during a single explicit Android launch."""
import time

from mobile.adb import DeviceError
from mobile.device import ForegroundMismatch


class LaunchForeground:
    # Includes short foreground losses during the first loading screens. The
    # same budget spans every observation, even if the target briefly returns.
    max_waits = 45
    window_seconds = 90

    def __init__(self, device, log, package, task_deadline):
        self.device, self.log, self.package = device, log, package
        self.task_deadline = task_deadline
        self.until = min(task_deadline, time.monotonic() + self.window_seconds)
        self.waits = 0
        self.confirmed = False

    def _event(self, step, phase, packages):
        self.log.event('launch_foreground', step=step, phase=phase, package=self.package,
                       attempt=self.waits + 1, observed_packages=packages)

    def observe(self, step):
        """Only an actual foreground mismatch is eligible for a passive retry."""
        remaining = self.until - time.monotonic()
        # Slow ADB probes must respect the startup window as well as the task.
        # After the window a fresh positive assertion can still proceed.
        self.device.set_deadline(self.until if remaining > 0 else self.task_deadline)
        observed = ()
        try:
            while True:
                try:
                    self.device.assert_foreground(self.package)
                except ForegroundMismatch as exc:
                    observed = exc.packages
                except DeviceError:
                    if time.monotonic() >= self.until:
                        self._event(step, 'timeout', observed)
                    raise
                else:
                    if not self.confirmed:
                        self._event(step, 'ready', [self.package])
                    self.confirmed = True
                    return
                self.confirmed = False
                remaining = self.until - time.monotonic()
                if self.waits >= self.max_waits or remaining <= 0:
                    break
                self._event(step, 'waiting', observed)
                self.waits += 1
                self.device.wait(min(1, remaining))
                if time.monotonic() >= self.until:
                    break
            self._event(step, 'timeout', observed)
            raise DeviceError('Launch foreground wait exhausted: target is not the sole foreground app')
        finally:
            self.device.set_deadline(self.task_deadline)
