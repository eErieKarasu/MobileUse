"""Local startup UI contracts, using shipped crops and recorded-screen replay."""
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw
import pytest

from app_automation.apps.browndust2.gacha_startup import (
    STARTUP_ENTRIES, STARTUP_LOADING, STARTUP_LOGIN_BONUS, STARTUP_LOGIN_CASINO,
    STARTUP_LOGIN_MOVE, STARTUP_NOTICE, STARTUP_TITLE, STARTUP_WORLD,
    STARTUP_PREORDER, STARTUP_UPDATE_REQUIRED, STARTUP_DOWNLOAD_REQUIRED, STARTUP_DOWNLOADING,
    StartupRecognizer, startup_effect, startup_nodes,
)
from perception.screenshot import Screenshot
from perception.text import TextSpan
from perception.types import Box
from tasks.graph import GraphWorkflow, PendingTransition
from tasks.workflow import ActionEffect

ROOT = Path(__file__).resolve().parents[1]
RESOURCES = ROOT / "apps/browndust2/resources/startup"


@pytest.fixture(scope="module")
def recognizer():
    return StartupRecognizer()


def make_screen(kind, *, obscure=False, fee=False):
    image = Image.new("RGB", (1904, 3040), (25, 25, 25))
    spans = []

    def label(text, rect, bright=True):
        if bright:
            ImageDraw.Draw(image).rectangle(rect, fill="white")
        spans.append(TextSpan(text=text, score=1.0, bounds=Box(
            left=rect[0], top=rect[1], right=rect[2], bottom=rect[3])))

    def paste(name, x, y):
        image.paste(Image.open(RESOURCES / (name + ".png")), (x, y))

    if kind == "title":
        paste("title-logo", 600, 245)
        label("TOUCH TO START", (578, 2641, 1326, 2755))
        label("UID:12686713", (96, 142, 393, 189))
    elif kind == "loading":
        paste("loading-logo", 600, 1340)
        label("95%", (1728, 2879, 1830, 2944))
    elif kind == "neowiz":
        paste("splash-neowiz", 550, 1444)
    elif kind == "gamfsn":
        paste("splash-gamfsn", 616, 1452)
    elif kind == "world":
        paste("world-home", 895, 2808)
        paste("world-dpad", 114, 2182)
    elif kind in {"move", "casino", "bonus", "notice", "preorder"}:
        for text, rect in (("我的小屋", (40, 610, 186, 648)), ("好友", (250, 610, 330, 648)),
                           ("抽抽乐", (114, 2332, 246, 2386)), ("商店", (134, 2546, 224, 2584)),
                           ("活动", (1676, 2333, 1767, 2386)),
                           ("返回战场", (1255, 2865, 1451, 2924))):
            label(text, rect, bright=False)
        if kind == "preorder":
            for text, rect in (("Pre-Orders", (347, 1873, 1367, 2123)),
                               ("OPEN!", (349, 2070, 948, 2291)),
                               ("7天内不再显示", (1226, 2456, 1517, 2509)),
                               ("© NEOWIZ & GAMFS N Inc. All rights reserved.", (366, 2321, 925, 2357))):
                label(text, rect)
        elif kind == "notice":
            ImageDraw.Draw(image).rectangle((380, 665, 1524, 2369), fill=(220, 215, 206))
            paste("notice-close", 1436, 710)
            paste("notice-header", 875, 626)
            for top in (815, 1095, 1379):
                label("公告", (709, top, 803, top + 57))
        else:
            ImageDraw.Draw(image).rectangle((325, 487, 1576, 2476), fill=(158, 125, 94))
            art_rect = {"move": (660, 835), "casino": (650, 950), "bonus": (370, 970)}[kind]
            paste("login-" + kind, *art_rect)
            paste("bonus-close" if kind == "bonus" else "login-close", 1477, 518)
            if kind == "bonus":
                label("登录", (357, 937, 713, 1144))
                label("加成", (353, 1104, 718, 1317))
                # The OCR white mock should not overwrite the shipped artwork.
                paste("login-bonus", *art_rect)
            else:
                label("登录活动", (477, 565, 672, 633))
            for left, text in ((422, "签到成功"), (715, "第3天"), (1034, "第7天")):
                label(text, (left, 1460, left + 170, 1514))
        if fee:
            label("是否消耗钻石购买?", (800, 1500, 1200, 1550))
    if obscure:
        image = image.point(lambda value: value // 3)
    stream = BytesIO()
    image.save(stream, format="PNG")
    return Screenshot.from_png(stream.getvalue()), spans


@pytest.mark.parametrize(("kind", "scene"), [
    ("title", STARTUP_TITLE), ("world", STARTUP_WORLD), ("loading", STARTUP_LOADING),
    ("neowiz", STARTUP_LOADING), ("gamfsn", STARTUP_LOADING),
    ("move", STARTUP_LOGIN_MOVE), ("casino", STARTUP_LOGIN_CASINO),
    ("bonus", STARTUP_LOGIN_BONUS), ("notice", STARTUP_NOTICE),
    ("preorder", STARTUP_PREORDER),
])
def test_startup_scenes_need_combined_visual_and_text_evidence(recognizer, kind, scene):
    screen, spans = make_screen(kind)
    observation = recognizer.classify(screen, spans, "test", "test-ocr")
    assert observation and observation.classified_scene == scene
    observation.validate_for(screen)
    if kind in {"loading", "preorder", "neowiz", "gamfsn"}:
        assert not observation.elements
    else:
        assert observation.elements[0].enabled and not observation.elements[0].occluded
    if kind in {"title", "move", "casino", "bonus", "notice", "preorder", "loading"}:
        assert recognizer.classify(screen, [], "test", "test-ocr") is None


@pytest.mark.parametrize("kind", ["title", "world", "move", "casino", "bonus", "notice", "preorder"])
def test_obscured_controls_are_not_actionable(recognizer, kind):
    screen, spans = make_screen(kind, obscure=True)
    assert recognizer.classify(screen, spans, "test", "test-ocr") is None


@pytest.mark.parametrize("kind", ["move", "casino", "bonus", "notice", "preorder"])
def test_confirmation_over_login_panel_blocks_close(recognizer, kind):
    screen, spans = make_screen(kind, fee=True)
    assert recognizer.classify(screen, spans, "test", "test-ocr") is None


def test_unrecognized_cross_or_home_background_is_not_a_popup(recognizer):
    image = Image.new("RGB", (1904, 3040), (25, 25, 25))
    image.paste(Image.open(RESOURCES / "login-close.png"), (1477, 518))
    stream = BytesIO(); image.save(stream, format="PNG")
    assert recognizer.classify(Screenshot.from_png(stream.getvalue()), [], "test", "test-ocr") is None


def test_startup_graph_does_not_repeat_enter_while_loading(recognizer):
    nodes = startup_nodes(STARTUP_ENTRIES)
    flow = GraphWorkflow(None, nodes, STARTUP_ENTRIES, id="test")
    screen, spans = make_screen("title")
    title = recognizer.classify(screen, spans, "test", "test-ocr")
    flow.propose_local(title)
    flow.pending = PendingTransition(flow.node, STARTUP_TITLE)
    effect = ActionEffect(action="startup_start", before=STARTUP_TITLE, after=STARTUP_TITLE,
                          status="transition_verified", screenshot_fingerprint=screen.fingerprint)
    assert startup_effect(flow.pending, title, effect).status == "no_effect"
    loading_screen, loading_spans = make_screen("loading")
    loading = recognizer.classify(loading_screen, loading_spans, "test", "test-ocr")
    assert startup_effect(flow.pending, loading, effect).status == "no_effect"
    assert nodes[0].max_waits == 90
    assert flow.nodes["startup_enter"].max_visits == flow.nodes["startup_home"].max_visits == 2


def test_visible_named_popup_remains_pending_when_its_art_changes(recognizer):
    from app_automation.apps.browndust2.start_game import StartGameWorkflow

    flow = StartGameWorkflow(recognizer)
    screen, spans = make_screen("bonus")
    original = recognizer.classify(screen, spans, "test", "test-ocr")
    decision = flow.propose_local(original)
    flow.action_executed(decision)
    image = screen.image()
    # Darken the lower panel, keeping the bonus title and unique X as identity evidence.
    area = (325, 1350, 1576, 2476)
    image.paste(image.crop(area).point(lambda value: max(0, value - 40)), area)
    png = BytesIO()
    image.save(png, format="PNG")
    updated = recognizer.classify(Screenshot.from_png(png.getvalue()), spans, "test", "test-ocr")
    assert updated.scene_id == original.scene_id == STARTUP_LOGIN_BONUS
    assert flow.propose_local(updated).move.action == "wait"
    assert flow.visits == {"startup_close_bonus": 1}


@pytest.mark.parametrize(("filename", "kind"), [
    ("startup-check.png", "title"), ("ready-check.png", "world"),
    ("home-ready.png", "move"), ("home-second.png", "casino"),
    ("home-third.png", "bonus"), ("home-fourth.png", "notice"),
    ("after-start.png", "loading"),
])
def test_recorded_startup_evidence_replays(recognizer, filename, kind):
    path = ROOT / "logs/y700-acceptance/2026-11-12/151300_local_batch" / filename
    if not path.exists():
        pytest.skip("Historical local acceptance screenshots are not in this checkout")
    screen = Screenshot.from_png(path.read_bytes())
    _, spans = make_screen(kind)
    observation = recognizer.classify(screen, spans, "test", "recorded-ocr-fixture")
    assert observation is not None


# Spatial OCR observed on the two 2026-11-19 Y700 runs. Keep the assertions
# runnable in clean checkouts where full historical screenshots are absent.
@pytest.mark.parametrize("run,number,expected,action,readings", [
    ("090907_autonomous_request_f91e957d", 7, STARTUP_UPDATE_REQUIRED, "stop", [
        ("更新通知", 1., (834,1298,1070,1362)),
        ("需要更新，将前往商店。当前版本：", 1., (644,1462,1237,1512)),
        ("正在确认下载容量", .5, (795,2681,1109,2731))]),
    ("091022_autonomous_request_afbac441", 5, STARTUP_LOADING, "wait", [
        ("正在确认下载容量 100%", .5, (737,2686,1167,2732))]),
    ("091022_autonomous_request_afbac441", 6, STARTUP_DOWNLOAD_REQUIRED, "stop", [
        ("下载", 1., (892,1068,1012,1127)), ("将下载游戏所需数据。", 1., (755,1184,1127,1238)),
        ("下载容量", 1., (428,1572,584,1619)), ("下载", 1., (1073,1948,1149,1989)),
        ("正在确认下载容量 100%", .5, (737,2690,1167,2736))]),
    ("091022_autonomous_request_afbac441", 91, STARTUP_DOWNLOADING, "wait", [
        ("正在下载", 1., (198,2827,358,2873)), ("38.65%", .5, (1541,2831,1697,2878))]),
])
def test_update_and_download_replay_has_no_input(recognizer, run, number, expected, action, readings):
    from app_automation.apps.browndust2.gacha_batch import BatchFreeDrawWorkflow
    from app_automation.apps.browndust2.gacha_recovery import RecoveryNavigator
    from app_automation.apps.browndust2.gacha_startup import STARTUP_WAIT_LIMIT

    screen, _ = make_screen("title")
    spans = [TextSpan(text=text, score=score, bounds=Box(left=x, top=y, right=r, bottom=b))
             for text, score, (x, y, r, b) in readings]
    frames = [screen]
    path = ROOT / "logs/2026-11-19/browndust2" / run / f"step_{number:03}.png"
    if path.exists():
        frames.append(Screenshot.from_png(path.read_bytes()))
    for frame in frames:
        observation = recognizer.classify(frame, spans, "test", "recorded-ocr")
        assert observation and observation.classified_scene == expected
        observation.validate_for(frame)
        assert not observation.elements
        flow = BatchFreeDrawWorkflow(recognizer, set())
        assert flow.propose_local(observation).move.action == action
        nav = RecoveryNavigator(recognizer, "costume")
        assert nav.step(observation).move.action == action
        assert not nav.journal and not flow.submissions
        if action == "wait":
            flow.startup_waits = STARTUP_WAIT_LIMIT
            stopped = flow.propose_local(observation)
            assert stopped.move.action == "stop" and "上限" in stopped.reason


def test_partial_download_and_title_behind_unrecognized_dialog_do_not_authorize_input(recognizer):
    screen, spans = make_screen("title")
    modal = TextSpan(text="其他弹窗", score=1., bounds=Box(left=850, top=1300, right=1070, bottom=1360))
    assert recognizer.classify(screen, [*spans, modal], "test", "ocr") is None
    progress = TextSpan(text="38.65%", score=.5, bounds=Box(left=1541, top=2831, right=1697, bottom=2878))
    assert recognizer.classify(screen, [progress], "test", "ocr") is None


def test_title_on_last_recheck_resets_backoff_and_keeps_pending_navigation(recognizer):
    from app_automation.apps.browndust2.gacha_batch import BatchFreeDrawWorkflow, BatchGachaObserver
    from test_browndust_batch_gacha import BatchUI

    ui = BatchUI()
    ui.phase = "unknown"
    flow = BatchFreeDrawWorkflow(BatchGachaObserver(ui), set())
    unknown = flow.observer.observe(ui.screenshot())
    delays = [1, 2, 4, 8, 16]
    assert [flow.propose_local(unknown).move.args.seconds for _ in delays] == delays
    frame, text = make_screen("title")
    title = recognizer.classify(frame, text, "test", "ocr")
    decision = flow.propose_local(title)
    assert decision.move.action == "tap" and flow.node.id == "startup_enter"
    flow.action_executed(decision)
    pending = flow.pending
    for delay in delays:
        decision = flow.propose_local(unknown)
        assert decision.move.action == "wait" and decision.move.args.seconds == delay
        assert flow.pending is pending and flow.last_effect.status == "no_effect"
    assert flow.propose_local(unknown).move.action == "stop"
    assert flow.pending is pending and flow.visits == {"startup_enter": 1}
    assert flow.context()["observation"]["frame"]["fingerprint"] == unknown.frame.fingerprint


def arena_screen(*, shift=30, missing=None, dim=False, fee=False, duplicate=False, moved=False, low_score=False):
    import numpy as np
    screen, _ = make_screen("world")
    image = screen.image()
    pad = np.array(Image.open(RESOURCES / "world-dpad.png").convert("RGB"))
    pad = np.clip(pad.astype("int16") + shift, 0, 255).astype("uint8")
    image.paste(Image.fromarray(pad), (114, 2182))
    spans = []
    labels = (("season", "第163赛季·还剩2天", (550, 393, 904, 440)),
              ("ranking", "未进入名次|胜利分1600", (549, 453, 1090, 509)),
              ("stamina", "40/40+349", (1316, 216, 1602, 267)))
    for key, text, rect in labels:
        if key == missing:
            continue
        if moved and key == "season":
            rect = (550, 600, 904, 647)
        ImageDraw.Draw(image).rectangle(rect, fill=(90, 90, 90) if dim else "white")
        span = TextSpan(text=text, score=.4 if low_score else 1.0,
                        bounds=Box(left=rect[0], top=rect[1], right=rect[2], bottom=rect[3]))
        spans.append(span)
        if duplicate and key == "ranking":
            spans.append(span)
    if fee:
        spans.append(TextSpan(text="是否消耗钻石购买?", score=.1,
                              bounds=Box(left=800, top=1500, right=1200, bottom=1550)))
    stream = BytesIO(); image.save(stream, format="PNG")
    return Screenshot.from_png(stream.getvalue()), spans


@pytest.mark.parametrize("shift", [20, 25, 30])
def test_arena_translucent_pad_requires_independent_hud_and_exact_home(recognizer, shift):
    screen, spans = arena_screen(shift=shift)
    result = recognizer.classify(screen, spans, "test", "arena-ocr")
    assert result and result.classified_scene == STARTUP_WORLD
    result.validate_for(screen)
    assert result.element("startup_world_home").bounds == Box(left=895, top=2808, right=1007, bottom=2899)
    assert {e.detail for e in result.evidence} >= {"world-home", "world-arena-dpad"}
    assert recognizer.classify(screen, [], "test", "arena-ocr") is None


@pytest.mark.parametrize("fault", ["season", "ranking", "stamina", "dim", "fee", "duplicate", "moved", "low_score"])
def test_arena_variant_never_relaxes_the_missing_or_conflicting_hud(recognizer, fault):
    options = {"missing": fault} if fault in {"season", "ranking", "stamina"} else {fault: True}
    screen, spans = arena_screen(**options)
    assert recognizer.classify(screen, spans, "test", "arena-ocr") is None


def test_arena_hud_without_home_icon_cannot_authorize_return(recognizer):
    screen, spans = arena_screen()
    image = screen.image(); ImageDraw.Draw(image).rectangle((887, 2800, 1015, 2907), fill=(25, 25, 25))
    stream = BytesIO(); image.save(stream, format="PNG")
    assert recognizer.classify(Screenshot.from_png(stream.getvalue()), spans, "test", "arena-ocr") is None


@pytest.mark.parametrize("missing", ["Pre-Orders", "OPEN!", "7天内不再显示", "© NEOWIZ & GAMFS N Inc. All rights reserved.",
                                     "抽抽乐", "活动", "返回战场"])
def test_preorder_back_requires_every_independent_anchor(recognizer, missing):
    screen, spans = make_screen("preorder")
    spans = [span for span in spans if span.text != missing]
    assert recognizer.classify(screen, spans, "test", "preorder-ocr") is None


@pytest.mark.parametrize("fault", ["fee", "bright_home", "low_score"])
def test_preorder_ambiguity_cannot_authorize_navigation(recognizer, fault):
    screen, spans = make_screen("preorder")
    image = screen.image()
    if fault == "fee":
        spans.append(TextSpan(text="是否支付钻石购买?", score=.1,
                              bounds=Box(left=800, top=1500, right=1200, bottom=1550)))
    elif fault == "bright_home":
        ImageDraw.Draw(image).rectangle((114, 2332, 246, 2386), fill="white")
    elif fault == "low_score":
        spans = [span.model_copy(update={"score": .7}) if span.text == "OPEN!" else span for span in spans]
    output=BytesIO(); image.save(output, format="PNG")
    assert recognizer.classify(Screenshot.from_png(output.getvalue()), spans, "test", "preorder-ocr") is None


@pytest.mark.parametrize("decorative_cross", [False, True])
def test_preorder_graph_only_uses_back_without_any_tap_target(recognizer, decorative_cross):
    screen, spans = make_screen("preorder")
    if decorative_cross:
        image = screen.image()
        image.paste(Image.open(RESOURCES / "bonus-close.png"), (1478, 1456))
        output=BytesIO(); image.save(output, format="PNG")
        screen = Screenshot.from_png(output.getvalue())
    observation = recognizer.classify(screen, spans, "test", "preorder-ocr")
    assert observation.overlay_state == "present"
    assert observation.elements == []
    nodes = startup_nodes(STARTUP_ENTRIES)
    assert len({node.id for node in nodes}) == len(STARTUP_ENTRIES)
    flow = GraphWorkflow(recognizer, nodes, STARTUP_ENTRIES, id="preorder-test")
    decision = flow.propose_local(observation)
    assert flow.node.id == "startup_close_preorder"
    assert decision.move.action == "back"
    assert decision.target_bounds is None and not flow.node.target
