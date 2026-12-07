"""Temporary Android display rotation with verified restoration of user settings."""
from contextlib import contextmanager
import re
import time

from mobile.adb import DeviceError


_VALUES = {"user_rotation": {"0", "1", "2", "3"}, "accelerometer_rotation": {"0", "1"}}
_WM_FIXED = "wm_fixed_to_user_rotation"
_WM_IGNORE = "wm_ignore_orientation_request"
_WM_USER = "wm_user_rotation"
_READBACK_DELAYS = (0, 0.2, 0.5)


class DisplayRotationError(DeviceError):
    """A rotation error suitable for the runtime's on-device audit log."""


def _portrait_angle(adb):
    # WindowManager knows the OEM's preferred upright direction, including on
    # landscape-native panels where it can be either 90 or 270 degrees.
    try:
        displays = adb.command("shell", "dumpsys", "window", "displays")
    except DeviceError:
        # The read-only size query can still resolve the angle on builds that
        # deny access to WindowManager's detailed dump.
        displays = b""
    default_display = False
    for line in displays.splitlines():
        header = re.match(rb"\s*Display:\s*mDisplayId=(\d+)\b", line)
        if header:
            default_display = header[1] == b"0"
        elif default_display:
            match = re.search(rb"\bmPortraitRotation=ROTATION_(0|90|180|270)\b", line)
            if match:
                return int(match[1]) // 90

    # Some Android builds omit the rotation mapping. wm size reports the base
    # dimensions before rotation, including a configured size override.
    output = adb.command("shell", "wm", "size")
    sizes = {}
    for line in output.splitlines():
        match = re.fullmatch(rb"(Physical|Override) size:\s*([1-9]\d*)x([1-9]\d*)", line.strip())
        if match:
            sizes[match[1]] = (int(match[2]), int(match[3]))
    size = sizes.get(b"Override", sizes.get(b"Physical"))
    if size is None or size[0] == size[1]:
        raise DeviceError("Cannot determine the portrait rotation of the default Android display")
    return 0 if size[0] < size[1] else 3


def _get(adb, key):
    try:
        if key == _WM_USER:
            output = adb.command("shell", "wm", "user-rotation").decode("ascii").strip()
            if not re.fullmatch(r"free|lock [0-3]", output):
                raise DeviceError("Android user rotation lock query is unsupported")
            return output
        if key == _WM_FIXED:
            output = adb.command("shell", "wm", "fixed-to-user-rotation").decode("ascii").strip()
            match = re.fullmatch(r"(?:fixed-to-user-rotation:\s*)?(default|enabled|disabled|enabled_if_no_auto_rotation)", output)
            if not match:
                raise DeviceError("Android fixed-to-user rotation query is unsupported")
            return match[1]
        if key == _WM_IGNORE:
            output = adb.command("shell", "wm", "get-ignore-orientation-request").decode("ascii").strip()
            match = re.fullmatch(r"ignoreOrientationRequest (true|false) for displayId=0", output)
            if not match:
                raise DeviceError("Android orientation-request query is unsupported")
            return match[1]
        value = adb.command("shell", "settings", "get", "system", key).decode("ascii").strip()
    except (UnicodeError, AttributeError) as exc:
        raise DeviceError("Android rotation setting could not be read") from exc
    if value == "null":
        return None
    if value not in _VALUES[key]:
        raise DeviceError("Android rotation setting has an unsupported value")
    return value


def _write(adb, key, value):
    if key == _WM_USER:
        adb.command("shell", "wm", "user-rotation", *value.split())
    elif key == _WM_FIXED:
        adb.command("shell", "wm", "fixed-to-user-rotation", value)
    elif key == _WM_IGNORE:
        adb.command("shell", "wm", "set-ignore-orientation-request", value)
    elif value is None:
        adb.command("shell", "settings", "delete", "system", key)
    else:
        adb.command("shell", "settings", "put", "system", key, value)


def enforce_portrait_rotation(adb, angle):
    """Reapply the active display lock when the app is visibly sideways."""
    if type(angle) is not int or not 0 <= angle <= 3:
        raise ValueError("Invalid Android portrait rotation")
    try:
        for key, value in ((_WM_FIXED, "enabled"), (_WM_IGNORE, "true")):
            if _get(adb, key) != value:
                _write(adb, key, value)
        # Recalculate the live display even if the stored values still match.
        _write(adb, _WM_USER, f"lock {angle}")
    except DeviceError as exc:
        raise DisplayRotationError(f"Could not reapply Android portrait rotation {angle}: {exc}") from exc


def _verify(adb, key, value, phase, audit, *, required=True):
    readings = []
    for delay in _READBACK_DELAYS:
        if delay:
            time.sleep(delay)
        try:
            readings.append(_get(adb, key))
        except DeviceError as exc:
            raise DeviceError(f"readback failed, observed={readings}: {exc}") from exc
        if readings[-1] == value:
            break
    if len(readings) > 1:
        audit["readback_rechecks"].append(dict(phase=phase, key=key, requested=value, observed=readings))
    if required and readings[-1] != value:
        raise DeviceError(f"setting did not retain the requested value, observed={readings}")
    return readings[-1]


@contextmanager
def fixed_display_rotation(adb, rotation=0):
    """Lock rotation for the body, then restore prior system and window settings.

    The yielded audit dictionary remains available after exit. Restoring uses
    the transport's ordinary per-command timeout even if the task deadline has
    expired, and a restoration failure is always surfaced to the caller.
    """
    portrait = rotation == "portrait"
    if portrait:
        try:
            rotation = _portrait_angle(adb)
        except DeviceError as exc:
            raise DisplayRotationError(f"Android portrait rotation lookup failed: {exc}") from exc
    elif type(rotation) is not int or not 0 <= rotation <= 3:
        raise ValueError("Display rotation must be 'portrait' or an integer from 0 through 3")
    settings = {"accelerometer_rotation": "0", "user_rotation": str(rotation),
                _WM_FIXED: "enabled", _WM_IGNORE: "true"}
    requested = settings.copy()
    if portrait:
        # Restore WM mode before restoring the two settings its command changes.
        requested[_WM_USER] = f"lock {rotation}"
    before = {}
    for key in requested:
        try:
            before[key] = _get(adb, key)
        except DeviceError as exc:
            raise DisplayRotationError(f"Android rotation phase=snapshot key={key}: {exc}") from exc
    audit = dict(rotation=rotation, before=before, requested=requested, observed={}, applied=False,
                 restored=False, restoration_errors=[], readback_rechecks=[])
    attempted = set()
    prepare_error = None
    try:
        try:
            if portrait:
                key, value = _WM_USER, requested[_WM_USER]
                attempted.update((_WM_USER, "user_rotation", "accelerometer_rotation"))
                _write(adb, key, value)
            for key, value in settings.items():
                if _get(adb, key) != value:
                    # A transport failure can occur after Android applied the write.
                    attempted.add(key)
                    _write(adb, key, value)
                    if key != _WM_IGNORE:
                        _verify(adb, key, value, "prepare", audit)
            # The optional app policy can settle late. Check every required lock
            # after it, including WindowManager's live user rotation mode.
            key, value = _WM_IGNORE, requested[_WM_IGNORE]
            audit["observed"][key] = _verify(adb, key, value, "prepare", audit, required=False)
            for key, value in requested.items():
                if key != _WM_IGNORE:
                    audit["observed"][key] = _verify(adb, key, value, "prepare", audit)
        except DeviceError as exc:
            prepare_error = DisplayRotationError(
                f"Android rotation phase=prepare key={key} before={before[key]} requested={value}: {exc}"
            )
            raise prepare_error from exc
        audit["applied"] = True
        yield audit
    finally:
        has_deadline = hasattr(adb, "deadline")
        deadline = getattr(adb, "deadline", None)
        if has_deadline:
            adb.deadline = None
        errors = {}
        try:
            # Re-enable the original auto-rotation mode only after restoring the angle.
            for key in reversed(requested):
                try:
                    if key in attempted or _get(adb, key) != before[key]:
                        _write(adb, key, before[key])
                except (Exception, KeyboardInterrupt) as exc:
                    errors[key] = str(exc) if isinstance(exc, DeviceError) else type(exc).__name__
            for key in reversed(requested):
                try:
                    _verify(adb, key, before[key], "restore", audit)
                except (Exception, KeyboardInterrupt) as exc:
                    detail = str(exc) if isinstance(exc, DeviceError) else type(exc).__name__
                    errors[key] = f"{errors[key]}, {detail}" if key in errors else detail
        finally:
            if has_deadline:
                adb.deadline = deadline
        audit["restored"] = not errors
        if errors:
            audit["restoration_errors"] = list(errors)
            details = "; ".join(f"phase=restore key={key} before={before[key]} requested={before[key]}: {error}"
                                for key, error in errors.items())
            if prepare_error is not None:
                details = f"{prepare_error}; {details}"
            raise DisplayRotationError("Android display rotation restoration failed: " + details)
