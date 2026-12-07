"""Offline replay using non-private features from the second dashboard capture.

The 836x1338 mirror fixture retains the field outline, actual caret, submit
controls and suggestion heading. Each occurrence of the recommendation was
independently reduced to a strip of 35 column-average ink densities. Glyphs,
history, keyboard content, device identifiers and the dashboard were excluded.
The offline reviewer compares those signals. It is not a production recognizer.
"""
import json
from dataclasses import replace
from pathlib import Path
from statistics import correlation, mean
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image, ImageChops, ImageDraw

from core.schemas import TargetBounds
from mobile.adb import ADB
from mobile.device import MobileRuntime
from perception.text import TextSpan
from perception.types import Box
from phone_agent import search_visual
from phone_agent.decisions import PHONE_MODEL
from phone_agent.search_visual import SEARCH_FOCUS_REVIEW
from phone_agent.verification import GOAL_REVIEW
from test_dashboard_chat import await_status
from test_mobile_search_editor import SERVICE, filtered
from test_phone_chat_runtime import guard_verdict
from test_phone_search_acceptance import (VisualEntry, check_form_phase, entry_plan, focus_review,
                                         landscape_entry_plan, landscape_feed_frame, start_dashboard)
from test_phone_search_frames import snapshot
from test_phone_search_recovery import QUERY, form_review
from test_phone_ui_tree import PKG, button, editor, tree, view
from test_phone_verification import goal_review


GOAL = "打开小红书，搜索海边正常穿搭。"
FIXTURE = Path(__file__).with_name("fixtures") / "phone-search" / "redacted-form.png"
FIELD = TargetBounds(left=55, top=51, right=707, bottom=103)
SUBMIT = TargetBounds(left=748, top=51, right=822, bottom=103)
KEY = (661, 1216, 829, 1295)
CARET = (73, 68, 76, 88)
PRIVATE = "private-keyboard-canary"


class IncidentPhone(VisualEntry):
    def __init__(self, condition):
        super().__init__()
        self.condition = condition
        self.field, self.submit_box = FIELD, SUBMIT
        self.surface = Image.open(FIXTURE).convert("RGB")
        self.form_frames = 0
        self.conflict = False
        self.external_edit = False

    def search_bar_frame(self, number):
        screen = super().search_bar_frame(number)
        # Replay a recoverable stale first review. The dashboard capture establishes
        # only that the first tap was skipped; this age is a synthetic variant.
        return replace(screen, captured_at=screen.captured_at - 180) if number == 2 else screen

    def screenshot(self):
        if self.page != "input":
            return super().screenshot() if self.page == "home" else self.screen
        self.form_frames += 1
        image = self.surface.copy()
        if self.form_frames == 1:
            image.paste("white", KEY)
        if self.form_frames % 2:
            # During the synthesized blink, a one-pixel antialias fringe remains.
            image.paste("white", CARET)
        if self.condition == "unrelated hint":
            image.paste("white", (21, 281, 161, 289))
        return snapshot(image)

    def search_editor_state(self, package):
        assert package == PKG
        if self.conflict:
            return "blocked"
        return "text" if self.form_frames else None

    def paste(self, serial, value):
        self.observe_dispatch()
        assert self.held and serial == self.adb.serial and not self.conflict
        self.calls.append("text")
        self.value += value
        return True

    def read_ui_tree(self):
        if self.external_edit:
            return tree(editor("Other", showing_hint_text="false", bounds="[55,51][708,104]"))
        if not self.value:
            return super().read_ui_tree()
        # In this recovery variant the native hierarchy becomes usable after paste.
        return tree(editor(self.value, bounds="[55,51][708,104]"),
                    button("搜索", bounds="[748,51][823,104]"))

    def tap_ui_target(self, x, y):
        self.tap(x, y)


def inspect_pixels(screen, system_editor):
    image = screen.image()
    green = image.crop(KEY).getpixel((15, 15)) == (0, 200, 145)
    red_channel, green_channel, _ = image.crop(CARET).split()
    red = ImageChops.subtract(red_channel, green_channel).getextrema()[1] > 100
    focused = green and (red or system_editor in {"text", "search"})
    gray = image.convert("L")
    hint = [gray.getpixel((76 + 4 * i, 75)) for i in range(35)]
    suggestion = [gray.getpixel((21 + 4 * i, 284)) for i in range(35)]
    matches = (len(set(suggestion)) > 1 and mean(hint) > mean(suggestion)
               and correlation(hint, suggestion) > .72)
    return focused, matches


@pytest.mark.parametrize("condition", ["stable", "focus conflict", "existing text", "unrelated hint"])
def test_dashboard_search_field_incident(tmp_path, monkeypatch, condition):
    device = IncidentPhone(condition)
    planner, guard = Mock(), Mock()
    entry_reviews = []
    review_seconds = 0.0
    monkeypatch.setattr(search_visual, "monotonic", lambda: monotonic() + review_seconds)
    planner.decide.side_effect = [entry_plan(tap_purpose="search_entry") for _ in range(2)]

    def review(screen, candidate, request, timeout):
        nonlocal review_seconds
        binding = request["_model_binding"]
        if binding is PHONE_MODEL:
            entry_reviews.append(screen)
            assert request["_reference_screen"].fingerprint != screen.fingerprint
            return guard_verdict(False, "可见搜索入口。")
        if binding is SEARCH_FOCUS_REVIEW:
            assert GOAL not in repr(request) and QUERY not in repr(candidate)
            review_seconds += .25
            focused, matches = inspect_pixels(screen, request["system_search_editor"])
            if condition == "focus conflict" and focused:
                device.conflict = True  # Changed while the independent reviewer was reading.
            if condition == "existing text" and focused:
                device.external_edit = True  # Ordinary paste would append to another value.
            return form_review(device, focused_search=focused, contents="placeholder" if matches else "unclear",
                               field_value=None, reason=PRIVATE)
        assert binding is GOAL_REVIEW and device.page == "results" and device.value == QUERY
        return goal_review(reason="已显示原词的结果列表。")

    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda ctrl, _: ctrl.check(), 6, goal=GOAL)
    result = replay.finished.result(timeout=8)
    success = condition == "stable"
    assert result["status"] == ("completed" if success else "stopped"), replay.chat.snapshot()["execution"]
    execution = await_status(replay.chat, result["status"])["execution"]
    assert execution["goal"] == GOAL
    steps = execution["steps"]
    taps = [row for row in steps if row["action"] == "tap"]
    assert [row["status"] for row in taps] == ["skipped", "executed"]
    assert any(term in taps[0]["evidence"] for term in ("过期", "有效时间", "超时"))
    assert len(device.entry_frames) == 4 and entry_reviews == device.entry_frames[1::2]
    assert planner.decide.call_count == 2
    if success:
        assert [call.args[2]["_model_binding"] for call in guard.review.call_args_list] == [
            PHONE_MODEL, PHONE_MODEL, SEARCH_FOCUS_REVIEW, SEARCH_FOCUS_REVIEW, GOAL_REVIEW,
        ]
    assert device.calls == (["entry", "text", "submit"] if success else ["entry"])
    assert not device.held
    form = steps[-1]
    assert form["action"] == "search" and form["status"] == ("verified" if success else "unverified")
    attempts = form["attempts"]
    assert all(set(row) == {"reason", "elapsed_ms"} and type(row["elapsed_ms"]) is int
               and row["elapsed_ms"] >= 0 for row in attempts)
    assert attempts[0]["elapsed_ms"] >= 250
    assert "焦点" in attempts[0]["reason"] and "未确认" in attempts[0]["reason"]
    expected = {"stable": "占位词", "existing text": "内容与视觉读回冲突",
                "focus conflict": "系统编辑器", "unrelated hint": "内容待确认"}
    assert any(expected[condition] in row["reason"] for row in attempts)
    assert form.get("receipts", []) == (["输入搜索词", "点击搜索按钮"] if success else [])
    assert PRIVATE not in repr(steps) and QUERY not in repr(steps)


# The 57-second capture's mirror occupies (6,401) to (1298,1210), inclusive.
# Coordinates below are relative to that mirror. Only the geometry was retained.
LANDSCAPE_FIELD = TargetBounds(left=53, top=51, right=1167, bottom=101)
LANDSCAPE_BUTTON = TargetBounds(left=1209, top=51, right=1273, bottom=101)
FLOATING_KEYBOARD = TargetBounds(left=710, top=418, right=1115, bottom=748)


def hex_tile(digit):
    """Use printable hex glyphs for synthetic UTF-8 readback on hosts without CJK fonts."""
    tile = Image.new("RGB", (9, 16), "white")
    ImageDraw.Draw(tile).text((0, 0), digit, fill="#333333")
    return tile


def read_fixture_text(image):
    digits = {hex_tile(char).tobytes(): char for char in "0123456789abcdef"}
    result = []
    for x in range(74, LANDSCAPE_FIELD.right - 9, 9):
        tile = image.crop((x, 65, x + 9, 81))
        if tile.getextrema() == ((255, 255),) * 3:
            break
        result.append(digits[tile.tobytes()])
    return bytes.fromhex("".join(result)).decode()


class FloatingKeyboardPhone(VisualEntry):
    """Begin on the editing page, before the floating keyboard has finished opening."""
    def __init__(self):
        super().__init__()
        self.page, self.focused = "input", True
        self.field, self.submit_box = LANDSCAPE_FIELD, LANDSCAPE_BUTTON
        self.keyboard_visible = False
        self.editing_frames = 0
        self.adb = Mock(spec=ADB, serial="fake-serial")
        self.adb.command.return_value = filtered(SERVICE.replace("0x80001", "0xf1"))
        runtime = MobileRuntime(self.adb)
        self.search_editor_observation = runtime.search_editor_observation
        self.search_editor_active = runtime.search_editor_active

    def read_ui_tree(self):
        return tree(view(**{"class": "android.view.View", "bounds": "[0,0][1293,810]"}))

    @property
    def rendered_value(self):
        return self.value

    def screenshot(self):
        if self.page == "home":
            return super().screenshot()
        image = Image.new("RGB", (1293, 810), "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle(tuple(self.field.model_dump().values()), outline="#aaaaaa")
        draw.text((1220, 66), "Search", fill="#333333")
        if self.rendered_value:
            for index, digit in enumerate(self.rendered_value.encode().hex()):
                image.paste(hex_tile(digit), (74 + 9 * index, 65))
        else:
            # A synthetic suggestion appears twice, with the lighter copy in the field.
            draw.text((74, 65), "Example", fill="#a0a0a0")
            draw.text((18, 255), "Example", fill="#505050")
        if self.page == "results":
            for y in (180, 310, 440):
                draw.rectangle((18, y, 410, y + 90), fill="#dde6ec")
        elif self.keyboard_visible:
            draw.rounded_rectangle(tuple(FLOATING_KEYBOARD.model_dump().values()), radius=16, fill="#e5e7eb")
            draw.rectangle((1032, 682, 1103, 727), fill="#00c891")
            # Reproduce the landscape incident: status icon, caret, suggestion and
            # keyboard blink while the Android focus, editor value and action stay put.
            self.editing_frames += 1
            if self.editing_frames % 2:
                draw.ellipse((1167, 12, 1178, 23), fill="#4c91eb")
                draw.rectangle((69, 66, 71, 82), fill="#ff2442")
                draw.ellipse((354, 162, 366, 174), fill="#ff2244")
                draw.rectangle((730, 449, 744, 465), fill="#c5c9cc")
        return snapshot(image)


def landscape_field(image):
    gray = image.convert("L")
    field = gray.crop((74, 65, 121, 81))
    sample = gray.crop((18, 255, 65, 271))
    # Compare glyph shapes at different contrast, independently of the device's value.
    placeholder = (field.getextrema()[0] > sample.getextrema()[0]
                   and correlation(field.tobytes(), sample.tobytes()) > .99)
    return placeholder, None if placeholder else read_fixture_text(image)


@pytest.mark.parametrize("condition", ["visible", "mixed visibility", "keyboard disappears", "action becomes send"])
def test_dashboard_weread_custom_keyboard_search(tmp_path, monkeypatch, condition):
    from test_mobile_search_editor import search_editor_with_mixed_keyboard_report

    package, query = "com.tencent.weread", "三体"
    device = FloatingKeyboardPhone()
    device.foreground, device.keyboard_visible = package, True
    report = search_editor_with_mixed_keyboard_report()
    if condition == "visible":
        for flag in ("mDecorViewVisible", "mWindowVisible", "mInputViewStarted", "mShowInputRequested"):
            report = report.replace(f"{flag}=false", f"{flag}=true")
    report = report.replace(PKG, package)
    device.adb.command.return_value = filtered(report)
    device.search_editor_snapshot = MobileRuntime(device.adb).search_editor_snapshot
    device.foreground_window = lambda pkg: b"reader-window" if pkg == package else b""
    device.read_ui_tree = lambda: tree(editor(device.value, package=package, resource_id=f"{package}:id/id_searchTextInput",
                                               bounds="[53,51][1168,102]"))
    # An IME can render its key without an independently actionable UI-tree node.
    device.prepare_bound_ime_search = lambda *_: None
    key = TargetBounds(left=1032, top=682, right=1103, bottom=727)
    key_box = (key.left, key.top, key.right + 1, key.bottom + 1)
    search_key = Image.new("RGB", (72, 46), "#00c891")
    ImageDraw.Draw(search_key).text((15, 15), "Search", fill="white")
    base_screen = device.screenshot

    def screenshot():
        image = base_screen().image()
        image.paste("white", (1200, 51, 1280, 102))  # No adjacent submit button on this search page.
        if device.page == "input" and device.keyboard_visible:
            image.paste(search_key, key_box)
        return snapshot(image)

    def tap_key(x, y):
        assert device.held and device.value == query and device.keyboard_visible
        assert key.left <= x <= key.right and key.top <= y <= key.bottom
        device.calls.append("search key")
        device.page = "results"

    def review(screen, candidate, context, timeout):
        image = screen.image()
        if context["_model_binding"] is GOAL_REVIEW:
            assert context["expected_foreground_package"] == package and device.page == "results"
            assert read_fixture_text(image) == query and image.getpixel((100, 200)) == (221, 230, 236)
            return goal_review(reason="结果页显示完整书名和书目列表。")
        check_form_phase(context)
        assert query not in repr(context) and query not in repr(candidate)
        assert context["system_search_editor"] == ("search" if condition == "visible" else "search_keyboard_unconfirmed")
        visible_key = image.crop(key_box).tobytes() == search_key.tobytes()
        placeholder, value = landscape_field(image)
        action = {} if context["before_input"] else dict(submit_kind="ime_search" if visible_key else None,
                                                          submit_label="搜索" if visible_key else None,
                                                          submit_bounds=key.model_dump() if visible_key else None)
        return form_review(device, before_input=context["before_input"], contents="placeholder" if placeholder else "entered_text",
                           field_value=value, keyboard_bounds=FLOATING_KEYBOARD.model_dump() if visible_key else None, **action)

    def after_step(step):
        if step["status"] == "executing" and step.get("observation") == "点击搜索按钮":
            if condition == "keyboard disappears":
                device.keyboard_visible = False
            if condition == "action becomes send":
                device.adb.command.return_value = filtered(report.replace("actionLabel=search actionId=1648",
                                                                           "actionLabel=发送 actionId=4"))

    device.screenshot, device.tap = screenshot, tap_key
    planner, guard = Mock(), Mock()
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda control, _: control.check(), 3,
                             goal=f"搜索{query}。", after_step=after_step)
    result = replay.finished.result(timeout=8)
    success = condition in {"visible", "mixed visibility"}
    assert result["status"] == ("completed" if success else "stopped"), result.get("reason")
    assert device.calls == ["text"] + (["search key"] if success else [])
    assert sum(call.args[2]["_model_binding"] is GOAL_REVIEW for call in guard.review.call_args_list) == int(success)
    planner.decide.assert_not_called()


@pytest.mark.parametrize(("android_type", "state"), [("0xf1", "unrecognized"), ("0x20001", "multiline")])
def test_dashboard_landscape_search_with_late_floating_keyboard(tmp_path, monkeypatch, android_type, state):
    device = FloatingKeyboardPhone()
    device.foreground, device.page, device.focused = "example.launcher", "home", False
    device.search_bar_frame = landscape_feed_frame
    device.adb.command.return_value = filtered(SERVICE.replace("0x80001", android_type))
    input_receiver = device.search_editor_observation
    device.search_editor_observation = lambda pkg: input_receiver(pkg) if device.page == "input" else (None, None)
    planner, guard = Mock(), Mock()
    planner.decide.return_value = landscape_entry_plan()
    observed = []
    layout = SimpleNamespace(value="", field=LANDSCAPE_FIELD, submit_box=LANDSCAPE_BUTTON)

    def review(screen, candidate, context, timeout):
        if context["_model_binding"] is PHONE_MODEL:
            assert context["action_purpose"] == "search_entry" and screen is device.entry_frames[-1]
            observed.append("entry")
            return guard_verdict(False, "发现页有唯一搜索入口。")
        image = screen.image()
        assert image.size == (1293, 810)
        if context["_model_binding"] is GOAL_REVIEW:
            assert read_fixture_text(image) == QUERY and image.getpixel((50, 202)) == (221, 230, 236)
            observed.append("results")
            return goal_review(reason="原词和结果列表可见。")
        check_form_phase(context)
        assert context["system_search_editor"] == state and context["app_button_only"]
        assert QUERY not in repr(context) and QUERY not in repr(candidate)
        keyboard = image.getpixel((930, 440)) == (229, 231, 235)
        field_outline = image.getpixel((LANDSCAPE_FIELD.left, 70)) == (170, 170, 170)
        placeholder, value = landscape_field(image)
        focused = field_outline and keyboard and (placeholder or bool(value))
        observed.append("await keyboard" if not focused else "placeholder" if placeholder else "readback")
        if context["before_input"]:
            assert placeholder
            return focus_review(layout, focused_search=focused, contents="placeholder", field_value=None,
                                keyboard_bounds=FLOATING_KEYBOARD.model_dump() if keyboard else None)
        assert image.crop((1220, 66, 1265, 81)).getextrema()[0][0] < 100 and value is not None
        return form_review(layout, focused_search=focused, contents="entered_text",
                           field_value=value, keyboard_bounds=FLOATING_KEYBOARD.model_dump() if keyboard else None)

    def advance(control, seconds):
        control.check()
        if seconds > 0 and observed == ["entry", "await keyboard"]:
            device.keyboard_visible = device.focused = True

    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, advance, 3, goal=f"打开小红书搜索{QUERY}")
    assert replay.finished.result(timeout=8)["status"] == "completed"
    steps = await_status(replay.chat, "completed")["execution"]["steps"]
    planner.decide.assert_called_once()
    assert observed == ["entry", "await keyboard", "placeholder", "readback", "results"]
    assert device.calls == [("launch", PKG), "entry", "text", "submit"] and not device.held
    assert [row["action"] for row in steps] == ["launch_app", "tap", "search"]
    assert steps[-1]["status"] == "verified" and steps[-1]["receipts"] == ["输入搜索词", "点击搜索按钮"]
    reasons = [attempt["reason"] for attempt in steps[-1]["attempts"]]
    assert all(any(word in reason for reason in reasons) for word in ("未确认唯一搜索焦点", "占位词", "已输入文字"))
    assert QUERY not in repr(steps)


class MultilineHintPhone(FloatingKeyboardPhone):
    """Model an unchanged receiver whose actual buffer and accessibility report may differ."""
    def __init__(self, condition):
        super().__init__()
        self.adb.command.return_value = filtered(SERVICE.replace("0x80001", "0x20001"))
        self.keyboard_visible = True
        self.showing_hint = "true" if condition == "explicit" else None
        # The same gray word can be real content. A mistaken paste would append to it.
        self.value = "Example" if condition == "unresolved" else ""

    @property
    def rendered_value(self):
        return self.value if self.value == QUERY or "text" in self.calls else ""

    def read_ui_tree(self):
        if self.page != "input":
            return super().read_ui_tree()
        after_paste = "text" in self.calls
        showing = "false" if after_paste else self.showing_hint
        flags = {} if showing is None else {"showing_hint_text": showing}
        # The anonymous editor needs an independent search-focus review even when multiline.
        return tree(editor(self.value if after_paste else "Example", resource_id=f"{PKG}:id/field",
                           hint="Generic field hint", bounds="[53,51][1168,102]", **flags),
                    button("搜索", bounds="[1209,51][1274,102]"))

    def tap_ui_target(self, x, y):
        self.tap(x, y)


@pytest.mark.parametrize("reading", [
    "exact", "moved field", "different receiver", "lost focus", "wrong value", "hidden value", "changed before tap",
    "hidden button",
])
def test_dashboard_uses_bound_multiline_editor_for_post_paste_readback(tmp_path, monkeypatch, reading):
    device = MultilineHintPhone("explicit")
    original_tree = device.read_ui_tree
    submit_pending = False
    if reading == "moved field":
        device.search_receiver_snapshot = lambda _: ("multiline", None, b"connection")
        device.foreground_window = lambda _: b"search-window"

    def read_tree():
        current = original_tree()
        if device.page != "input" or "text" not in device.calls:
            return current
        if reading == "hidden button":
            return replace(current, nodes=tuple(n for n in current.nodes if n.focused))
        updates = {
            "exact": {},
            "moved field": {"bounds": (730, 51, 1168, 102)},
            "different receiver": {"resource_id": f"{PKG}:id/other_field"},
            "lost focus": {"focused": False},
            "wrong value": {"text": QUERY + "女"},
            "hidden value": {"text": ""},
            "changed before tap": {"text": "另一个词"} if submit_pending else {},
        }[reading]
        return replace(current, nodes=tuple(replace(n, **updates) if n.focused else n for n in current.nodes))

    planner, guard = Mock(), Mock()
    phases = []

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            phases.append("results")
            assert device.page == "results" and read_fixture_text(screen.image()) == QUERY
            return goal_review()
        if request["before_input"]:
            phases.append("focus")
            return focus_review(device)
        if reading == "hidden button":
            assert request["submit_only"]
            phases.append("submit button")
            return form_review(device, field_bounds=None, focused_search=False, contents="unclear", field_value=None)
        phases.append("visual readback")
        return form_review(device, field_value=read_fixture_text(screen.image()))

    def after_step(step):
        nonlocal submit_pending
        if step["status"] == "executing" and step.get("observation") == "点击搜索按钮":
            submit_pending = True

    device.read_ui_tree = read_tree
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda control, _: control.check(), 3,
                             goal=GOAL, prepare_search_replacement=lambda serial: lambda value: device.paste(serial, value),
                             after_step=after_step)
    result = replay.finished.result(timeout=8)
    submitted = reading in {"exact", "moved field", "hidden value", "hidden button"}
    assert result["status"] == ("completed" if submitted else "stopped"), result.get("reason")
    assert device.calls == ["text"] + (["submit"] if submitted else [])
    assert submit_pending == (submitted or reading == "changed before tap")
    additional_review = {"hidden value": ["visual readback"], "hidden button": ["submit button"]}.get(reading, [])
    assert phases == ["focus"] + additional_review + (["results"] if submitted else [])
    step = await_status(replay.chat, result["status"])["execution"]["steps"][-1]
    assert step["receipts"] == ["全选并粘贴搜索词"] + (["点击搜索按钮"] if submitted else [])
    planner.decide.assert_not_called()


@pytest.mark.parametrize("reading", [
    "hidden", "labelled", "native catches up", "hidden value and button", "wrong", "changed before tap", "changed during button review",
])
def test_dashboard_uses_field_ocr_for_unreadable_native_value(tmp_path, monkeypatch, reading):
    device = MultilineHintPhone("explicit")
    original_tree = device.read_ui_tree
    hidden_button = reading in {"hidden value and button", "changed during button review"}

    def read_tree():
        current = original_tree()
        if device.page != "input" or "text" not in device.calls:
            return current
        if reading == "native catches up" and observed:
            return current
        text = "搜索, " + QUERY if reading == "labelled" else ""
        nodes = [replace(n, text=text) if n.focused else n for n in current.nodes]
        if hidden_button:
            nodes = [n for n in nodes if n.focused]
        return replace(current, nodes=tuple(nodes))

    observed = []

    def read_text(screen, field, timeout, **kwargs):
        assert field == device.field and timeout > 0 and device.page == "input"
        value = read_fixture_text(screen.image())
        observed.append(value)
        bounds = Box(left=74, top=65, right=74 + len(value.encode().hex()) * 9, bottom=81)
        return TextSpan(text=value, bounds=bounds, score=.99)

    def paste(serial):
        def replace_text(value):
            device.paste(serial, value)
            if reading == "wrong":
                device.value = QUERY + "女"

        return replace_text

    def after_step(step):
        if (reading == "changed before tap" and step["status"] == "executing"
                and step.get("observation") == "点击搜索按钮"):
            device.value = QUERY + "女"

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results" and read_fixture_text(screen.image()) == QUERY
            return goal_review()
        if not request["before_input"]:
            assert hidden_button and request["submit_only"]
            assert observed and observed[-1] == QUERY
            if reading == "changed during button review":
                device.value += "女"
            return form_review(device, field_bounds=None, focused_search=False, contents="unclear", field_value=None)
        return focus_review(device)

    device.read_ui_tree = read_tree
    planner, guard = Mock(), Mock()
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda control, _: control.check(), 3,
                             goal=GOAL, prepare_search_replacement=paste, read_search_text=read_text, after_step=after_step)
    result = replay.finished.result(timeout=8)
    submitted = reading in {"hidden", "labelled", "native catches up", "hidden value and button"}
    assert result["status"] == ("completed" if submitted else "stopped"), result.get("reason")
    assert device.calls == ["text"] + (["submit"] if submitted else [])
    if submitted:
        assert observed and all(value == QUERY for value in observed)
    elif reading != "changed during button review":
        assert observed[-1] == QUERY + "女"
    if reading in {"changed before tap", "changed during button review"}:
        assert observed[0] == QUERY
    step = await_status(replay.chat, result["status"])["execution"]["steps"][-1]
    assert step["receipts"] == ["全选并粘贴搜索词"] + (["点击搜索按钮"] if submitted else [])
    assert QUERY not in repr(step)
    planner.decide.assert_not_called()


@pytest.mark.parametrize("condition", ["explicit", "resolved", "unresolved"])
def test_dashboard_multiline_editor_disagreement_before_paste(tmp_path, monkeypatch, condition):
    device = MultilineHintPhone(condition)
    planner, guard = Mock(), Mock()
    layout = SimpleNamespace(value="", field=LANDSCAPE_FIELD, submit_box=LANDSCAPE_BUTTON)
    observed = []

    def review(screen, candidate, context, timeout):
        image = screen.image()
        if context["_model_binding"] is GOAL_REVIEW:
            assert read_fixture_text(image) == QUERY and image.getpixel((50, 202)) == (221, 230, 236)
            observed.append("results")
            return goal_review(reason="已看到原词对应的结果。")
        check_form_phase(context)
        assert context["system_search_editor"] == "multiline"
        assert context["app_button_only"] and QUERY not in repr(context) and QUERY not in repr(candidate)
        assert image.getpixel((930, 440)) == (229, 231, 235)
        placeholder, value = landscape_field(image)
        if not placeholder:
            observed.append("readback")
            assert value == QUERY
        elif condition == "explicit":
            # The reviewer accurately reads the visible word but mistakes the hint for a value.
            observed.append("misclassified hint")
            value = "Example"
        elif context.get("recheck_contents"):
            observed.append("recheck")
        else:
            observed.append("placeholder")
        return form_review(layout, contents="entered_text" if value else "placeholder", field_value=value,
                           keyboard_bounds=FLOATING_KEYBOARD.model_dump(), reason=PRIVATE)

    def advance(control, seconds):
        control.check()
        if seconds > 0 and condition == "resolved" and observed == ["placeholder"]:
            device.showing_hint = "true"

    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, advance, 3, goal=GOAL)
    success = condition != "unresolved"
    status = "completed" if success else "stopped"
    assert replay.finished.result(timeout=8)["status"] == status
    steps = await_status(replay.chat, status)["execution"]["steps"]
    if condition == "explicit":
        assert observed == ["misclassified hint", "results"]
    else:
        assert observed == ["placeholder", "recheck"] + (["results"] if success else [])
    planner.decide.assert_not_called()
    assert not device.held and device.value == (QUERY if success else "Example")
    assert device.calls == (["text", "submit"] if success else [])
    assert [row["action"] for row in steps] == ["launch_app", "search"]
    search = steps[-1]
    assert search["status"] == ("verified" if success else "unverified")
    assert search.get("receipts", []) == (["输入搜索词", "点击搜索按钮"] if success else [])
    if condition != "explicit":
        assert any(all(label in attempt["reason"] for label in ("粘贴前", "占位标记缺失", "视觉占位词"))
                   for attempt in search["attempts"])
    assert all(secret not in repr(steps) for secret in (PRIVATE, QUERY, "Generic field hint", "Example"))


@pytest.mark.parametrize("paste", [True, False], ids=["stale-android-hint-after-paste", "no-paste"])
def test_dashboard_reports_search_readback_without_recording_text(tmp_path, monkeypatch, paste):
    device, planner, guard = MultilineHintPhone("explicit"), Mock(), Mock()

    def read_tree():
        if paste:
            # Android keeps reporting the original recommendation after the app renders the paste.
            flags = {} if device.calls else {"showing_hint_text": "true"}
            native_text = "Example"
        else:
            # Android already reports the exact query, but the screen still shows the placeholder.
            flags = {"showing_hint_text": "false"}
            native_text = QUERY
        return tree(editor(native_text, hint="Example", resource_id=f"{PKG}:id/field", bounds="[53,51][1168,102]", **flags),
                    button("搜索", bounds="[1209,51][1274,102]"))

    def review(screen, candidate, context, timeout):
        check_form_phase(context)
        assert context["system_search_editor"] == "multiline"
        assert QUERY not in repr(context) and QUERY not in repr(candidate)
        placeholder, value = landscape_field(screen.image())
        return form_review(device, before_input=context["before_input"], reason=PRIVATE,
                           contents="placeholder" if placeholder else "entered_text", field_value=value)

    device.read_ui_tree = read_tree
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda control, _: control.check(), 3,
                             goal=GOAL, prepare_search_replacement=lambda serial: lambda value: device.paste(serial, value))
    result = replay.finished.result(timeout=8)
    assert result["status"] == "stopped"
    await_status(replay.chat, "stopped")
    turn = replay.chat.snapshot(device.adb.serial, replay.turn)["execution"]
    search = turn["steps"][-1]
    assert search["action"] == "search" and search["status"] == "unverified"
    assert device.calls == (["text"] if paste else []) and not device.held
    assert search.get("receipts", []) == (["全选并粘贴搜索词"] if paste else [])
    phases = [call.args[2]["before_input"] for call in guard.review.call_args_list]
    assert phases == ([True, False] if paste else [False])
    planner.decide.assert_not_called()

    reason = turn["result"]
    assert reason == result["reason"] and reason in search["attempts"][-1]["reason"]
    if paste:
        assert "安卓读数与粘贴前相同" in reason and "视觉读数与原词一致" in reason
        assert "安卓读数与控件的提示词相同" in reason
    else:
        assert "安卓读数与原词一致" in reason and "视觉读数未读到已输入的文字" in reason
        assert "粘贴前" not in reason
    path, = (tmp_path / "logs" / "phone-search").glob("*.jsonl")
    records = list(map(json.loads, path.read_text(encoding="utf-8").splitlines()))
    record, = [entry for entry in records if "reason" in entry]
    assert set(record) == {"timestamp", "reason"} and record["reason"] == reason
    for entry in records:
        if entry.get("source") == "local_ocr":
            assert paste and entry["failure_reason"] == "ocr_unreadable" and entry["field_crop"]
        elif entry is not record:
            assert entry.get("vision_rect_kind") == "editor"
    for private in (QUERY, "Example", PRIVATE, device.adb.serial):
        assert private not in repr(turn["steps"]) and private not in repr(records)


@pytest.mark.parametrize(("package", "label", "condition"), [
    ("com.xingin.xhs", "搜索", "missing hint flag"),
    ("org.example.video", "搜索", "explicit value"),
    ("org.example.video", "搜索", "fullwidth colon"),
    ("org.example.reader", "搜尋", "fullwidth comma"),
    ("org.example.reader", "Search", "explicit value"),
    ("org.example.reader", "Search", "plain value"),
    ("org.example.video", "搜索", "unrelated prefix"),
    ("org.example.video", "搜索", "wrong suffix"),
    ("org.example.video", "搜索", "wrong visual readback"),
    ("org.example.video", "搜索", "word changed before tap"),
    ("org.example.video", "搜索", "word disappeared before tap"),
    ("org.example.video", "搜索", "lost focus before tap"),
    ("org.example.video", "搜索", "button changed before tap"),
])
def test_dashboard_search_with_label_in_accessibility_text(tmp_path, monkeypatch, package, label, condition):
    device = MultilineHintPhone("explicit")
    device.foreground = package
    device.search_editor_observation = lambda _: ("multiline", None)
    submit_pending = False
    separator = {"fullwidth colon": "：", "fullwidth comma": "，"}.get(condition, ", ")

    def read_tree():
        raw = "Example"
        flags = {"showing_hint_text": "true"}
        if device.value:
            raw = label + separator + device.value
            if condition == "plain value":
                raw = device.value
            elif condition == "unrelated prefix":
                raw = "推荐, " + device.value
            elif condition == "wrong suffix":
                raw += "男"
            elif submit_pending and condition == "word changed before tap":
                raw += "女"
            elif submit_pending and condition == "word disappeared before tap":
                raw = ""
            flags = {} if condition == "missing hint flag" else {"showing_hint_text": "false"}
        focused = not (submit_pending and condition == "lost focus before tap")
        action = "发送" if submit_pending and condition == "button changed before tap" else label
        return tree(editor(raw, package=package, focused=str(focused).lower(), resource_id=f"{package}:id/field",
                           bounds="[53,51][1168,102]", **flags),
                    button(action, package=package, resource_id=f"{package}:id/action", bounds="[1209,51][1274,102]"))

    def review(screen, candidate, context, timeout):
        if context["_model_binding"] is GOAL_REVIEW:
            assert context["expected_foreground_package"] == package
            assert device.page == "results" and read_fixture_text(screen.image()) == QUERY
            return goal_review(reason="可见完整原词和结果列表。")
        check_form_phase(context)
        assert QUERY not in repr(context) and QUERY not in repr(candidate)
        placeholder, value = landscape_field(screen.image())
        if value and condition == "wrong visual readback":
            value += "男"
        fields = {} if context["before_input"] else {"submit_label": label}
        return form_review(device, before_input=context["before_input"], field_value=value,
                           contents="placeholder" if placeholder else "entered_text", **fields)

    def after_step(step):
        nonlocal submit_pending
        if step["status"] == "executing" and step.get("observation") == "点击搜索按钮":
            submit_pending = True

    def prepare(serial):
        return lambda query: device.paste(serial, query)

    device.read_ui_tree = read_tree
    planner, guard = Mock(), Mock()
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda control, _: control.check(), 3,
                             goal=f"搜索{QUERY}", prepare_search_replacement=prepare, after_step=after_step)
    success = condition in {"missing hint flag", "explicit value", "fullwidth colon", "fullwidth comma", "plain value"}
    status = "completed" if success else "stopped"
    result = replay.finished.result(timeout=8)
    assert result["status"] == status, result.get("reason")
    step = await_status(replay.chat, status)["execution"]["steps"][-1]
    assert device.calls == ["text"] + (["submit"] if success else [])
    assert step["receipts"] == ["全选并粘贴搜索词"] + (["点击搜索按钮"] if success else [])
    assert submit_pending == (success or condition.endswith("before tap"))
    phases = [call.args[2]["_model_binding"] for call in guard.review.call_args_list]
    assert phases.count(GOAL_REVIEW) == int(success)
    assert QUERY not in repr(step)
    planner.decide.assert_not_called()


@pytest.mark.parametrize("condition", [
    "role plus inner word", "literal full query", "inner word with matching hint", "changed before tap",
])
def test_native_search_field_already_reporting_a_label_shaped_query(tmp_path, monkeypatch, condition):
    query = "搜索, 鲜花"
    device, guard, planner = FloatingKeyboardPhone(), Mock(), Mock()
    labelled_editor = condition in {"role plus inner word", "inner word with matching hint"}
    device.value = "鲜花" if labelled_editor else query
    device.keyboard_visible = True
    device.search_editor_observation = lambda _: ("search", None)
    submitted = []

    def read_tree():
        # Before input, both implementations return the full requested string.
        raw = "搜索, " + device.value if labelled_editor else device.value
        if condition == "changed before tap":
            raw = query
        hint = query if condition == "inner word with matching hint" else ""
        return tree(editor(raw, hint=hint, showing_hint_text="false", bounds="[53,51][1168,102]"),
                    button("搜索", bounds="[1209,51][1274,102]"))

    def submit(x, y):
        assert device.held and LANDSCAPE_BUTTON.left <= x <= LANDSCAPE_BUTTON.right
        assert LANDSCAPE_BUTTON.top <= y <= LANDSCAPE_BUTTON.bottom
        submitted.append(device.value)
        device.page = "results"

    def prepare(serial):
        def replace_query(text):
            device.value = ""
            return device.paste(serial, text)
        return replace_query

    def review(screen, candidate, context, timeout):
        if context["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results"
            if read_fixture_text(screen.image()) != query:
                return goal_review("replan", "结果页显示的是另一个词。")
            return goal_review(reason="已看到完整原词和结果列表。")
        check_form_phase(context)
        assert query not in repr(context) and query not in repr(candidate)
        return form_review(device, before_input=context["before_input"], contents="entered_text",
                           field_value=read_fixture_text(screen.image()))

    def after_step(step):
        if (condition == "changed before tap" and step["status"] == "executing"
                and step.get("observation") == "点击搜索按钮"):
            device.value = "鲜花"  # The field's glyphs change while the native report and button stay put.

    device.read_ui_tree = read_tree
    device.tap_ui_target = device.tap = submit
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda control, _: control.check(), 3,
                             goal=f"搜索“{query}”", prepare_search_replacement=prepare, after_step=after_step)
    result = replay.finished.result(timeout=8)
    if condition == "changed before tap":
        assert device.value == "鲜花" and submitted == []
        assert result["status"] == "stopped"
        assert not await_status(replay.chat, "stopped")["execution"]["steps"][-1].get("receipts")
        return
    assert submitted == [query]
    assert result["status"] == "completed", result.get("reason")
    receipts = await_status(replay.chat, "completed")["execution"]["steps"][-1]["receipts"]
    assert receipts == (["全选并粘贴搜索词"] if labelled_editor else []) + ["点击搜索按钮"]
    planner.decide.assert_not_called()


@pytest.mark.parametrize("condition", [
    "old text", "placeholder", "selection ignored", "opaque selection ignored",
    "receiver changed", "native old text", "already entered", "cancel during readback",
])
def test_dashboard_replaces_only_in_the_bound_search_field(tmp_path, monkeypatch, condition):
    device = MultilineHintPhone("unresolved")
    selection_ignored = condition in {"selection ignored", "opaque selection ignored"}
    native_search = condition in {"native old text", "already entered"}
    if condition == "placeholder":
        device.value = ""
    elif condition == "opaque selection ignored":
        device.read_ui_tree = lambda: FloatingKeyboardPhone.read_ui_tree(device)
    elif condition == "cancel during readback":
        original_tree = device.read_ui_tree

        def hide_pasted_value():
            current = original_tree()
            if "text" not in device.calls:
                return current
            return replace(current, nodes=tuple(replace(n, text="") if n.focused else n for n in current.nodes))

        device.read_ui_tree = hide_pasted_value
    elif native_search:
        if condition == "already entered":
            device.value = QUERY
        device.read_ui_tree = lambda: tree(editor(device.value, hint="搜索", bounds="[53,51][1168,102]"),
                                           button("搜索", bounds="[1209,51][1274,102]"))
    planner, guard = Mock(), Mock()
    reviews = []
    reading, release = Event(), Event()
    layout = SimpleNamespace(value="", field=LANDSCAPE_FIELD, submit_box=LANDSCAPE_BUTTON)

    def prepare(serial):
        assert serial == device.adb.serial

        def replace(value):
            assert device.held and device.focused
            device.calls.append("select all")
            if not selection_ignored:
                device.value = ""
            device.paste(serial, value)

        return replace

    def review(screen, candidate, context, timeout):
        if context["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results" and device.value == QUERY
            assert read_fixture_text(screen.image()) == QUERY
            reviews.append("results")
            return goal_review()
        check_form_phase(context)
        assert QUERY not in repr(context)
        if context["replace_contents"]:
            assert not context["recheck_contents"]
            reviews.append("focus")
            return focus_review(layout, contents="unclear", field_value=None)
        reviews.append("readback")
        if condition == "cancel during readback":
            reading.set()
            assert release.wait(5)
        return form_review(layout, contents="entered_text", field_value=read_fixture_text(screen.image()))

    def after_step(step):
        if (condition == "receiver changed" and step["status"] == "executing"
                and step.get("observation") == "全选并粘贴搜索词"):
            device.read_ui_tree = lambda: tree(editor("PRIVATE", hint="写评论", bounds="[53,51][1168,102]"))

    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda control, _: control.check(), 3,
                             goal="打开小红书搜索海边正常穿搭", prepare_search_replacement=prepare, after_step=after_step)
    if condition == "cancel during readback":
        try:
            assert reading.wait(5)
            replay.chat.stop(dict(turn_id=replay.turn, expected_serial=device.adb.serial))
        finally:
            release.set()
    success = not selection_ignored and condition not in {"receiver changed", "cancel during readback"}
    status = "completed" if success else "stopped"
    assert replay.finished.result(timeout=8)["status"] == status
    step = await_status(replay.chat, status)["execution"]["steps"][-1]
    inputs = [] if condition in {"receiver changed", "already entered"} else ["select all", "text"]
    assert device.calls == inputs + (["submit"] if success else [])
    assert step.get("receipts", []) == (["全选并粘贴搜索词"] if inputs else []) + (["点击搜索按钮"] if success else [])
    if selection_ignored:
        assert device.value == "Example" + QUERY
        assert step["status"] == "unverified"
        assert reviews.count("readback") == int(condition == "opaque selection ignored")
    if condition == "selection ignored":
        assert "与指定原词不一致" in step["evidence"]
    assert reviews.count("focus") == int(not native_search)
    if success and not native_search:
        assert reviews == ["focus", "results"]
    assert reviews.count("results") == int(success)
    assert "Example" not in repr(step) and QUERY not in repr(step)
    planner.decide.assert_not_called()
