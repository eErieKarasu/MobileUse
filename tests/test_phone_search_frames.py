"""Exercise search input and submit while device frames are changing."""
import io
from unittest.mock import Mock

import pytest
from PIL import Image, ImageDraw, ImageFont

from core.schemas import TargetBounds
from mobile.adb import ADB
from mobile.device import MobileRuntime
from perception.screenshot import Screenshot
from phone_agent.control import ChatHalted
from phone_agent.search_visual import SEARCH_FOCUS_REVIEW, SEARCH_FORM_REVIEW
from phone_agent.verification import GOAL_REVIEW
from test_mobile_search_editor import SERVICE, filtered
from test_phone_search import QUERY
from test_phone_search_loop import SearchPhone, execute
from test_phone_verification import goal_review


def snapshot(image):
    out = io.BytesIO()
    image.save(out, format="PNG")
    return Screenshot.from_png(out.getvalue())


def scene(scale=1, *, clock="12:36", speed="23.3K/s", caret=False):
    def bounds(x, y, w, h):
        return TargetBounds(left=x * scale, top=y * scale, right=(x + w) * scale - 1,
                            bottom=(y + h) * scale - 1)

    image = Image.new("RGB", (360 * scale, 760 * scale), "white")
    draw = ImageDraw.Draw(image)
    field, button = bounds(16, 40, 250, 42), bounds(277, 40, 60, 42)
    font = ImageFont.load_default(size=11 * scale)
    draw.text((8 * scale, 5 * scale), clock, fill="#333333", font=font)
    draw.text((237 * scale, 5 * scale), speed, fill="#333333", font=font)
    draw.rectangle((field.left, field.top, field.right, field.bottom), outline="#888888", width=scale)
    draw.rectangle((button.left, button.top, button.right, button.bottom), fill="#4771ca")
    draw.rectangle((0, 480 * scale, image.width, image.height), fill="#dedede")
    if caret:
        draw.rectangle((26 * scale, 50 * scale, 28 * scale - 1, 71 * scale - 1), fill="#297ace")
    return image, field, button


def _review_form(device, context):
    from test_phone_search_recovery import form_review

    binding = context["_model_binding"]
    assert binding is (SEARCH_FORM_REVIEW if device.value else SEARCH_FOCUS_REVIEW)
    assert ("submit_bounds" in binding.guard_response_schema.model_fields) == bool(device.value)
    return form_review(device, before_input=context["before_input"], contents="entered_text" if device.value else "empty")


@pytest.mark.parametrize(("field_id", "expected_input_frames"), [("search_input", 0), ("field_1", 1)])
def test_native_receiver_needs_no_recapture_before_paste(field_id, expected_input_frames):
    device = SearchPhone(ime=False, submit=True)
    device.field_id = field_id
    device.field = TargetBounds(left=5, top=10, right=104, bottom=69)
    device.submit_box = TargetBounds(left=116, top=11, right=214, bottom=69)
    device.search_editor_state = lambda package: "multiline"
    device.tap = device.tap_ui_target
    steps = []
    model = Mock()
    input_frames = []

    def screenshot():
        image = Image.new("RGB", (360, 760), "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle(tuple(device.field.model_dump().values()), outline="#aaaaaa")
        draw.text((123, 28), "Search", fill="#333333")
        if device.value:
            draw.text((12, 28), "Query", fill="#333333")
        else:
            input_frames.append(device.page)
        return snapshot(image)

    def review(screen, candidate, context, timeout):
        if context["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results" and device.calls == ["text", "button"]
            return goal_review()
        return _review_form(device, context)

    device.screenshot = screenshot
    model.review.side_effect = review
    result = execute(device, f"搜索{QUERY}", model, steps)
    assert result["status"] == "completed" and steps[-1]["status"] == "verified"
    assert len(input_frames) == expected_input_frames
    model.decide.assert_not_called()


@pytest.mark.parametrize("changed", ["covered button", "different window"])
def test_an_opaque_submit_target_must_still_belong_to_the_reviewed_window(changed):
    # The opaque-device fixture builds its search form with scene() above.
    from test_phone_search_recovery import OpaqueSearchPage, execute as run_opaque

    device = OpaqueSearchPage()
    window = b"original-window"
    device.foreground_window = lambda package: window
    steps = []

    def review(screen, candidate, context, timeout):
        nonlocal window
        reply = _review_form(device, context)
        if device.value:
            # Change the device after the submit reviewer received its frame.
            if changed == "covered button":
                ImageDraw.Draw(device.surface).rectangle(tuple(device.submit_box.model_dump().values()), fill="white")
            else:
                window = b"dialog-in-same-app"
        return reply

    with pytest.raises(ChatHalted):
        run_opaque(device, review, steps)
    assert device.calls == ["open", "text"] and not device.held
    assert "点击搜索按钮" not in steps[-1].get("receipts", [])


@pytest.mark.parametrize("switch_editor", [False, True])
def test_opaque_focus_review_binds_the_started_connection_in_the_same_window(switch_editor):
    from test_phone_search_recovery import OpaqueSearchPage, execute as run_opaque

    device = OpaqueSearchPage()
    device.foreground_window = lambda package: b"same-window"
    adb = Mock(spec=ADB)
    report = SERVICE.replace("0x80001", "0x20001")
    adb.command.return_value = filtered(report)
    read_editor = MobileRuntime(adb).search_editor_snapshot
    device.search_editor_snapshot = lambda package: read_editor(package) if device.page == "input" else (None, None, None)
    steps = []

    def review(screen, candidate, context, timeout):
        if context["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results"
            return goal_review()
        assert context["system_search_editor"] == "multiline"
        assert "459b" not in repr(context)
        if not device.value and switch_editor:
            # The app, window, field type and screenshot are identical. A different
            # input connection now receives text from the IME.
            adb.command.return_value = filtered(report.replace("Connection@459b", "Connection@49ac"))
        return _review_form(device, context)

    if switch_editor:
        with pytest.raises(ChatHalted):
            run_opaque(device, review, steps)
        assert device.calls == ["open"]
        assert not {"输入搜索词", "点击搜索按钮"}.intersection(steps[-1].get("receipts", []))
    else:
        assert run_opaque(device, review, steps)[0]["status"] == "completed"
        assert device.calls == ["open", "text", "submit"]
    assert not device.held
    assert all(identity not in repr(steps) for identity in ("459b", "49ac"))
