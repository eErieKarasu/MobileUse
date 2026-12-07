"""Rotation preparation/restoration uses a fake transport, never a device."""
import pytest

from mobile.adb import DeviceError
from mobile.display import fixed_display_rotation


def writes(calls):
    return [args for args in calls if args[2] in {"put", "delete", "set-ignore-orientation-request"}
            or args[2] in {"fixed-to-user-rotation", "user-rotation"} and len(args) > 3]


class FakeADB:
    def __init__(self, *, values=None, fail=None, ignore=None, wm_fixed="default", wm_ignore="false",
                 display_dump="Display: mDisplayId=0 (organized)\n  mPortraitRotation=ROTATION_0 mUpsideDownRotation=ROTATION_180",
                 wm_size="Physical size: 1904x3040", wm_user_rotation="free"):
        self.values = dict(values or {"user_rotation": "3", "accelerometer_rotation": "1"})
        self.calls = []
        self.deadlines = []
        self.deadline = 1234
        self.fail = fail
        self.ignore = ignore
        self.wm_fixed = wm_fixed
        self.wm_ignore = wm_ignore
        self.display_dump = display_dump
        self.wm_size = wm_size
        self.wm_user_rotation = wm_user_rotation

    def command(self, *args):
        self.calls.append(args)
        self.deadlines.append(self.deadline)
        if self.fail and self.fail(args, len(self.calls)):
            raise DeviceError("Fake transport failure")
        if args == ("shell", "dumpsys", "window", "displays"):
            return (self.display_dump + "\n").encode()
        if args[:2] == ("shell", "wm"):
            action, *value = args[2:]
            if action == "size" and not value:
                return (self.wm_size + "\n").encode()
            if action == "user-rotation" and not value:
                return (self.wm_user_rotation + "\n").encode()
            if action == "fixed-to-user-rotation" and not value:
                return (self.wm_fixed + "\n").encode()
            if action == "get-ignore-orientation-request":
                return f"ignoreOrientationRequest {self.wm_ignore} for displayId=0\n".encode()
            if self.ignore and self.ignore(args):
                return b""
            if action == "fixed-to-user-rotation":
                self.wm_fixed = value[0]
            elif action == "set-ignore-orientation-request":
                self.wm_ignore = value[0]
            elif action == "user-rotation":
                if value == ["free"]:
                    self.values["accelerometer_rotation"] = "1"
                else:
                    assert len(value) == 2 and value[0] == "lock" and value[1] in {"0", "1", "2", "3"}
                    self.values.update(accelerometer_rotation="0", user_rotation=value[1])
                self.wm_user_rotation = " ".join(value)
            else:
                pytest.fail("Unexpected window command")
            return b""
        assert args[:2] == ("shell", "settings")
        action, _, key, *value = args[2:]
        if action == "get":
            return (self.values.get(key, "null") + "\n").encode()
        if self.ignore and self.ignore(args):
            return b""
        if action == "put":
            self.values[key] = value[0]
        elif action == "delete":
            self.values.pop(key, None)
        else:
            pytest.fail("Unexpected command")
        return b""


def test_lock_and_restore_exact_values_and_audit():
    adb = FakeADB()
    with fixed_display_rotation(adb) as audit:
        assert adb.values == {"user_rotation": "0", "accelerometer_rotation": "0"}
        assert audit["applied"] and not audit["restored"]
        assert adb.wm_fixed == "enabled" and adb.wm_ignore == "true"
        prepared = len(adb.calls)
    assert adb.values == {"user_rotation": "3", "accelerometer_rotation": "1"}
    assert audit["restored"] and not audit["restoration_errors"]
    assert adb.wm_fixed == "default" and adb.wm_ignore == "false"
    assert set(adb.calls[:4]) == {
        ("shell", "settings", "get", "system", "user_rotation"),
        ("shell", "settings", "get", "system", "accelerometer_rotation"),
        ("shell", "wm", "fixed-to-user-rotation"),
        ("shell", "wm", "get-ignore-orientation-request"),
    }
    assert writes(adb.calls[:prepared]) == [
        ("shell", "settings", "put", "system", "accelerometer_rotation", "0"),
        ("shell", "settings", "put", "system", "user_rotation", "0"),
        ("shell", "wm", "fixed-to-user-rotation", "enabled"),
        ("shell", "wm", "set-ignore-orientation-request", "true"),
    ]
    assert writes(adb.calls[prepared:]) == [
        ("shell", "wm", "set-ignore-orientation-request", "false"),
        ("shell", "wm", "fixed-to-user-rotation", "default"),
        ("shell", "settings", "put", "system", "user_rotation", "3"),
        ("shell", "settings", "put", "system", "accelerometer_rotation", "1"),
    ]
    assert all(value == 1234 for value in adb.deadlines[:prepared])
    assert all(value is None for value in adb.deadlines[prepared:])
    assert adb.deadline == 1234


def test_already_matching_settings_are_verified_without_writes():
    adb = FakeADB(values={"user_rotation": "0", "accelerometer_rotation": "0"},
                  wm_fixed="enabled", wm_ignore="true")
    with fixed_display_rotation(adb) as audit:
        prepared = len(adb.calls)
        assert audit["applied"]
    for query in set(adb.calls[:4]):
        assert adb.calls[:prepared].count(query) >= 2
        assert query in adb.calls[prepared:]
    assert not writes(adb.calls) and audit["restored"]


def test_missing_settings_are_restored_by_delete():
    adb = FakeADB(values={"other": "untouched"})
    with fixed_display_rotation(adb, 2) as audit:
        assert adb.values["user_rotation"] == "2"
    assert adb.values == {"other": "untouched"}
    assert audit["before"] == {"user_rotation": None, "accelerometer_rotation": None,
                               "wm_fixed_to_user_rotation": "default", "wm_ignore_orientation_request": "false"}
    assert audit["restored"]
    assert ("shell", "settings", "delete", "system", "user_rotation") in adb.calls


def test_partial_prepare_failure_restores_even_when_last_write_outcome_is_unknown():
    adb = FakeADB(fail=lambda args, number: args == (
        "shell", "settings", "put", "system", "user_rotation", "0"))
    with pytest.raises(DeviceError, match="user_rotation"):
        with fixed_display_rotation(adb):
            pytest.fail("Preparation failed, so body must not run")
    assert adb.values == {"user_rotation": "3", "accelerometer_rotation": "1"}
    assert writes(adb.calls)[-2:] == [("shell", "settings", "put", "system", "user_rotation", "3"),
                                      ("shell", "settings", "put", "system", "accelerometer_rotation", "1")]
    assert adb.wm_fixed == "default" and adb.wm_ignore == "false"


@pytest.mark.parametrize("error", [RuntimeError("body failed"), KeyboardInterrupt()])
def test_body_failure_restores_and_propagates(error):
    adb = FakeADB()
    with pytest.raises(type(error)):
        with fixed_display_rotation(adb) as audit:
            prepared = len(adb.calls)
            adb.deadline = -1
            raise error
    assert audit["restored"] and adb.deadline == -1
    assert adb.values == {"user_rotation": "3", "accelerometer_rotation": "1"}
    assert all(value is None for value in adb.deadlines[prepared:])


def test_restoration_failure_is_not_swallowed_and_other_setting_still_restored():
    adb = FakeADB(fail=lambda args, number: args == (
        "shell", "settings", "put", "system", "user_rotation", "3"))
    with pytest.raises(DeviceError, match="(?s)restor.*user_rotation"):
        with fixed_display_rotation(adb) as audit:
            pass
    assert not audit["restored"] and audit["restoration_errors"] == ["user_rotation"]
    assert adb.values["accelerometer_rotation"] == "1"
    assert adb.deadline == 1234


def test_readback_mismatch_prevents_body_and_restores():
    command = ("shell", "settings", "put", "system", "accelerometer_rotation", "0")
    query = ("shell", "settings", "get", "system", "accelerometer_rotation")
    adb = FakeADB(ignore=lambda args: args == command)
    with pytest.raises(DeviceError) as caught:
        with fixed_display_rotation(adb):
            pytest.fail("Unverified rotation must not enter body")
    reason = str(caught.value)
    assert "phase=prepare key=accelerometer_rotation before=1 requested=0" in reason
    assert "observed=['1', '1', '1']" in reason
    start = adb.calls.index(command) + 1
    assert adb.calls[start:start + 3] == [query] * 3
    assert adb.calls.count(command) == 1
    assert adb.values == {"user_rotation": "3", "accelerometer_rotation": "1"}


def test_delayed_first_readbacks_settle_without_replaying_the_write():
    command = ("shell", "wm", "fixed-to-user-rotation", "enabled")
    query = ("shell", "wm", "fixed-to-user-rotation")

    class DelayedReadback(FakeADB):
        stale_reads = 0

        def command(self, *args):
            result = super().command(*args)
            if args == command:
                self.stale_reads = 2
            elif args == query and self.stale_reads:
                self.stale_reads -= 1
                return b"default\n"
            return result

    adb = DelayedReadback()
    with fixed_display_rotation(adb) as audit:
        assert audit["applied"]
        assert audit["readback_rechecks"] == [
            dict(phase="prepare", key="wm_fixed_to_user_rotation", requested="enabled",
                 observed=["default", "default", "enabled"])
        ]
        start = adb.calls.index(command) + 1
        assert adb.calls[start:start + 3] == [query] * 3
        assert adb.calls.count(command) == 1
    assert audit["restored"] and adb.wm_fixed == "default"


def test_fixed_rotation_is_applied_when_android_keeps_app_orientation_requests():
    enable_override = ("shell", "wm", "set-ignore-orientation-request", "true")
    adb = FakeADB(ignore=lambda args: args == enable_override)
    with fixed_display_rotation(adb, 2) as audit:
        assert audit["applied"]
        assert audit["observed"] == {
            "accelerometer_rotation": "0", "user_rotation": "2",
            "wm_fixed_to_user_rotation": "enabled", "wm_ignore_orientation_request": "false",
        }
        assert audit["readback_rechecks"] == [
            dict(phase="prepare", key="wm_ignore_orientation_request", requested="true", observed=["false"] * 3)
        ]
    assert adb.calls.count(enable_override) == 1 and audit["restored"]


def test_app_orientation_request_read_error_still_blocks_preparation():
    adb = FakeADB()
    adb.fail = lambda args, _: args == ("shell", "wm", "get-ignore-orientation-request") and adb.wm_ignore == "true"
    with pytest.raises(DeviceError, match="phase=prepare key=wm_ignore_orientation_request.*readback failed"):
        with fixed_display_rotation(adb):
            pytest.fail("Transport failure must stop preparation")
    assert adb.wm_ignore == "false" and adb.wm_fixed == "default"


def test_app_orientation_request_mismatch_still_fails_restoration():
    restore_override = ("shell", "wm", "set-ignore-orientation-request", "false")
    adb = FakeADB(ignore=lambda args: args == restore_override)
    with pytest.raises(DeviceError, match="phase=restore key=wm_ignore_orientation_request"):
        with fixed_display_rotation(adb) as audit:
            assert audit["observed"]["wm_ignore_orientation_request"] == "true"
    assert not audit["restored"] and audit["restoration_errors"] == ["wm_ignore_orientation_request"]
    assert adb.values == {"user_rotation": "3", "accelerometer_rotation": "1"} and adb.wm_fixed == "default"


def test_later_window_change_cannot_invalidate_an_earlier_verified_setting():
    class RotationDrifts(FakeADB):
        def command(self, *args):
            result = super().command(*args)
            if args == ("shell", "wm", "get-ignore-orientation-request") and self.wm_ignore == "true":
                self.values["accelerometer_rotation"] = "1"
            return result

    adb = RotationDrifts()
    with pytest.raises(DeviceError, match="accelerometer_rotation"):
        with fixed_display_rotation(adb):
            pytest.fail("The complete set must still match before acceptance starts")
    assert adb.values == {"user_rotation": "3", "accelerometer_rotation": "1"}
    assert adb.wm_fixed == "default" and adb.wm_ignore == "false"


def test_failed_prepare_and_failed_restore_keep_both_diagnostics():
    ignored = {
        ("shell", "wm", "fixed-to-user-rotation", "enabled"),
        ("shell", "settings", "put", "system", "user_rotation", "3"),
    }
    adb = FakeADB(ignore=ignored.__contains__)
    with pytest.raises(DeviceError) as caught:
        with fixed_display_rotation(adb):
            pytest.fail("Unverified rotation must not enter body")
    reason = str(caught.value)
    assert "phase=prepare key=wm_fixed_to_user_rotation before=default requested=enabled" in reason
    assert "observed=['default', 'default', 'default']" in reason
    assert "phase=restore key=user_rotation" in reason and "requested=3" in reason
    assert "observed=['0', '0', '0']" in reason
    assert adb.values["accelerometer_rotation"] == "1"


@pytest.mark.parametrize("rotation", [-1, 4, True, "0", None, 0.0])
def test_invalid_requested_rotation_never_reaches_transport(rotation):
    adb = FakeADB()
    with pytest.raises(ValueError):
        with fixed_display_rotation(adb, rotation):
            pass
    assert not adb.calls


@pytest.mark.parametrize(("key", "value"), [("user_rotation", "4"), ("accelerometer_rotation", "2"),
                                            ("user_rotation", "0;reboot")])
def test_unknown_prior_setting_prevents_mutation(key, value):
    adb = FakeADB()
    adb.values[key] = value
    with pytest.raises(DeviceError, match="unsupported value"):
        with fixed_display_rotation(adb):
            pass
    assert all(args[2] == "get" for args in adb.calls)


@pytest.mark.parametrize(("natural_size", "portrait_angle", "initial_angle", "auto"), [
    ("1904x3040", 0, 1, "1"),  # A portrait-native tablet is currently sideways.
    ("1904x3040", 0, 0, "0"),  # The owner's portrait lock already matches.
    ("3040x1904", 1, 2, "0"),  # The primary portrait angle is device-specific.
    ("3040x1904", 3, 3, "1"),
])
def test_portrait_uses_default_displays_configured_angle_and_restores_owner_lock(
        natural_size, portrait_angle, initial_angle, auto):
    initial_mode = "free" if auto == "1" else f"lock {initial_angle}"
    settings = {"user_rotation": str(initial_angle), "accelerometer_rotation": auto}
    display_dump = ("Display: mDisplayId=1\n  mPortraitRotation=ROTATION_180\n"
                    f"Display: mDisplayId=0 (organized)\n  mPortraitRotation=ROTATION_{90 * portrait_angle}\n")
    adb = FakeADB(values=settings, wm_user_rotation=initial_mode, display_dump=display_dump,
                  wm_size=f"Physical size: {natural_size}")

    with fixed_display_rotation(adb, "portrait") as audit:
        assert audit["rotation"] == portrait_angle
        assert adb.wm_user_rotation == f"lock {portrait_angle}"
        assert adb.values == {"accelerometer_rotation": "0", "user_rotation": str(portrait_angle)}

    assert audit["restored"] and adb.values == settings
    assert adb.wm_user_rotation == initial_mode
    assert adb.wm_fixed == "default" and adb.wm_ignore == "false"


@pytest.mark.parametrize(("wm_size", "expected"), [
    ("Physical size: 1904x3040", 0),
    ("Physical size: 3040x1904", 3),
    ("Physical size: 1904x3040\nOverride size: 2560x1600", 3),
])
def test_portrait_falls_back_to_default_display_size_when_its_angle_is_unavailable(wm_size, expected):
    # A configured angle on the external display must not override the built-in display's size.
    adb = FakeADB(display_dump="Display: mDisplayId=0\nDisplay: mDisplayId=2\n  mPortraitRotation=ROTATION_90",
                  wm_size=wm_size)
    with fixed_display_rotation(adb, "portrait") as audit:
        assert audit["rotation"] == expected and adb.wm_user_rotation == f"lock {expected}"
    assert audit["restored"] and adb.wm_user_rotation == "free"


def test_denied_display_dump_still_resolves_portrait_from_size():
    dump = ("shell", "dumpsys", "window", "displays")
    adb = FakeADB(fail=lambda args, _: args == dump, wm_size="Physical size: 3040x1904")
    with fixed_display_rotation(adb, "portrait") as audit:
        assert audit["rotation"] == 3 and adb.wm_user_rotation == "lock 3"
    assert audit["restored"] and adb.wm_user_rotation == "free"


@pytest.mark.parametrize("wm_size", ["", "Physical size: 1080x1080", "Physical size: 1600x2560\nOverride size: 800x800"])
def test_missing_or_square_effective_display_size_leaves_device_settings_untouched(wm_size):
    adb = FakeADB(display_dump="Display: mDisplayId=0", wm_size=wm_size)
    with pytest.raises(DeviceError, match="portrait rotation"):
        with fixed_display_rotation(adb, "portrait"):
            pytest.fail("A display with no known portrait angle must not enter the game")
    assert writes(adb.calls) == []


def test_portrait_window_lock_rolls_back_settings_created_as_side_effects():
    adb = FakeADB(values={"unrelated": "keep"})
    with fixed_display_rotation(adb, "portrait") as audit:
        assert adb.wm_user_rotation == "lock 0"
        assert adb.values["accelerometer_rotation"] == "0" and adb.values["user_rotation"] == "0"
    assert audit["restored"]
    assert adb.wm_user_rotation == "free" and adb.values == {"unrelated": "keep"}


def test_failed_portrait_lock_after_dispatch_restores_original_window_mode_and_settings():
    class BrokenReply(FakeADB):
        def command(self, *args):
            result = super().command(*args)
            if args == ("shell", "wm", "user-rotation", "lock", "0"):
                raise DeviceError("Lost reply after Android changed the rotation")
            return result

    adb = BrokenReply()
    with pytest.raises(DeviceError):
        with fixed_display_rotation(adb, "portrait"):
            pytest.fail("A failed window command must not enter the game")
    assert ("shell", "wm", "user-rotation", "lock", "0") in adb.calls
    assert adb.wm_user_rotation == "free"
    assert adb.values == {"accelerometer_rotation": "1", "user_rotation": "3"}
    assert adb.wm_fixed == "default" and adb.wm_ignore == "false"


def test_portrait_rejects_a_window_manager_that_never_locks():
    lock = ("shell", "wm", "user-rotation", "lock", "0")
    adb = FakeADB(ignore=lambda args: args == lock)
    with pytest.raises(DeviceError):
        with fixed_display_rotation(adb, "portrait"):
            pytest.fail("A free window manager did not accept the requested rotation lock")
    assert lock in adb.calls and adb.wm_user_rotation == "free"
    assert adb.values == {"accelerometer_rotation": "1", "user_rotation": "3"}


def test_portrait_can_reassert_window_lock_after_app_launch_with_ignore_policy_disabled():
    from mobile.display import enforce_portrait_rotation

    lock = ("shell", "wm", "user-rotation", "lock", "0")
    enable_override = ("shell", "wm", "set-ignore-orientation-request", "true")
    adb = FakeADB(ignore=lambda args: args == enable_override)
    with fixed_display_rotation(adb, "portrait") as audit:
        assert audit["observed"]["wm_ignore_orientation_request"] == "false"
        adb.command("shell", "wm", "user-rotation", "free")
        before_retry = len(adb.calls)
        enforce_portrait_rotation(adb, audit["rotation"])
        assert lock in adb.calls[before_retry:]
        assert adb.wm_user_rotation == "lock 0"
    assert audit["restored"] and adb.wm_user_rotation == "free"
    assert adb.values == {"accelerometer_rotation": "1", "user_rotation": "3"}
