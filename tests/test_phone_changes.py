"""Exercise event wakes, polling, cancellation and the lifetime of the ADB event stream."""
from contextlib import contextmanager, nullcontext
from io import BytesIO
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mobile.adb import ADB
from phone_agent.changes import watch_changes
from phone_agent.control import ChatControl, ChatHalted
from phone_agent.loop import PhoneChat
from core.settings import Settings
from tasks.runner import run_tasks
from test_phone_app_open import AppDevice, GOAL, PACKAGE


def test_event_during_app_dispatch_wakes_recheck_and_cannot_verify_by_itself():
    device = AppDevice(opened="transition.app")
    signal = Event()
    active = []

    @contextmanager
    def watch():
        active.append(True)
        try:
            yield signal
        finally:
            active.pop()

    def launch(package):
        assert active
        device.calls.append(("launch", package))
        signal.set()

    signal_wait = Mock(wraps=signal.wait)
    signal.wait = signal_wait
    reads = []
    def foreground():
        if device.calls:
            reads.append(True)
            return PACKAGE if len(reads) == 2 else "transition.app"
        return device.foreground

    device.watch_ui_events, device.launch_app, device.foreground_package = watch, launch, foreground
    device.screenshot = Mock(side_effect=AssertionError("Unexpected visual fallback"))
    chat = PhoneChat(GOAL, [], ChatControl(), pytest.fail, on_step=lambda step: None)
    result, = run_tasks(device, None, None, Settings(), phone_chat=chat)
    assert result["status"] == "completed"
    signal_wait.assert_called_once()
    assert len(reads) == 2 and len(device.calls) == 1 and not active


def test_queued_event_immediately_wakes_a_fresh_probe():
    signal, control = Event(), ChatControl()
    @contextmanager
    def watch():
        yield signal
    device = SimpleNamespace(watch_ui_events=watch)
    with watch_changes(device, control, lambda: 10) as changes:
        signal.set()
        probe = Mock(side_effect=[False, "new window"])
        signal.wait = Mock(wraps=signal.wait)
        assert changes.wait_until(probe, interval=2) == "new window"
        signal.wait.assert_called_once()
        assert not signal.is_set() and probe.call_count == 2


def test_no_signal_falls_back_to_bounded_read_only_probes():
    control = ChatControl()
    control.wait = Mock()
    probe = Mock(return_value=False)
    with watch_changes(object(), control, lambda: 10) as changes:
        assert changes.wait_until(probe, timeout=0.2, interval=0.1) is None
        assert probe.call_count == 3 and control.wait.call_count == 2
        for call in control.wait.call_args_list:
            assert 0 < call.args[0] <= 0.1


def test_multiple_early_events_still_leave_a_native_read_at_the_deadline(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("phone_agent.changes.monotonic", lambda: clock[0])
    signal = Event()
    notifications = iter([.05, .1, .15])
    next_hint = next(notifications, None)

    def wait(seconds):
        nonlocal next_hint
        if next_hint is not None and next_hint <= clock[0] + seconds:
            clock[0] = next_hint
            next_hint = next(notifications, None)
            return True
        clock[0] += seconds
        return False

    reads = []
    def probe():
        reads.append(clock[0])
        return "expected text" if clock[0] >= 1 else None

    signal.wait = wait
    with watch_changes(SimpleNamespace(watch_ui_events=lambda: nullcontext(signal)),
                       ChatControl(), lambda: 10) as changes:
        assert changes.wait_until(probe, timeout=1, interval=1) == "expected text"
    assert reads == pytest.approx([0, .05, .1, .15, 1])


def test_render_wait_cannot_be_shortened_by_a_queued_android_notification():
    control, signal = ChatControl(), Event()
    control.wait = Mock()
    signal.set()
    with watch_changes(SimpleNamespace(watch_ui_events=lambda: nullcontext(signal)), control, lambda: 10) as changes:
        changes.wait(.4)
    control.wait.assert_called_once_with(.4)
    assert signal.is_set()


def test_cancellation_while_waiting_on_an_event_releases_subscription():
    control, signal = ChatControl(), Event()
    released = []
    @contextmanager
    def watch():
        try:
            yield signal
        finally:
            released.append(True)
    def wake_and_cancel(seconds):
        control.request_stop()
        return True
    def remaining():
        control.check()
        return 10
    signal.wait = wake_and_cancel
    probe = Mock(return_value=False)
    with pytest.raises(ChatHalted), watch_changes(SimpleNamespace(watch_ui_events=watch), control, remaining) as changes:
        changes.wait_until(probe)
    probe.assert_called_once()
    assert released


def test_adb_stream_filters_window_tags_for_only_the_selected_device_and_closes(monkeypatch):
    process = Mock(stdout=BytesIO(b"--------- beginning of events\nI/input_focus( 12): payload\n"))
    process.poll.return_value = None
    start = Mock(return_value=process)
    monkeypatch.setattr("mobile.adb.subprocess.Popen", start)
    with ADB("/test/adb", "chosen").watch_ui_events() as signal:
        assert signal.wait(1)
    command, = start.call_args.args
    assert command[:6] == ["/test/adb", "-s", "chosen", "logcat", "-b", "events"]
    assert "*:S" in command and "input_focus:I" in command
    assert process.stdout.closed
    process.terminate.assert_called_once()
    process.wait.assert_called_once()


def test_unavailable_event_stream_retains_polling(monkeypatch):
    monkeypatch.setattr("mobile.adb.subprocess.Popen", Mock(side_effect=OSError))
    with ADB(serial="chosen").watch_ui_events() as signal:
        assert signal is None
