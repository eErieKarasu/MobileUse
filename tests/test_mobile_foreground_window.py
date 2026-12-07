import subprocess
from unittest.mock import Mock

import pytest

from mobile.adb import ADB, DeviceError, DeviceOffline, DeviceUnauthorized
from mobile.desktop import _WINDOW_FILTER
from mobile.device import MobileRuntime


PACKAGE = "com.example.notes"
FOCUS = "  mCurrentFocus=Window{2a u0 com.example.notes/.Search}"
APP = "  mFocusedApp=ActivityRecord{7a u0 com.example.notes/.Search t34}"
DISPLAY = f"""  mTopFocusedDisplayId=0
Display: mDisplayId=0
{FOCUS}
{APP}
  DisplayFrames w=1080 h=2160 r=ROTATION_0
  private-page-contents
"""


def filtered(dump):
    return subprocess.run(["sed", "-nE", _WINDOW_FILTER], input=dump.encode(), capture_output=True, check=True).stdout


def observe(dump):
    adb = Mock(spec=ADB)
    adb.command.return_value = filtered(dump)
    result = MobileRuntime(adb).foreground_window(PACKAGE)
    adb.command.assert_called_once_with("exec-out", "dumpsys window displays | sed -nE '" + _WINDOW_FILTER + "'")
    return result


def test_only_the_bound_window_and_its_geometry_change_the_fingerprint():
    identity = observe(DISPLAY)
    assert isinstance(identity, bytes) and identity
    assert identity == observe(DISPLAY.replace("private-page-contents", "different private text"))
    assert identity == observe(DISPLAY + "Display: mDisplayId=3\n  mCurrentFocus=null\n")
    assert identity == observe(DISPLAY.replace("t34", "t2"))
    for old, new in [("2a u", "ab u"), ("u0", "u10"), ("/.Search", "/.Other"), ("w=1080", "w=800"),
                     ("ROTATION_0", "ROTATION_180")]:
        changed = observe(DISPLAY.replace(old, new))
        assert changed and changed != identity


@pytest.mark.parametrize("dump", [
    DISPLAY.replace(PACKAGE, "com.other.app"), DISPLAY.replace(FOCUS, "mCurrentFocus=null"),
    DISPLAY.replace(FOCUS, "mCurrentFocus=Window{1a u0 Private Dialog Title}"),
    DISPLAY.replace(FOCUS, "mCurrentFocus=Window{1a u0 NotificationShade}"),
    DISPLAY.replace(APP, APP.replace(".Search", ".Other")), DISPLAY.replace(APP, "mFocusedApp=null"),
    APP.replace(PACKAGE, "com.other.app"), DISPLAY + FOCUS,
    DISPLAY.replace("mTopFocusedDisplayId=0", "mTopFocusedDisplayId=1"),
    DISPLAY + "Display: mDisplayId=1\n" + FOCUS,
])
def test_conflicting_focus_is_explicit(dump):
    assert observe(dump) == b""


def test_unsupported_window_service_and_window_titles_do_not_supply_an_identity():
    assert observe("Permission Denial: private-detail\n") is None
    assert observe(APP) is None
    assert observe(FOCUS)  # Older single-display report, without geometry or focused app.
    assert observe(FOCUS + "\n  mFocusedApp=vendor-format") == observe(FOCUS)
    assert b"private" not in filtered(DISPLAY + "mCurrentFocus=Window{55 u0 private dialog title}\n")
    adb = Mock(spec=ADB)
    adb.command.side_effect = DeviceError("unsupported")
    assert MobileRuntime(adb).foreground_window(PACKAGE) is None
    assert adb.assert_connected.call_count == 2


@pytest.mark.parametrize("error", [DeviceOffline, DeviceUnauthorized])
def test_disconnection_during_a_window_read_is_propagated(error):
    adb = Mock(spec=ADB)
    adb.command.side_effect = error("unavailable")
    with pytest.raises(error):
        MobileRuntime(adb).foreground_window(PACKAGE)
