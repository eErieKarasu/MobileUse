"""No devices, sockets, hosted models or user configuration."""
import json
from queue import Queue
import struct
from threading import Event
from time import monotonic
from unittest.mock import Mock
from uuid import uuid4

import av
import httpx
from PIL import Image
import pytest

from core.settings import ModelSettings, PhoneLiveSettings
from mobile.video import VideoSample, decode_samples
from models.live import ChatObserver, RealtimeObserver, Scene
from models.remote import RemoteVisionModel
from phone_agent.conversation import ChatError, ChatManager
from phone_agent.live import LiveSession
from phone_agent.loop import ChatControl, ChatHalted, PhoneChat
from test_dashboard_chat import await_status
from test_phone_chat_runtime import Device, frame, make_decision, run
from test_phone_goal_loop import INPUT_REVIEW, scripted


def packet(kind, data, pts=0):
    return struct.pack(">BIQ", kind, len(data), pts) + data


def encoded(color, size=(96, 128)):
    encoder = av.CodecContext.create("libx264", "w")
    encoder.width, encoder.height = size
    encoder.pix_fmt = "yuv420p"
    encoder.options = {"tune": "zerolatency", "preset": "ultrafast"}
    sample = av.VideoFrame.from_image(Image.new("RGB", size, color))
    data = b"".join(bytes(pkt) for pkt in [*encoder.encode(sample), *encoder.encode(None)])
    split = data.index(b"\x00\x00\x01\x65")
    return packet(0, data[:split]), packet(1, data[split:], 42)


class Stream:
    def __init__(self):
        self.queue = Queue()
        self.closed = Event()
        self.paint("white")

    def paint(self, color):
        for part in encoded(color):
            self.queue.put(part)

    def frames(self):
        yield from iter(self.queue.get, None)

    def close(self):
        self.closed.set()
        self.queue.put(None)


def test_video_decodes_annex_b_and_resets_after_rotation():
    one, two, three = list(decode_samples([packet(2, b"skip"), *encoded("white"),
                                           *encoded("white"), *encoded("black", (128, 96))]))
    assert one.image.size == (96, 128) and three.image.size == (128, 96)
    assert not two.changed(one) and three.changed(two)
    assert one.jpeg().startswith(b"\xff\xd8")
    assert VideoSample(monotonic(), Image.new("RGB", (96, 128), "blue")).changed(one)
    with pytest.raises(ValueError):
        list(decode_samples([packet(0, b"truncated")[:-1]]))


def session(*, budget=10):
    control = ChatControl()
    video, observer, changed = Stream(), Mock(), Event()
    observer.poll.return_value = None
    observer.push.side_effect = lambda n, jpeg, timeout: (n, Scene(
        summary="目标可见" if n > 1 else "列表顶部", pause_scroll=n > 1))
    def progress(frames, observations):
        if observations > 1:
            changed.set()
    live = LiveSession(PhoneLiveSettings(interval_seconds=.25, max_frames=budget),
                       control, lambda: video, lambda: observer, progress, timeout=3)
    return PhoneChat("浏览列表，找到目标时停止", [], control, pytest.fail,
                     on_step=lambda step: None, live=live), video, observer, changed


def swipe():
    return make_decision("swipe", "往下浏览。", {"x1": 500, "y1": 800, "x2": 500, "y2": 200, "duration": 380},
                         expected_change="下一项出现。")


def test_observes_during_dispatch_and_uses_new_facts_on_next_plan():
    chat, video, observer, changed = session()
    device = Device()

    def send(**args):
        assert device.held
        device.calls.append(args)
        video.paint("blue")
        assert changed.wait(3), "observer must not wait for input completion"
        device.screen = frame("blue")

    device.swipe = send
    model = scripted([swipe(), make_decision("finish", "目标出现在列表中。", observed_effect=dict(
        number=1, outcome="matched", evidence="目标出现在新页面中。"))], [INPUT_REVIEW])
    result = run(device, model, chat)
    assert result["status"] == "completed" and len(device.calls) == 1
    first, second = [c.args[1]["live_observations"] for c in model.decide.call_args_list]
    assert len(first) == 1 and second[-1]["summary"] == "目标可见"
    assert "live_observations" not in model.review.call_args.args[2]
    assert video.closed.is_set() and not device.held
    observer.close.assert_called_once()


def test_match_while_guard_busy_invalidates_proposed_swipe():
    chat, video, _, changed = session()
    device = Device()
    device.swipe = pytest.fail

    def review(*args):
        video.paint("red")
        assert changed.wait(3)
        return INPUT_REVIEW

    model = scripted([swipe(), make_decision("stop", "先核对列表。")], review)
    assert run(device, model, chat)["status"] == "stopped"
    assert "实时观察" in model.decide.call_args.args[1]["feedback"]
    assert not device.calls


@pytest.mark.parametrize("cause,message", [("budget", "上限"), ("lost", "中断"), ("stop", "已停止")])
def test_live_failure_fences_late_input_and_releases_stream(cause, message):
    chat, video, observer, _ = session(budget=1)
    with pytest.raises(ChatHalted, match=message):
        with chat.control.observe_live(chat.live, monotonic() + 5):
            if cause == "stop":
                chat.control.stop()
            else:
                if cause == "lost":
                    video.close()
                else:
                    video.paint("red")
                assert chat.live.done.wait(2)
            chat.control.dispatch(pytest.fail)
    assert video.closed.is_set()
    assert observer.push.call_count == 1


def test_live_transport_failure_never_degrades_to_standard():
    chat, video, observer, _ = session()
    observer.push.side_effect = RuntimeError("private data")
    device = Device()
    with pytest.raises(ChatHalted, match="Live 视觉服务") as err:
        run(device, Mock(), chat)
    assert "private" not in str(err.value)
    assert not device.calls and video.closed.is_set() and not device.held


def test_realtime_sends_images_while_waiting_and_keeps_bounded_context():
    socket = Mock()
    observer = RealtimeObserver(socket, "找目标")
    for n in range(1, 8):
        observer.push(n, b"sample", 2)
    socket.recv.return_value = json.dumps({"type": "response.done", "response": {
        "status": "completed", "output": [{"type": "message", "content": [{"type": "output_text",
            "text": '{"summary":"列表","pause_scroll":false}'}]}]}})
    assert observer.poll()[0] == 1
    assert observer.poll()[0] == 7
    events = [json.loads(c.args[0]) for c in socket.send.call_args_list]
    assert len([e for e in events if e["type"] == "conversation.item.create"]) == 7
    assert len([e for e in events if e["type"] == "conversation.item.delete"]) == 3
    requests = [e["response"] for e in events if e["type"] == "response.create"]
    assert len(requests) == 2 and requests[-1]["output_modalities"] == ["text"]
    assert [item["id"] for item in requests[-1]["input"][1:]] == [f"frame_{n}" for n in range(4, 8)]
    assert "audio" not in str(events) and "tools" not in str(events)


def test_chat_observer_only_sends_visual_context(monkeypatch):
    def handle(request):
        body = json.loads(request.content)
        assert body["response_format"]["json_schema"]["name"] == "Scene"
        parts = body["messages"][-1]["content"]
        assert parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
        assert "tools" not in body
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": '{"summary":"列表","pause_scroll":false}'}}]})
    monkeypatch.setenv("TEST_LIVE_KEY", "offline")
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        model = RemoteVisionModel(ModelSettings(name="demo", api_key_env="TEST_LIVE_KEY"), client)
        assert ChatObserver(model, "浏览").push(1, b"sample", 2)[1].summary == "列表"


def test_live_turn_metadata_is_scoped_and_stop_ignores_late_events(tmp_path):
    entered = Event()
    calls = []

    def execute(config, goal, history, control, publish, **kwargs):
        calls.append(kwargs)
        if "on_live" in kwargs:
            kwargs["on_live"](3, 2)
            entered.set()
            control.wait(3)
        return {"status": "completed", "reason": "已完成"}

    manager = ChatManager(tmp_path / "unused", run=execute)
    body = dict(request_id=str(uuid4()), text="找目标", mode="live")
    for invalid in (body, dict(body, mode="unknown")):
        with pytest.raises(ChatError):
            manager.start(invalid)
    body["expected_serial"] = "one"
    manager.start(body)
    assert entered.wait(2) and calls[0]["live"]
    assert manager.snapshot("two")["execution"] is None
    assert manager.start(body)["execution"]["live"] == {"frames": 3, "observations": 2}
    with pytest.raises(ChatError):
        manager.start(dict(body, mode="standard"))
    stopped = manager.stop({"turn_id": body["request_id"]})
    calls[0]["on_live"](9, 9)
    assert stopped == manager.snapshot()
    manager.start(dict(request_id=str(uuid4()), text="标准", expected_serial="one"))
    assert "live" not in await_status(manager, "completed")["execution"]
    assert "live" not in calls[1]


def test_dashboard_to_gateway_live_uses_selected_device_and_observer_is_read_only(tmp_path, monkeypatch):
    from phone_agent import service

    config = tmp_path / "config.yaml"
    config.write_text("model:\n  name: test-vision\n  api_key_env: TEST_PHONE_LIVE\n"
                      "  coordinate_space: normalized_1000\nlimits:\n  settle_seconds: 0\n")
    monkeypatch.setenv("TEST_PHONE_LIVE", "offline")
    video, device = Stream(), Device()
    events = []
    def handle(request):
        body = json.loads(request.content)
        name = body["response_format"]["json_schema"]["name"]
        context = json.loads(body["messages"][1]["content"][0]["text"])
        events.append(name)
        if name == "Scene":
            assert context["goal"] == "浏览列表"
            raw = '{"summary":"顶部","pause_scroll":false}'
        elif "candidate" in context:
            assert "live_observations" not in context
            raw = INPUT_REVIEW.raw
        else:
            assert context["live_observations"][-1]["summary"] == "顶部"
            raw = (make_decision("finish", "已向下浏览一屏。", observed_effect=dict(
                number=1, outcome="matched", evidence="第二页列表可见。")) if device.calls else swipe()).raw
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": raw}}]})

    def open_video(adb):
        assert adb.serial == "fake-serial" and device.held
        return video

    def send(**args):
        device.calls.append(args)
        device.screen = frame("blue")

    device.swipe = send
    monkeypatch.setattr(service, "MobileRuntime", lambda adb: device)
    monkeypatch.setattr(service, "RemoteVisionModel", lambda cfg:
        RemoteVisionModel(cfg, httpx.Client(transport=httpx.MockTransport(handle))))

    def execute(*args, **kwargs):
        return service.run_configured_chat(*args, **kwargs, live_video=open_video,
                                           resolve_device=lambda adb: "fake-serial")

    chat = ChatManager(config, run=execute)
    chat.start(dict(request_id=str(uuid4()), text="浏览列表", mode="live", expected_serial="fake-serial"))
    result = await_status(chat, "completed")
    assert result["execution"]["live"] == {"frames": 1, "observations": 1}
    assert events[0] == "Scene" and events.count("Scene") == 1
    assert len(device.calls) == 1 and video.closed.is_set() and not device.held


def test_wait_uses_local_video_not_repeated_screencap():
    chat, video, observer, _ = session()
    with chat.control.observe_live(chat.live, monotonic() + 5):
        before = frame("white")
        video.paint("black")
        start = monotonic()
        chat.live.wait_for_change(before, 3)
        assert monotonic() - start < 2


def test_stop_during_slow_observation_drops_late_response():
    chat, video, observer, _ = session()
    pending, resume, closed = Event(), Event(), Event()
    def respond(n, data, timeout):
        if n == 2:
            pending.set()
            resume.wait(3)
        return n, Scene(summary="目标", pause_scroll=False)
    observer.push.side_effect = respond
    observer.close.side_effect = closed.set
    with pytest.raises(ChatHalted, match="已停止"):
        with chat.control.observe_live(chat.live, monotonic() + 5):
            video.paint("red")
            assert pending.wait(2)
            chat.control.stop()
            assert video.closed.is_set()
            resume.set()
            assert closed.wait(2)
            assert chat.live.observations == 1
