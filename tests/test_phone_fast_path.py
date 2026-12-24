"""Offline device and model contracts for ordinary navigation and image transport."""
from base64 import b64decode
from dataclasses import replace
from functools import partial
from io import BytesIO
import json
from unittest.mock import Mock

import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError

from core.settings import ModelSettings, SafetySettings, Settings
from models.remote import RemoteVisionModel
from phone_agent.actions import read_decision
from phone_agent.decisions import PHONE_MODEL, PhoneDecision, PhoneGuard
from phone_agent.loop import ChatControl, ChatHalted, PhoneChat
from phone_agent.search_diagnostics import save_review_frames
from phone_agent.service import encode_phone_image
from runtime.policy import SafetyViolation
from tasks.runner import run_tasks
from test_phone_app_open import APP, PACKAGE, AppDevice, exercise
from test_phone_chat_runtime import Device, frame, guard_verdict, make_decision, run
from test_phone_search import QUERY
from test_phone_search_loop import SearchPhone
from phone_search_plan import search_plan, skill_review
from test_phone_search_frames import snapshot
from test_phone_ui_tree import PKG, button, editor, tree, view


def test_compound_launch_preserves_the_full_goal_before_and_after_native_launch():
    device, steps, model = AppDevice(), [], Mock()
    device.can_launch_app = Mock(return_value=True)
    goal = f"打开{APP}，进入收藏页"

    def plan(screen, context, timeout):
        if not device.calls:
            assert context["goal"] == goal
            return make_decision("launch_app", "打开目标应用。", {"app_name": APP})
        assert context["goal"] == goal and context["foreground_package"] == PACKAGE
        assert context["tool_evidence"][0]["package"] == PACKAGE
        return make_decision("stop", "等待下一步")

    model.decide.side_effect = plan
    guard = Mock(return_value=guard_verdict(False, "允许启动。"))
    assert exercise(device, guard, steps, goal=goal, planner=model)["status"] == "stopped"
    guard.assert_called_once()
    assert device.calls == [("launch", PACKAGE)] and model.decide.call_count == 2
    device.can_launch_app.assert_called_once_with()
    assert {s["number"]: s["action"] for s in steps} == {1: "launch_app", 2: "stop"}


@pytest.mark.parametrize("goal, forbidden", [
    (f"打开{APP}，进入收藏页吗？", []), (f"如果已登录，打开{APP}，进入收藏页", []),
    (f"打开{APP}，进入收藏页", ["先检查草稿"]), (f"打开{APP}，进入收藏页之前先确认网络", []),
])
def test_qualified_launch_keeps_full_planning(goal, forbidden):
    device, model = AppDevice(), Mock()
    model.decide.return_value = make_decision("stop", "需确认")
    exercise(device, pytest.fail, [], goal=goal, planner=model, forbidden=forbidden)
    assert not device.calls


def test_loading_belongs_in_expected_change_and_actual_risks_still_block():
    raw = json.loads(make_decision("tap", "继续", {"x": 500, "y": 500}, expected_change="等待加载").raw)
    assert PhoneDecision.model_validate(raw).risks == []
    for schema in (PhoneDecision, PhoneGuard):
        assert "privacy" in schema.model_json_schema()["properties"]["risks"]["items"]["enum"]
    with pytest.raises(ValidationError):
        PhoneDecision.model_validate({**raw, "risks": ["点击后需要等待加载"]})
    device, model, chat = navigation()
    model.decide.return_value = replace(model.decide.return_value, raw=json.dumps({**raw, "risks": ["privacy"]}))
    with pytest.raises(SafetyViolation, match="privacy"):
        run(device, model, chat)
    assert not device.calls
    model.review.assert_not_called()


@pytest.mark.parametrize("expect_change", [True, False])
def test_observed_transition_wakes_wait_but_fixed_timer_runs_in_full(expect_change):
    device, model, control = Device(), Mock(), ChatControl()
    control.wait = Mock()
    model.decide.side_effect = [make_decision("wait", "稍等", {"seconds": 5},
                                              expected_change="显示下一页" if expect_change else None),
                                make_decision("stop", "已观察")]
    device.screenshot = Mock(side_effect=[device.screen, frame("blue"), frame("blue")])
    run(device, model, PhoneChat("观察页面", [], control, pytest.fail, on_step=lambda _: None))
    assert control.wait.call_count == int(not expect_change)
    assert device.screenshot.call_count == 2
    if not expect_change:
        control.wait.assert_called_once_with(5)
    model.review.assert_not_called()


def test_transition_timeout_reuses_last_probe_without_taking_another_screenshot():
    device, model, control = Device(), Mock(), ChatControl()
    control.wait = Mock()
    last = frame("white")
    device.screenshot = Mock(side_effect=[device.screen, device.screen, last])
    model.decide.side_effect = [make_decision("wait", "加载中", {"seconds": .1}, expected_change="显示内容"),
                                make_decision("stop", "仍在加载")]
    run(device, model, PhoneChat("查看页面", [], control, pytest.fail, on_step=lambda _: None))
    assert model.decide.call_args.args[0] is last
    assert device.screenshot.call_count == 3 and not device.calls


@pytest.mark.parametrize("horizontal", [False, True])
def test_only_vertical_scroll_in_native_list_skips_review(horizontal):
    device, model, chat = navigation()
    device.swipe = Mock()
    device.read_ui_tree = lambda: tree(view(scrollable="true", bounds="[0,0][360,240]",
                                           **{"class": "android.widget.ScrollView"}))
    args = dict(x1=140, y1=190, x2=250 if horizontal else 140, y2=190 if horizontal else 50, duration=300)
    swipe = replace(make_decision("swipe", "浏览", args), coordinate_space="original_pixel")
    model.decide.side_effect = [swipe, make_decision("stop", "已观察")]
    model.review.return_value = guard_verdict(False, "允许滑动")
    run(device, model, chat)
    device.swipe.assert_called_once_with(**args)
    assert model.review.call_count == int(horizontal)


def overlay(color, *, icon=True):
    image = Image.new("RGB", (360, 240), color)
    draw = ImageDraw.Draw(image)
    draw.rectangle((250, 0, 359, 100), "black")
    if icon:
        draw.line((290, 20, 322, 52), "white", 4)
        draw.line((290, 52, 322, 20), "white", 4)
    return snapshot(image)


def navigation(*, target="关闭弹窗"):
    device, model, steps = Device(), Mock(), []
    device.foreground_package = lambda: PKG
    device.foreground_window = lambda _: b"window"
    device.screen = overlay("red")
    chat = PhoneChat("进入活动大厅", [], ChatControl(), pytest.fail, on_step=steps.append)
    reply = make_decision("tap", "定位控件", {"x": 306, "y": 36}, tap_purpose="navigation",
                          target_bounds=dict(left=290, top=20, right=322, bottom=52))
    model.decide.return_value = replace(reply, coordinate_space="original_pixel",
                                        raw=json.dumps({**json.loads(reply.raw), "target": target}))
    return device, model, chat


def navigation_tap(label, y, **fields):
    reply = make_decision("tap", label, {"x": 250, "y": y}, tap_purpose="navigation",
                          target_bounds=dict(left=100, right=400, top=y - 100, bottom=y + 100), **fields)
    return replace(reply, raw=json.dumps({**json.loads(reply.raw), "target": label}))


def test_native_filter_then_collapse_exposes_list_without_extra_wait_or_review():
    device, model, steps = Device(), Mock(), []
    device.foreground_package = lambda: PKG
    device.foreground_window = lambda _: b"list"

    def controls():
        if len(device.calls) == 3:
            return tree(view("第一家门店", resource_id="toolbar_title"))
        if len(device.calls) == 2:
            return tree(button("第一家门店", resource_id="result_item", bounds="[10,105][41,136]"))
        group = view(resource_id="listSortOptions", bounds="[0,0][101,50]")
        group.extend([button("距离", selected="true" if device.calls else "false", bounds="[10,15][41,46]"),
                      button("默认", selected="false" if device.calls else "true", bounds="[50,15][91,46]")])
        return tree(group, button("隐藏选项", resource_id="collapsePanel", bounds="[10,60][41,91]"))

    def tap(x, y):
        device.calls.append((x, y))
        device.screen = frame(["red", "blue", "green"][len(device.calls) - 1])

    device.read_ui_tree = Mock(side_effect=controls)
    device.tap = tap
    model.decide.side_effect = [
        navigation_tap("距离", 200, expected_change="按距离排序"),
        navigation_tap("隐藏选项", 500, expected_change="列表可操作"),
        navigation_tap("第一家门店", 800, expected_change="显示门店详情", observed_effect=dict(
            number=2, outcome="matched", evidence="面板已消失，列表显示按距离排序。")),
        make_decision("finish", "已进入最近门店。"),
    ]
    model.review.return_value = guard_verdict(False, "门店入口无遮挡。", navigation_only=True)
    chat = PhoneChat("按距离排序并打开最近门店", [], ChatControl(), pytest.fail, on_step=steps.append)
    assert run(device, model, chat)["status"] == "completed"
    assert device.calls == [(25, 30), (25, 75), (25, 120)]
    assert model.decide.call_args.args[1]["tool_evidence"][0]["target"] == "距离"
    assert model.decide.call_args.args[1]["tool_evidence"][-1]["target"] == "第一家门店"
    assert device.read_ui_tree.call_count == 5
    assert model.decide.call_count == 4
    model.review.assert_called_once()
    assert model.review.call_args.args[1].target == "第一家门店"


def test_selected_filter_is_not_toggled_again():
    device, model, chat = navigation(target="距离")
    group = view(resource_id="filterRow", bounds="[0,0][360,100]")
    group.extend([button("距离", selected="true", bounds="[290,20][323,53]"), button("时间")])
    device.read_ui_tree = Mock(return_value=tree(group))
    model.decide.side_effect = [model.decide.return_value, make_decision("stop", "已保留选择")]
    run(device, model, chat)
    assert "已选中" in model.decide.call_args.args[1]["feedback"]
    model.review.assert_not_called()
    assert not device.calls


@pytest.mark.parametrize("native", [True, False])
def test_obstructed_tap_is_replanned_before_dispatch(native):
    device, model, chat = navigation(target="第一条内容")
    model.decide.side_effect = [model.decide.return_value, navigation_tap("隐藏菜单", 500),
                                make_decision("stop", "已关闭面板")]
    covered = tree(button("第一条内容", bounds="[290,20][323,53]"), button("浮层", bounds="[0,0][360,240]"))
    panel = tree(button("隐藏菜单", resource_id="collapse_menu", bounds="[36,96][145,145]"))
    device.read_ui_tree = Mock(side_effect=[covered if native else None, panel])
    model.review.return_value = guard_verdict(False, "浮层覆盖列表", allow=False, target_safe=False,
                                               risks=["obstructed"])
    run(device, model, chat)
    assert device.calls == [(90, 120)] and model.review.call_count == int(not native)
    assert "最上层" in model.decide.call_args_list[1].args[1]["feedback"]


def test_obstruction_with_another_risk_cannot_turn_a_denial_into_a_retry():
    device, model, chat = navigation(target="第一条内容")
    model.review.return_value = guard_verdict(False, "风险", allow=False, risks=["obstructed", "privacy"])
    with pytest.raises(SafetyViolation):
        run(device, model, chat)
    model.decide.assert_called_once()
    assert not device.calls


@pytest.mark.parametrize("number", [1, 9])
def test_actual_effect_survives_the_next_action_without_becoming_verified_evidence(number):
    device, model = Device(), Mock()
    effect = dict(number=number, outcome="mismatch", evidence="只关闭了浮层，尚未打开详情。")
    model.decide.side_effect = [
        navigation_tap("内容", 800, expected_change="进入详情"),
        navigation_tap("内容", 800, observed_effect=effect, expected_change="进入详情"),
        make_decision("stop", "停止"),
    ]
    model.review.return_value = guard_verdict(False, "允许浏览", navigation_only=True)
    run(device, model, PhoneChat("查看这条内容的详情", [], ChatControl(), pytest.fail, on_step=lambda _: None))
    context = model.decide.call_args.args[1]
    assert context["actions"][0].get("observed_effect") == (effect if number == 1 else None)
    assert not context.get("tool_evidence") and len(device.calls) == 2


@pytest.mark.parametrize("change", ["animation", "glow", "cover", "moved", "label", "dimmed"])
def test_reviewed_navigation_protects_the_button_not_its_animated_margin(change):
    def page(background, effect=None):
        image = Image.new("RGB", (360, 240), background)
        draw = ImageDraw.Draw(image)
        shift = 10 if effect == "moved" else 0
        light = {"glow": 10, "dimmed": -35}.get(effect, 0)
        draw.rectangle((290 + shift, 20, 322 + shift, 52), fill=(220 + light, 185 + light, 50 + light))
        draw.text((300 + shift, 29), "9" if effect == "label" else "1", fill=(50 + light,) * 3)
        if effect == "cover":
            draw.rectangle((298, 30, 315, 46), fill="black")
        return snapshot(image)

    device, model, chat = navigation(target="下一页")
    device.read_ui_tree = Mock(return_value=None)
    device.screenshot = Mock(side_effect=[page("red"), page("blue"), page("green", change), device.screen])
    model.decide.side_effect = [model.decide.return_value, make_decision("stop", "停止")]
    model.review.return_value = guard_verdict(False, "仅背景变化", background_only_change=True)
    run(device, model, chat)
    assert device.calls == ([(306, 36)] if change in {"animation", "glow"} else [])
    device.read_ui_tree.assert_called_once()
    model.review.assert_called_once()


@pytest.mark.parametrize("native", [True, False])
def test_moving_background_needs_one_planner_call_and_no_review(native):
    device, model, chat = navigation()
    device.screenshot = Mock(side_effect=[overlay("red", icon=not native), overlay("blue", icon=not native), device.screen])
    if native:
        device.read_ui_tree = lambda: tree(button("关闭弹窗", bounds="[290,20][323,53]")) if not device.calls else None
    model.decide.side_effect = [model.decide.return_value, make_decision("stop", "停在此处")]
    run(device, model, chat)
    assert device.calls == [(306, 36)]
    assert device.screenshot.call_count == 3 and model.decide.call_count == 2  # Includes the next stop.
    model.review.assert_not_called()


@pytest.mark.parametrize("change", ["target", "window", "foreground"])
def test_navigation_does_not_tap_a_replaced_target_or_window(change):
    device, model, chat = navigation()
    if change == "window":
        device.foreground_window = Mock(side_effect=[b"old", b"new"])
    elif change == "foreground":
        device.foreground_package = Mock(side_effect=[PKG, "org.other"])
    else:
        device.screenshot = Mock(side_effect=[device.screen, overlay("blue", icon=False)])
    with pytest.raises(ChatHalted, match="这一步未执行"):
        run(device, model, chat, max_replans=0)
    assert not device.calls
    model.review.assert_not_called()


@pytest.mark.parametrize("risk", ["extra", "purchase", "native conflict", "no icon"])
def test_planner_cannot_bypass_review_by_labelling_any_tap_navigation(risk):
    device, model, chat = navigation(target="确认购买" if risk == "purchase" else "关闭弹窗")
    if risk == "native conflict":
        device.read_ui_tree = lambda: tree(button("删除", bounds="[290,20][323,53]"))
    if risk == "no icon":
        device.screen = overlay("blue", icon=False)
    model.review.return_value = guard_verdict(False, "未获授权", allow=False)
    settings = Settings(safety=SafetySettings(extra_forbidden=["禁止关闭弹窗"] if risk == "extra" else []))
    with pytest.raises(SafetyViolation):
        run_tasks(device, model, model, settings, phone_chat=chat)
    assert not device.calls
    model.review.assert_called_once()


def test_unchanged_control_is_not_pressed_twice_during_animation():
    device, model, chat = navigation()
    device.screenshot = Mock(side_effect=[overlay(color) for color in ("red", "blue", "green", "purple")])
    with pytest.raises(ChatHalted, match="重复操作"):
        run(device, model, chat)
    assert device.calls == [(306, 36)]
    model.review.assert_not_called()


@pytest.mark.parametrize("state", ["unique", "ambiguous", "wrong point", "covered", "changed"])
def test_standalone_search_entry_uses_only_confirmed_native_control(state):
    device, model, chat = navigation(target="右上角搜索图标")
    chat.goal = "打开搜索框"
    tap = model.decide.return_value
    tap = replace(tap, raw=json.dumps({**json.loads(tap.raw), "tap_purpose": "search_entry"}))
    model.decide.side_effect = [tap, make_decision("stop", "停止")]
    bounds = "[10,20][43,53]" if state == "wrong point" else "[290,20][323,53]"
    nodes = [button("搜索", resource_id="home_search_icon", bounds=bounds)]
    if state == "ambiguous":
        nodes.append(button("打开搜索", bounds="[10,20][43,53]"))
    device.read_ui_tree = Mock(return_value=tree(*nodes))
    if state == "covered":
        device.search_entry_obstruction = lambda *_: dict(point=[306, 36], failure_reason="covered_by_window")
        with pytest.raises(ChatHalted, match="覆盖"):
            run(device, model, chat)
    elif state in {"ambiguous", "wrong point"}:
        model.review.return_value = guard_verdict(False, "不能确认入口。", allow=False)
        with pytest.raises(SafetyViolation):
            run(device, model, chat)
    else:
        if state == "changed":
            device.screenshot = Mock(side_effect=[device.screen, overlay("blue", icon=False), device.screen])
        run(device, model, chat)
    device.read_ui_tree.assert_called_once()
    assert model.review.call_count == int(state in {"ambiguous", "wrong point"})
    assert device.calls == ([(306, 36)] if state == "unique" else [])


def test_native_search_from_home_needs_one_plan_and_one_review_for_the_entire_skill():
    device, model = SearchPhone(page="home", submit=True, ime=False), Mock()
    original = device.read_ui_tree
    device.screenshot = Mock(wraps=device.screenshot)

    def read_tree():
        if device.page == "home":
            return tree(button("", bounds="[20,43][580,105]", resource_id=f"{PKG}:id/topbar_search_btn"))
        if device.page == "results":
            results = view(resource_id="search_results", **{"class": "androidx.recyclerview.widget.RecyclerView"})
            results.append(view("笔记标题", resource_id="search_result_title"))
            return tree(editor(QUERY), results)
        return original()

    device.read_ui_tree = read_tree
    model.decide.return_value = search_plan(QUERY)
    model.review_text.return_value = skill_review()
    chat = PhoneChat(f"搜索“{QUERY}”", [], ChatControl(), pytest.fail, text_input=device.paste, on_step=lambda _: None)
    assert run(device, model, chat)["status"] == "completed"
    assert device.calls == ["open", "focus", "text", "button"]
    assert device.screenshot.call_count == 1
    model.decide.assert_called_once()
    model.review_text.assert_called_once()
    model.review.assert_not_called()


@pytest.mark.parametrize("reasoning", ["low", "disabled", None])
def test_phone_wire_image_matches_archive_and_preserves_original_coordinates(monkeypatch, tmp_path, reasoning):
    screen = snapshot(Image.effect_noise((1600, 800), 60).convert("RGB"))
    config = ModelSettings(name="offline", api_key_env="PHONE_TEST_KEY", phone_reasoning=reasoning,
                           coordinate_space="normalized_1000")
    monkeypatch.setenv(config.api_key_env, "offline")
    client = RemoteVisionModel(config, client=Mock())
    client._post = lambda payload, *_: payload
    original = client.decide(screen, {}, 10)
    assert "reasoning_effort" not in original and "thinking" not in original
    client.image_encoder = partial(encode_phone_image, config.coordinate_space)
    payload = client.decide(screen, {}, 10)
    if reasoning == "disabled":
        assert payload["thinking"] == {"type": "disabled"}
    else:
        assert payload.get("reasoning_effort") == reasoning
    description, image = payload["messages"][1]["content"]
    assert json.loads(description["text"])["screen"]["width"] == 1024
    header, data = image["image_url"]["url"].split(",")
    assert header == "data:image/jpeg;base64"
    wire = b64decode(data)
    assert Image.open(BytesIO(wire)).size == (1024, 512)
    assert len(wire) < len(screen.png)
    record = save_review_frames(tmp_path, {"stage": "SEARCH_ENTRY"}, screen=screen, model_input=screen,
                                encode=encode_phone_image, planner_space=config.coordinate_space)
    path = tmp_path / "phone-search" / record["frame_manifest"]
    manifest = json.loads(path.read_text())
    assert manifest["model_input_size"] == [1024, 512]
    assert (path.parent / manifest["files"]["model_input"]).read_bytes() == wire
    assert encode_phone_image("original_pixel", screen)[2:] == (1600, 800)
    tap = make_decision("tap", "边缘", {"x": 1000, "y": 1000},
                        target_bounds=dict(left=900, top=900, right=1000, bottom=1000))
    point = read_decision(PhoneDecision, tap, screen).move.args
    assert (point.x, point.y) == (1599, 799)


def test_relative_planning_sends_two_images_in_order_and_omits_retired_fields(monkeypatch):
    config = ModelSettings(name="offline", api_key_env="PHONE_TEST_KEY", response_format="json_schema")
    monkeypatch.setenv(config.api_key_env, "offline")
    client = RemoteVisionModel(config, client=Mock())
    client._post = lambda payload, *_: payload
    before, current = frame("white"), frame("blue")
    payload = client.decide(current, {"_model_binding": PHONE_MODEL, "_before_action": before}, 5)
    schema = payload["response_format"]["json_schema"]["schema"]
    assert not {"step_title", "goal_check"} & schema["properties"].keys()
    content = payload["messages"][1]["content"]
    assert "_before_action" not in content[0]["text"]
    images = [b64decode(item["image_url"]["url"].split(",")[1]) for item in content if item["type"] == "image_url"]
    assert images == [before.png, current.png]


def test_two_native_list_moves_and_final_answer_take_three_model_calls():
    device, model, steps = Device(), Mock(), []
    device.foreground_package = lambda: PKG
    device.foreground_window = lambda _: b"list"
    device.read_ui_tree = lambda: tree(view(scrollable="true", bounds="[0,0][101,151]",
                                           **{"class": "android.widget.ListView"}))
    device.screenshot = Mock(wraps=device.screenshot)

    def swipe(**args):
        device.screen = frame(["blue", "green"][len(device.calls)])
        device.calls.append(args)
    device.swipe = swipe

    args = dict(x1=500, y1=900, x2=500, y2=100, duration=300)
    model.decide.side_effect = [
        make_decision("swipe", "往下浏览。", args, expected_change="下一组条目可见。"),
        make_decision("swipe", "继续往下。", args, expected_change="末尾条目可见。",
                      observed_effect=dict(number=1, outcome="matched", evidence="第二组条目出现。")),
        make_decision("finish", "最后一项是附录。", observed_effect=dict(
            number=2, outcome="matched", evidence="列表最后一行显示附录，下方显示已到底。")),
    ]
    result = run(device, model, PhoneChat("翻到列表末尾并告诉我最后一项", [], ChatControl(), pytest.fail,
                                         on_step=steps.append))
    assert result == dict(status="completed", reason="最后一项是附录。")
    assert len(device.calls) == 2 and model.decide.call_count == 3 and device.screenshot.call_count == 5
    assert [s["number"] for s in steps if s.get("effect") == "matched"] == [1, 2]
    model.review.assert_not_called()
