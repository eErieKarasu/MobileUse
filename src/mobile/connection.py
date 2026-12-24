"""Build an ADB client from the shared device configuration."""
from core.paths import PROJECT_ROOT
from mobile.adb import ADB
from core.settings import load_settings


def configured_adb(config_path, *, timeout_limit=None, adb_factory=ADB):
    device = load_settings(config_path).device
    executable = device.adb_executable(PROJECT_ROOT)
    timeout = device.timeout_seconds
    if timeout_limit is not None:
        timeout = min(timeout, timeout_limit)
    return adb_factory(executable, device.serial, timeout)
