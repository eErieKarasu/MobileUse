"""Replay the dashboard HTTP and mirror wiring without a listener, device, or model."""
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw
import pytest

from dashboard import server as dashboard
from mobile.adb import ADB
from mobile.device import MobileRuntime
from phone_agent import service
from phone_agent.control import ChatControl
from phone_agent.verification import GOAL_REVIEW
from test_dashboard_chat import await_status
from test_mobile_ime_search import ACTIVITIES, DUMP_WINDOWS, KEYBOARD, snapshot
from test_mobile_search_editor import SERVICE, filtered
from test_phone_search_acceptance import start_dashboard
from test_phone_search_frames import snapshot as screenshot
from test_phone_search_loop import SearchPhone
from phone_search_plan import search_turn
from test_phone_search_recovery import OpaqueSearchPage, QUERY, form_review
from test_phone_ui_tree import PKG, button, tree
from test_phone_verification import goal_review


def chat_request(server, path, body=None):
    payload = json.dumps(body).encode() if body is not None else b""
    method = "POST" if body is not None else "GET"
    headers = (f"{method} /api/chat{path} HTTP/1.1\r\nHost: localhost:80\r\nOrigin: http://localhost\r\n"
               f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n")
    output = bytearray()
    connection = SimpleNamespace(makefile=lambda *_: BytesIO(headers.encode() + payload),
                                 sendall=output.extend, settimeout=lambda _: None)
    dashboard.MonitorHandler(connection, ("127.0.0.1", 12345), server)
    head, data = output.split(b"\r\n\r\n", 1)
    assert head.split()[1] == (b"202" if method == "POST" else b"200"), bytes(output)
    return json.loads(data)


@pytest.mark.parametrize(("heading", "status"), [("No results for coast", "completed"), ("Suggestions", "stopped")])
def test_dashboard_multiwindow_keyboard_search_outcome(tmp_path, monkeypatch, heading, status):
    device = SearchPhone(value="previous")
    serial = device.adb.serial
    adb = Mock(spec=ADB, serial=serial)
    runtime = MobileRuntime(adb)
    result_image = Image.new("RGB", (200, 200), "white")
    ImageDraw.Draw(result_image).text((10, 40), heading, fill="black")
    result_screen = screenshot(result_image)
    reads = []

    def command(*args):
        if args == DUMP_WINDOWS:
            reads.append(device.value)
            windows = snapshot(package=PKG, query=device.value)
            field = windows.find(".//window[@type='TYPE_APPLICATION']/hierarchy/node")
            field.set("bounds", "[0,0][63,25]")
            # An overlay covers the app submit button while leaving the keyboard search key exposed.
            hierarchy = windows.find(".//window[@type='TYPE_APPLICATION']/hierarchy")
            hierarchy.append(button("搜索", package=PKG, bounds="[66,0][99,25]"))
            ET.SubElement(windows.find("display"), "window", type="TYPE_SYSTEM", layer="3",
                          focused="false", bounds="[67,0][99,25]")
            field.set("resource-id", f"{PKG}:id/search_input")
            return ET.tostring(windows)
        if args == ACTIVITIES:
            return f"topResumedActivity=ActivityRecord x {PKG}/.Main".encode()
        if args == ("shell", "input", "tap", "85", "180"):
            assert device.held and device.value == "coast"
            device.calls.append("keyboard search")
            device.page = "results"
            device.screen = result_screen
            return b""
        assert args[0] == "exec-out" and args[1].startswith("dumpsys input_method")
        return filtered(SERVICE)

    adb.command.side_effect = command
    device.read_ui_tree = lambda: tree(button("搜索", package=KEYBOARD))
    device.search_editor_snapshot = runtime.search_editor_snapshot
    device.has_ime_search = runtime.has_ime_search
    device.read_ime_search_editor = runtime.read_ime_search_editor
    device.read_focused_app_editor = runtime.read_focused_app_editor
    device.prepare_bound_ime_search = runtime.prepare_bound_ime_search

    def paste(value, *, select_all):
        assert device.held and select_all and value == "coast"
        device.calls.append("replace")
        device.value = value

    guard = Mock()

    def review(screen, candidate, context, timeout):
        assert context["_model_binding"] is GOAL_REVIEW
        assert context["expected_foreground_package"] == PKG and "空结果" in context["goal_check"]["success_criteria"]
        assert screen.png == result_screen.png and device.page == "results"
        if heading == "Suggestions":
            return goal_review("replan", "当前仅显示联想词。")
        return goal_review(reason="已看到原词和明确的空结果页。")

    guard.review.side_effect = review
    monkeypatch.setattr(service, "ADB", lambda *_: adb)
    monkeypatch.setattr(service, "MobileRuntime", lambda _: device)
    turn_model = search_turn(device, Mock(), guard, query="coast")
    monkeypatch.setattr(service, "RemoteVisionModel", lambda _: turn_model)
    monkeypatch.setattr(ChatControl, "wait", lambda control, seconds: control.check())
    monkeypatch.setattr(ThreadingHTTPServer, "__init__", lambda self, *args: None)
    monkeypatch.setattr(dashboard, "task_bindings", lambda **kwargs: [])
    config = tmp_path / "config.yaml"
    config.write_text("model:\n  name: offline\nlimits:\n  settle_seconds: 0\n")
    hub = SimpleNamespace(selected=serial, detached=False, resolve=lambda _: serial)
    server = dashboard.MonitorServer(("localhost", 80), SimpleNamespace(root=tmp_path), tmp_path,
                                     config_path=config, device_hub=hub, launcher=Mock())
    server.server_port = 80
    session = SimpleNamespace(managed_serial=serial, control_token=None, attached=True, stream=SimpleNamespace(text=paste))
    monkeypatch.setattr(server.mirror, "_session", session)

    turn = str(uuid4())
    request = {"request_id": turn, "text": "搜索“coast”", "expected_serial": serial}
    try:
        assert chat_request(server, "/messages", request)["turn_id"] == turn
        await_status(server.chat, status)
        result = chat_request(server, f"?serial={serial}&turn={turn}")
        step, = result["execution"]["steps"]
        assert result["status"] == status and result["execution"]["id"] == turn
        assert step["status"] == ("verified" if status == "completed" else "unverified")
        assert step["receipts"] == ["全选并粘贴搜索词", "使用键盘搜索"]
        assert chat_request(server, "/messages", request)["status"] == status
        assert device.calls == ["replace", "keyboard search"] and not device.held
        assert reads[0] == "previous" and reads[-1] == "coast"
        assert guard.review.call_count == (1 if status == "completed" else 2)
        guard.decide.assert_not_called()
    finally:
        server.chat.shutdown()


@pytest.mark.parametrize("second_read", ["exact", "unclear", "another field", "another window", "another connection"])
def test_dashboard_only_rereads_after_unclear_visual_readback(tmp_path, monkeypatch, second_read):
    device, planner, guard = OpaqueSearchPage(), Mock(), Mock()
    window, connection = b"initial window", b"initial connection"
    device.foreground_window = lambda _: window
    device.search_editor_snapshot = lambda _: ("text", None, connection) if device.page == "input" else (None, None, None)
    reads = []

    def review(screen, candidate, request, timeout):
        nonlocal window, connection
        if request["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results" and device.value == QUERY
            return goal_review(reason="已看到原词和结果列表。")
        assert QUERY not in repr(request) and QUERY not in repr(candidate)
        if request["before_input"]:
            assert not device.value
            return form_review(device, before_input=True)
        assert device.value == QUERY and device.calls == ["open", "text"]
        reads.append(screen)
        if len(reads) == 1:
            if second_read == "another window":
                window = b"new window"
            if second_read == "another connection":
                connection = b"new connection"
            return form_review(device, contents="unclear", field_value=None)
        if second_read == "unclear":
            return form_review(device, contents="unclear", field_value=None)
        if second_read == "another field":
            return form_review(device, field_bounds=dict(left=10, top=200, right=240, bottom=275))
        return form_review(device)

    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda c, _: c.check(), 3)
    result = replay.finished.result(timeout=5)
    completed = second_read == "exact"
    status = "completed" if completed else "stopped"
    assert result["status"] == status, result["reason"]
    step = await_status(replay.chat, status)["execution"]["steps"][-1]
    assert device.calls == ["open", "text"] + (["submit"] if completed else [])
    assert step["receipts"][-1] == ("点击搜索按钮" if completed else "输入搜索词")
    assert QUERY not in repr(step)
    allowed_checks = (1, 2) if second_read in {"another window", "another connection"} else (2,)
    assert len(reads) in allowed_checks
    planner.decide.assert_not_called()
