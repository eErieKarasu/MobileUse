"""No devices, sockets, hosted models or user configuration."""
import json
from queue import Queue
import struct
from threading import Event, Thread
from time import monotonic
from unittest.mock import Mock
from uuid import uuid4

import av
import httpx
from PIL import Image
import pytest

from core.settings import Limits, ModelSettings, PhoneLiveSettings, Settings
from mobile.video import VideoSample, decode_samples
from models.live import RealtimePlanner
from models.base import ModelResponseError
from phone_agent.decisions import PHONE_MODEL
from tasks.runner import run_tasks
from models.remote import RemoteVisionModel
from phone_agent.conversation import ChatError, ChatManager
from phone_agent.live import LiveSession
from phone_agent.loop import ChatControl, ChatHalted, PhoneChat
from test_dashboard_chat import await_status
from test_phone_chat_runtime import Device, frame, make_decision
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
        for part in encoded(color, (96, 144)):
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
    def progress(frames, decisions):
        if frames > 1:
            changed.set()
    live = LiveSession(PhoneLiveSettings(interval_seconds=.25, max_frames=budget),
                       control, lambda: video, lambda: observer, progress, timeout=3)
    return PhoneChat("浏览列表，找到目标时停止", [], control, pytest.fail,
                     on_step=lambda step: None, live=live), video, observer, changed


def run(device, model, chat, space="normalized_1000"):
    settings = Settings(limits=Limits(max_steps=5, settle_seconds=0),
                        model=ModelSettings(coordinate_space=space))
    result, = run_tasks(device, model, model, settings, phone_chat=chat)
    return result


def swipe():
    return make_decision("swipe", "往下浏览。", {"x1": 500, "y1": 800, "x2": 500, "y2": 200, "duration": 380},
                         expected_change="下一项出现。")


def test_streams_during_input_and_plans_directly_without_an_observer_call():
    chat, video, observer, changed = session()
    device = Device()

    def send(**args):
        assert device.held
        device.calls.append(args)
        video.paint("blue")
        assert changed.wait(3), "observer must not wait for input completion"
        device.screen = frame("blue")

    device.swipe = send
    device.screenshot = Mock(wraps=device.screenshot)
    observer.request.side_effect = [swipe(), make_decision("finish", "目标出现在列表中。", observed_effect=dict(
        number=1, outcome="matched", evidence="目标出现在新页面中。"))]
    model = scripted([], [INPUT_REVIEW])
    result = run(device, model, chat)
    assert result["status"] == "completed" and len(device.calls) == 1
    assert observer.request.call_count == 2 and observer.push.call_count == 2
    assert device.screenshot.call_count == 3
    assert observer.request.call_args.args[1]["pending_observation"]["number"] == 1
    model.review.assert_called_once()
    model.decide.assert_not_called()
    assert video.closed.is_set() and not device.held
    observer.close.assert_called_once()


def test_match_while_guard_busy_invalidates_proposed_swipe():
    chat, video, planner, changed = session()
    device = Device()
    device.swipe = pytest.fail

    def review(*args):
        video.paint("red")
        assert changed.wait(3)
        return INPUT_REVIEW

    planner.request.side_effect = [swipe(), make_decision("stop", "先核对列表。")]
    model = scripted([], review)
    assert run(device, model, chat)["status"] == "stopped"
    assert "实时画面" in planner.request.call_args.args[1]["feedback"]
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
    with pytest.raises(ChatHalted, match="Live 决策服务") as err:
        run(device, Mock(), chat)
    assert "private" not in str(err.value)
    assert not device.calls and video.closed.is_set() and not device.held


def response(meta, decision, *, status="completed", copies=1):
    return json.dumps({"type": "response.done", "response": {
        "status": status, "metadata": meta, "output": [{"type": "function_call", "name": "propose_step",
            "arguments": decision.raw}] * copies}})


def test_realtime_stream_does_not_trigger_inference_and_rejects_stale_response():
    socket = Mock()
    planner = RealtimePlanner(socket)
    planner.push(1, b"sample")
    planner.request(PHONE_MODEL, {"goal": "找目标"}, "normalized_1000", (96, 144), 2)
    first = planner.pending
    for n in range(2, 8):
        planner.push(n, b"sample")
    socket.recv.side_effect = [response(first, swipe())]
    assert planner.poll().raw == swipe().raw
    planner.request(PHONE_MODEL, {"goal": "找目标"}, "normalized_1000", (96, 144), 2)
    stop = make_decision("stop", "停止。")
    socket.recv.side_effect = [response(first, swipe()), response(planner.pending, stop)]
    assert planner.poll().raw == stop.raw
    events = [json.loads(c.args[0]) for c in socket.send.call_args_list]
    assert len([e for e in events if e["type"] == "conversation.item.create"]) == 7
    assert len([e for e in events if e["type"] == "conversation.item.delete"]) == 3
    requests = [e["response"] for e in events if e["type"] == "response.create"]
    assert len(requests) == 2 and requests[-1]["output_modalities"] == ["text"]
    assert requests[0]["tools"][0]["name"] == "propose_step"
    assert requests[0]["tool_choice"] == "required"
    assert requests[0]["metadata"]["frame"] == "1" and requests[1]["metadata"]["frame"] == "7"
    assert [item["id"] for item in requests[-1]["input"][1:]] == [f"frame_{n}" for n in range(4, 8)]
    assert "audio" not in str(events)


@pytest.mark.parametrize("status,copies", [("cancelled", 1), ("completed", 2), ("completed", 0)])
def test_realtime_never_dispatches_an_incomplete_or_ambiguous_proposal(status, copies):
    planner = RealtimePlanner(Mock())
    planner.push(1, b"sample")
    planner.request(PHONE_MODEL, {}, "normalized_1000", (96, 144), 2)
    planner.socket.recv.return_value = response(planner.pending, swipe(), status=status, copies=copies)
    with pytest.raises(ModelResponseError):
        planner.poll()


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
    assert manager.start(body)["execution"]["live"] == {"frames": 3, "decisions": 2, "transport": "chat"}
    with pytest.raises(ChatError):
        manager.start(dict(body, mode="standard"))
    stopped = manager.stop({"turn_id": body["request_id"]})
    calls[0]["on_live"](9, 9)
    assert stopped == manager.snapshot()
    manager.start(dict(request_id=str(uuid4()), text="标准", expected_serial="one"))
    assert "live" not in await_status(manager, "completed")["execution"]
    assert "live" not in calls[1]


def test_dashboard_to_gateway_live_uses_selected_device_without_duplicate_planning(tmp_path, monkeypatch):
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
        if "candidate" in context:
            assert "frame_sequence" not in context
            raw = INPUT_REVIEW.raw
        else:
            assert context["goal"] == "浏览列表"
            assert context["frame_sequence"] == ([1, 2] if device.calls else [1])
            assert body["messages"][1]["content"][-1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
            raw = (make_decision("finish", "已向下浏览一屏。", observed_effect=dict(
                number=1, outcome="matched", evidence="第二页列表可见。")) if device.calls else swipe()).raw
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": raw}}]})

    def open_video(adb):
        assert adb.serial == "fake-serial" and device.held
        return video

    def send(**args):
        device.calls.append(args)
        device.screen = frame("blue")
        video.paint("blue")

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
    assert result["execution"]["live"] == {"frames": 2, "decisions": 2, "transport": "chat"}
    assert len(events) == 3 and events[0] == events[2] and "Scene" not in events
    assert len(device.calls) == 1 and video.closed.is_set() and not device.held


def test_wait_uses_local_video_not_repeated_screencap():
    chat, video, observer, _ = session()
    with chat.control.observe_live(chat.live, monotonic() + 5):
        before = frame("white")
        video.paint("black")
        start = monotonic()
        chat.live.wait_for_change(before, 3)
        assert monotonic() - start < 2


def test_stop_during_slow_decision_drops_late_response():
    chat, video, planner, _ = session()
    pending, resume, closed = Event(), Event(), Event()
    device = Device()
    device.swipe = pytest.fail
    def respond(*args):
        pending.set()
        resume.wait(3)
        return swipe()
    def cancel():
        pending.wait(2)
        chat.control.stop()
        resume.set()
    planner.request.side_effect = respond
    planner.close.side_effect = closed.set
    stopper = Thread(target=cancel)
    stopper.start()
    with pytest.raises(ChatHalted, match="已停止"):
        run(device, Mock(), chat)
    stopper.join(3)
    assert pending.is_set() and video.closed.is_set() and closed.wait(2)
    assert chat.live.decisions == 0 and not device.calls


def test_realtime_can_deliver_motion_during_planning_and_receives_receipts(tmp_path, monkeypatch):
    """Exercise the configured socket rather than the generic planner double."""
    from phone_agent import service
    from websockets.sync import client
    from queue import Empty

    config = tmp_path / "test.yaml"
    config.write_text("model:\n  name: offline\n  api_key_env: TEST_PHONE_LIVE\n"
                      "  coordinate_space: normalized_1000\nphone_live:\n  interval_seconds: 0.25\n"
                      "  realtime:\n    name: offline-rt\n    api_key_env: TEST_PHONE_LIVE\n")
    monkeypatch.setenv("TEST_PHONE_LIVE", "offline")
    video, device = Stream(), Device()
    socket = Mock()
    sent, incoming, proposals, reviews = Event(), Queue(), [], []
    device.screenshot = Mock(wraps=device.screenshot)
    device.read_ui_tree = lambda: None

    def send(raw):
        event = json.loads(raw)
        if event["type"] == "conversation.item.create":
            if len(proposals) == 1:
                sent.set()
        if event["type"] == "response.create":
            request = event["response"]
            proposals.append(request)
            step = swipe() if len(proposals) == 1 else make_decision(
                "finish", "已到下一屏。", observed_effect=dict(number=1, outcome="matched", evidence="下一屏可见。"))
            incoming.put(response(request["metadata"], step))

    def receive(timeout):
        try:
            return incoming.get_nowait()
        except Empty:
            raise TimeoutError from None

    def swipe_device(**kw):
        assert device.held
        device.calls.append(kw)
        video.paint("blue")
        device.screen = frame("blue")
        assert sent.wait(2), "Realtime must receive changed frames before the gesture returns"

    def handle(request):
        content = json.loads(request.content)["messages"][1]["content"]
        reviews.append(json.loads(content[0]["text"]))
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": INPUT_REVIEW.raw}}]})

    socket.send.side_effect = send
    socket.recv.side_effect = receive
    connect = Mock(return_value=socket)
    monkeypatch.setattr(client, "connect", connect)
    device.swipe = swipe_device
    monkeypatch.setattr(service, "MobileRuntime", lambda adb: device)
    monkeypatch.setattr(service, "RemoteVisionModel", lambda cfg:
        RemoteVisionModel(cfg, httpx.Client(transport=httpx.MockTransport(handle))))
    result = service.run_configured_chat(config, "向下浏览列表一屏", [], ChatControl(), pytest.fail,
                                         expected_serial="one", resolve_device=lambda _: "one", live=True,
                                         on_step=lambda _: None, live_video=lambda _: video)
    assert result["status"] == "completed", result
    connect.assert_called_once()
    assert connect.call_args.args == ("wss://api.openai.com/v1/realtime?model=offline-rt",)
    assert len(device.calls) == 1 and len(reviews) == 1 and reviews[0]["candidate"]["move"]["action"] == "swipe"
    assert len(proposals) == 2 and device.screenshot.call_count == 3
    assert "step" in proposals[0]["tools"][0]["parameters"]["properties"]
    context = json.loads(proposals[1]["input"][0]["content"][0]["text"])
    assert context["actions"][0]["move"]["action"] == "swipe"
    assert context["frame_sequence"] == [1, 2]
    assert sent.is_set() and video.closed.is_set()
    socket.close.assert_called_once()


def test_live_pixel_tap_is_rescaled_and_guarded_in_native_space():
    chat, video, planner, _ = session()
    device = Device()
    tap = make_decision("tap", "打开选项", dict(x=48, y=72), tap_purpose="navigation",
                        target_bounds=dict(left=10, top=40, right=86, bottom=100))
    stop = make_decision("stop", "结束。")
    tap.coordinate_space = stop.coordinate_space = "original_pixel"
    planner.request.side_effect = [tap, stop]
    model = scripted([], [INPUT_REVIEW])
    assert run(device, model, chat, "original_pixel")["status"] == "stopped"
    assert device.calls == [(51, 76)]
    checked = model.review.call_args.args[1]
    assert checked.move.args.x == 51 and checked.target_bounds.bottom == 105
    assert planner.request.call_args_list[0].args[3] == (96, 144)


@pytest.mark.parametrize("action", ["tap", "finish"])
def test_changed_screen_during_planning_rejects_input_or_false_completion(action):
    chat, _, planner, _ = session()
    device = Device()
    device.screen = frame("black")
    proposal = (make_decision("tap", "打开", dict(x=500, y=500)) if action == "tap" else
                make_decision("finish", "已经找到目标。"))
    planner.request.side_effect = [proposal, make_decision("stop", "需要确认。")]
    model = scripted([], [])
    result = run(device, model, chat)
    assert result["status"] == "stopped" and not device.calls
    model.review.assert_not_called()
    assert "过期" in planner.request.call_args.args[1]["feedback"]


def test_reused_frame_needs_no_extra_screenshots_or_analysis_while_waiting():
    chat, video, planner, _ = session()
    device = Device()
    device.screenshot = pytest.fail
    planner.request.side_effect = [
        make_decision("wait", "等待加载", {"seconds": .1}, expected_change="内容出现"),
        make_decision("ask", "页面尚未加载。")]
    model = scripted([], [])
    assert run(device, model, chat)["status"] == "stopped"
    assert planner.push.call_count == 1 and planner.request.call_count == 2
    model.decide.assert_not_called()
    model.review.assert_not_called()


def test_realtime_does_not_trust_a_second_action_or_partial_arguments():
    planner = RealtimePlanner(Mock())
    planner.push(1, b"sample")
    planner.request(PHONE_MODEL, {}, "normalized_1000", (96, 144), 2)
    planner.socket.recv.side_effect = [
        json.dumps({"type": "response.function_call_arguments.done", "arguments": swipe().raw}), TimeoutError()]
    assert planner.poll() is None
    planner.socket.recv.side_effect = [response(planner.pending, swipe(), copies=2)]
    with pytest.raises(ModelResponseError):
        planner.poll()


def test_inflight_realtime_swipe_is_discarded_on_transient_motion_without_extra_capture():
    chat, video, _, _ = session()
    device = Device()
    device.screenshot = pytest.fail
    model = scripted([], [])
    socket = Mock()
    chat.live.open_planner = lambda: RealtimePlanner(socket)
    requests = []
    pending = Queue()

    def send(raw):
        event = json.loads(raw)
        if event["type"] == "response.create":
            requests.append(event["response"])
            if len(requests) == 1:
                video.paint("blue")
            else:
                pending.put(response(requests[-1]["metadata"], make_decision("ask", "请确认。")))
        elif event["type"] == "conversation.item.create":
            if event["item"]["id"] == "frame_2":
                video.paint("white")
            elif event["item"]["id"] == "frame_3":
                # The list has bounced back. Comparing just the final pixels would miss it.
                pending.put(response(requests[0]["metadata"], swipe()))

    def receive(timeout):
        if pending.empty():
            raise TimeoutError
        return pending.get_nowait()

    socket.send.side_effect = send
    socket.recv.side_effect = receive
    assert run(device, model, chat)["status"] == "stopped"
    assert [r["metadata"]["frame"] for r in requests] == ["1", "3"]
    assert "实时画面" in json.loads(requests[-1]["input"][0]["content"][0]["text"])["feedback"]
    model.review.assert_not_called()
    assert not device.calls
