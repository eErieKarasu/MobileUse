"""Exclusive device input ownership shared by the runner and the mirror."""
from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path
import stat
import tempfile
from typing import BinaryIO

from mobile.adb import DeviceError


class DeviceControlBusy(DeviceError):
    """Another MobileUse session owns input for this ADB serial."""


def _lock_directory() -> Path:
    if os.name == "nt":
        # The Windows temporary directory belongs to the current user.
        directory = Path(tempfile.gettempdir()) / "mobileuse-device-control"
    else:
        # Stable across worktrees, log roots and processes with different TMPDIRs.
        directory = Path("/tmp") / f"mobileuse-device-control-{os.getuid()}"
    directory.mkdir(mode=0o700, exist_ok=True)
    entry = directory.lstat()
    if not stat.S_ISDIR(entry.st_mode) or (
        os.name != "nt" and (entry.st_uid != os.getuid() or entry.st_mode & 0o077)
    ):
        raise DeviceError("Device control lock directory must be private to the current user")
    return directory


def acquire_device_control(serial: str | None) -> BinaryIO:
    """Acquire immediately or raise DeviceControlBusy. Close the handle to release."""
    if not isinstance(serial, str) or not serial:
        raise DeviceError("No device selected for input control")
    name = hashlib.sha256(serial.encode()).hexdigest() + ".lock"
    # Never unlink a lock file. A waiting process must always open the same inode.
    handle = (_lock_directory() / name).open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            raise DeviceControlBusy("Device input is in use by another task or mirror session") from exc
        raise
    return handle
