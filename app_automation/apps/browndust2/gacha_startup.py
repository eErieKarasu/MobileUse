"""Classify BrownDust2 startup screens and bind their local navigation targets."""
import hashlib
from . import RESOURCE_DIR
import re

from .gacha_christmas_poster import (
    CHRISTMAS_POSTER_REFERENCE, STARTUP_CHRISTMAS_PREORDER, identify_christmas_poster,
)
from .gacha_backdrop import STARTUP_ACTIVITY_BACKDROP, identify_activity_overlay
from .gacha_overlay import different_panel_art, same_close_panel
from .gacha_perception import HOME_PROMO, _brightness, _inside, _unique
from perception.observation import Evidence, FrameInfo, ObservationError, ScreenObservation, VisualElement
from perception.template import TemplateDetector
from perception.text import normalized_text
from perception.types import Box
from tasks.graph import GraphWorkflow, Node
from tasks.workflow import WorkflowScreenChanged, WorkflowViolation


STARTUP_TITLE = "gacha_startup_title"
STARTUP_WORLD = "gacha_startup_world"
STARTUP_LOADING = "gacha_startup_loading"
STARTUP_DOWNLOADING = "gacha_startup_downloading"
STARTUP_UPDATE_REQUIRED = "gacha_startup_update_required"
STARTUP_DOWNLOAD_REQUIRED = "gacha_startup_download_required"
STARTUP_WAIT_SCENES = {STARTUP_LOADING, STARTUP_DOWNLOADING}
STARTUP_WAIT_LIMIT = 90
UNKNOWN_RECHECK_DELAYS = (1, 2, 4, 8, 16)
_PERCENT = r"(?:100(?:\.0+)?|[0-9]{1,2}(?:\.[0-9]{1,2})?)%"
_DIALOG_BUTTONS = {"取消", "确认", "確認", "确定", "確定", "购买", "購買", "支付", "充值"}
STARTUP_LOGIN_MOVE = "gacha_startup_login_move"
STARTUP_LOGIN_CASINO = "gacha_startup_login_casino"
STARTUP_LOGIN_BONUS = "gacha_startup_login_bonus"
STARTUP_NOTICE = "gacha_startup_notice"
STARTUP_PREORDER = "gacha_startup_preorder"
STARTUP_OVERLAY = "gacha_startup_overlay"
PANEL_DISMISS_TARGETS = frozenset(("startup_close", "startup_poster_backdrop"))
_NAMED_PANELS = (("startup_close_move", STARTUP_LOGIN_MOVE), ("startup_close_casino", STARTUP_LOGIN_CASINO),
                 ("startup_close_bonus", STARTUP_LOGIN_BONUS), ("startup_close_notice", STARTUP_NOTICE))
_IDENTIFIED_PANELS = {scene for _, scene in _NAMED_PANELS} | {STARTUP_CHRISTMAS_PREORDER}
_BACK_PANELS = {STARTUP_PREORDER, HOME_PROMO}
_LOBBY_NODES = {"lobby_ready", "open_gacha", "recovery_open_gacha"}
STARTUP_RECOVERY_ENTRIES = ("startup_enter", "startup_home", *(node for node, _ in _NAMED_PANELS),
                            "startup_close_preorder", "startup_dismiss_christmas_preorder",
                            "startup_update_required", "startup_download_required")
STARTUP_ENTRIES = (*STARTUP_RECOVERY_ENTRIES, "startup_close_overlay", "startup_dismiss_activity")
STARTUP_SCENES = frozenset((STARTUP_TITLE, STARTUP_WORLD, STARTUP_LOADING,
                           STARTUP_DOWNLOADING, STARTUP_UPDATE_REQUIRED, STARTUP_DOWNLOAD_REQUIRED,
                           STARTUP_LOGIN_MOVE, STARTUP_LOGIN_CASINO, STARTUP_LOGIN_BONUS, STARTUP_NOTICE,
                           STARTUP_PREORDER, STARTUP_CHRISTMAS_PREORDER, STARTUP_OVERLAY, STARTUP_ACTIVITY_BACKDROP))


class StartupRecognizer:
    def __init__(self):
        self.detector = TemplateDetector(RESOURCE_DIR / "startup/detector.yaml")
        poster_digest = hashlib.sha256(CHRISTMAS_POSTER_REFERENCE.read_bytes()).hexdigest()
        self.fingerprint = f"browndust2-startup-v6:{self.detector.fingerprint}:{poster_digest}"

    def dimmed_home(self, spans, gray):
        anchors = [_unique(spans, region, label, .8) for region, label in (
            ((95, 2310, 270, 2410), "抽抽乐"), ((1630, 2310, 1810, 2410), "活动"),
            ((1210, 2820, 1480, 2970), "返回战场"))]
        return anchors if all(anchors) and max(_brightness(gray, span) for span in anchors) < 130 else []

    def classify(self, screen, spans, observer_id, producer):
        """Return a positively identified startup scene, or None for caller fallback."""
        if (screen.width, screen.height) != (1904, 3040):
            return None
        frame = FrameInfo.from_screen(screen)
        result = self.detector.detect(screen)
        if result.truncated:
            return None
        detections = {}
        for detection in result.detections:
            detections.setdefault(detection.label, []).append(detection)
        image = screen.image()
        gray = image.convert("L")

        def matched(name):
            found = detections.get(name, ())
            return found[0] if len(found) == 1 else None

        def read(region, text, minimum=.8):
            return _unique(spans, region, text, minimum)

        def ocr(span):
            return Evidence(source="ocr", producer=producer, frame_fingerprint=frame.fingerprint,
                            region=span.bounds, score=span.score, detail=span.text)

        def detection_evidence(found):
            return Evidence(source="template", producer=self.fingerprint, frame_fingerprint=frame.fingerprint,
                            region=found.bounds, score=found.score, detail=found.label)

        def template(name):
            return detection_evidence(matched(name))

        def scene(name, evidence, *, control=None, bounds=None, modal=False, owner=None):
            elements = []
            if control:
                elements.append(VisualElement(id=control, key=control, role="button", name=control,
                    bounds=bounds, enabled=True, occluded=False,
                    attributes={"owner": owner.key} if owner else {}, evidence=evidence))
            if owner:
                elements.append(owner)
            return ScreenObservation(frame=frame, observer_id=observer_id, scene_id=name, scene_status="known",
                overlay_state="present" if modal else "not_observed", evidence=evidence, elements=elements,
                description=name)

        # Update dialogs can leave bright title/loading text visible behind them.
        update = read((800, 1270, 1100, 1390), "更新通知")
        store = read((605, 1420, 1300, 1540), lambda text: "前往商店" in text and "需要更新" in text)
        if update and store and matched("title-logo"):
            return scene(STARTUP_UPDATE_REQUIRED, [ocr(update), ocr(store), template("title-logo")], modal=True)

        download_dialog = (read((850, 1030, 1050, 1160), "下载"),
                           read((715, 1155, 1170, 1260), "将下载游戏所需数据"),
                           read((385, 1540, 635, 1640), "下载容量"),
                           read((1015, 1910, 1200, 2020), "下载"))
        if all(download_dialog):
            return scene(STARTUP_DOWNLOAD_REQUIRED, [ocr(span) for span in download_dialog], modal=True)

        downloading = read((160, 2785, 395, 2900), "正在下载")
        progress = read((1490, 2785, 1740, 2900), re.compile(_PERCENT).fullmatch, .5)
        if downloading and progress:
            return scene(STARTUP_DOWNLOADING, [ocr(downloading), ocr(progress)])

        center_text = any(span.score >= .5 and _inside(span, (370, 1000, 1550, 2050)) for span in spans)
        checking = read((680, 2625, 1225, 2780), re.compile("正在确认下载容量(?:" + _PERCENT + ")?").fullmatch, .5)
        if checking and matched("title-logo") and not center_text:
            return scene(STARTUP_LOADING, [ocr(checking), template("title-logo")])

        title = read((550, 2550, 1380, 2805), "touchtostart")
        uid = read((70, 125, 600, 210), re.compile(r"uid:[0-9]{5,12}").fullmatch)
        if title and uid and matched("title-logo") and not center_text and _brightness(gray, title) >= 160:
            return scene(STARTUP_TITLE, [ocr(title), ocr(uid), template("title-logo")],
                         control="startup_start", bounds=Box(left=590, top=2640, right=1325, bottom=2765))

        loading = read((1650, 2790, 1875, 3000), re.compile(r"(?:100|[0-9]{1,2})%").fullmatch)
        if loading and matched("loading-logo"):
            return scene(STARTUP_LOADING, [ocr(loading), template("loading-logo")])
        for studio in ("splash-neowiz", "splash-gamfsn"):
            if matched(studio):
                return scene(STARTUP_LOADING, [template(studio)])

        # The lower navigation home icon and separate movement pad must both
        # be unobscured. The minimap/character artwork is deliberately unused.
        confirmation = any(_inside(span, (365, 1200, 1550, 1825)) and
                           re.search(r"确认|確認|购买|購買|是否|支付|消耗|充值", normalized_text(span.text))
                           for span in spans)
        if matched("world-home") and matched("world-dpad") and not confirmation:
            return scene(STARTUP_WORLD, [template("world-home"), template("world-dpad")],
                         control="startup_world_home", bounds=matched("world-home").bounds)

        # The arena uses the same translucent movement pad over animated
        # scenery. Its looser color match is usable only with three separate,
        # bright arena HUD anchors and the exact unobscured home icon.
        season = read((510, 360, 1160, 455), re.compile(r"第[1-9][0-9]{0,3}[赛賽]季[·•]?(?:还剩|還剩)[0-9]{1,3}天").fullmatch)
        ranking = read((510, 440, 1250, 530), re.compile(r"未[进進]入名次[|｜](?:胜|勝)利分[0-9]{1,6}").fullmatch)
        stamina = read((1240, 185, 1635, 295), re.compile(r"[0-9]{1,4}/[1-9][0-9]{0,3}(?:\+[0-9]{1,5})?").fullmatch)
        if (matched("world-home") and matched("world-arena-dpad") and not confirmation
                and all((season, ranking, stamina))
                and min(_brightness(gray, span) for span in (season, ranking, stamina)) >= 150):
            return scene(STARTUP_WORLD, [template("world-home"), template("world-arena-dpad"),
                                         *(ocr(span) for span in (season, ranking, stamina))],
                         control="startup_world_home", bounds=matched("world-home").bounds)

        # A darkened home behind a recognized panel prevents interpreting a
        # similar artwork or X on an unrelated foreground as a login notice.
        home = self.dimmed_home(spans, gray)
        if not home:
            return None
        background = [ocr(span) for span in home]
        # A confirmation over either kind of panel invalidates its close target.
        if confirmation:
            return None
        if not detections.keys() & {"login-close", "bonus-close", "notice-close"}:
            christmas = identify_christmas_poster(image, spans, frame, observer_id, producer, background)
            if christmas is not None:
                return christmas
        preorder = read((320, 1820, 1400, 2150), "pre-orders", .9)
        opened = read((320, 2030, 1000, 2320), "open", .9)
        suppress = read((1180, 2410, 1540, 2540), "7天内不再显示", .9)
        publisher = read((340, 2290, 960, 2380), "©neowiz&gamfsninc.allrightsreserved", .9)
        if (all((preorder, opened, suppress, publisher))
                and min(_brightness(gray, span) for span in (preorder, opened, suppress)) >= 200
                and _brightness(gray, publisher) >= 150):
            # This known poster darkens the home behind it. Its small artwork
            # does not establish a close glyph; expose no tap and use Android
            # back through the explicit navigation node instead.
            return scene(STARTUP_PREORDER, [*background, *(ocr(span) for span in
                         (preorder, opened, suppress, publisher))], modal=True)
        owner = identify_activity_overlay(image, spans, frame, observer_id, producer, background,
                                          result.detections, self.detector.templates)
        if isinstance(owner, ScreenObservation):
            return owner
        if owner is None:
            return None
        panel = owner.panel
        if any(_inside(span, (panel.left, panel.top, panel.right, panel.bottom)) and
               normalized_text(span.text) in _DIALOG_BUTTONS
               for span in spans):
            return None
        boundary = Evidence(source="image", producer=self.fingerprint, frame_fingerprint=frame.fingerprint,
                            region=panel, detail="前景面板边界与右上角唯一关闭按钮")
        owner_element = VisualElement(id="startup_panel", key="startup_panel", role="dialog", bounds=panel,
                                      attributes={"panel_signature": owner.signature}, evidence=[boundary])

        def close_scene(page, identity=()):
            return scene(page, [*background, detection_evidence(owner.close), boundary, *identity],
                         control="startup_close", bounds=owner.close.bounds, modal=True, owner=owner_element)

        # Historical identities are used by receipt recovery. Normal navigation
        # needs only the owned close button, including when event artwork changes.
        login = read((360, 535, 790, 660), "登录活动")
        days = [span for span in spans if span.score >= .8 and _inside(span, (350, 1420, 1550, 2000))
                and re.fullmatch(r"签到成功|第[1-9][0-9]?天", normalized_text(span.text))]
        for art, page in (("login-move", STARTUP_LOGIN_MOVE), ("login-casino", STARTUP_LOGIN_CASINO),
                          ("login-bonus", STARTUP_LOGIN_BONUS)):
            close = "bonus-close" if art == "login-bonus" else "login-close"
            if not (matched(art) and matched(close) and matched(close).bounds == owner.close.bounds
                    and len(days) >= 3):
                continue
            if art == "login-bonus":
                bonus = (read((330, 900, 760, 1180), "登录"), read((330, 1070, 760, 1360), "加成"))
                if not all(bonus):
                    continue
                labels = list(bonus)
            elif login:
                labels = [login]
            else:
                continue
            return close_scene(page, [template(art), *(ocr(span) for span in (*labels, *days))])

        notices = [span for span in spans if span.score >= .8 and _inside(span, (680, 790, 830, 2290))
                   and normalized_text(span.text) == "公告"]
        if (matched("notice-close") and matched("notice-close").bounds == owner.close.bounds
                and matched("notice-header") and len(notices) >= 3):
            return close_scene(STARTUP_NOTICE, [template("notice-header"), *(ocr(span) for span in notices)])
        return close_scene(STARTUP_OVERLAY)


def _dismissible_panel(observation):
    if observation is None or observation.scene_status != "known" or observation.overlay_state != "present":
        return None
    try:
        panel = observation.element("startup_panel")
    except ObservationError:
        return None
    for target in observation.elements:
        if (target.key in PANEL_DISMISS_TARGETS and target.attributes.get("owner") == panel.key
                and target.enabled and target.occluded is False and panel.role == "dialog"
                and not observation.uncertain_for({panel.key, target.key})):
            return panel
    return None


class StartupWorkflow(GraphWorkflow):
    closing_signature: str | None = None

    def action_dispatched(self, node):
        if node.target in PANEL_DISMISS_TARGETS:
            self.closing_signature = self.observation.element("startup_panel").attributes["panel_signature"]

    def transition_observed(self, node):
        if node.target in PANEL_DISMISS_TARGETS:
            self.closing_signature = None

    def startup_wait(self, observation, unclear_frames, navigation):
        page = observation.classified_scene
        if page == "unknown" and (not self.pending or self.pending.node.id in navigation):
            self.observation = observation
            self.node = None
            self.last_effect = self.effect(observation)
            if unclear_frames > len(UNKNOWN_RECHECK_DELAYS):
                return self._control("stop", "启动画面复查五次仍未识别，无法确认标题、加载、已知弹窗或任务入口")
            if self.pending:
                self.pending.waits = min(self.pending.waits + 1, self.pending.node.max_waits)
            return self._control("wait", f"重新观察未知启动画面（第 {unclear_frames} 次复查）",
                                 wait_seconds=UNKNOWN_RECHECK_DELAYS[unclear_frames - 1])
        if not self.pending and page in STARTUP_WAIT_SCENES:
            self.observation = observation
            self.node = self.last_effect = None
            phase = "游戏数据下载" if page == STARTUP_DOWNLOADING else "游戏启动加载"
            if self.startup_waits >= STARTUP_WAIT_LIMIT:
                return self._control("stop", phase + "观察次数已达上限，尚未确认任务入口")
            self.startup_waits += 1
            return self._control("wait", "等待" + phase)
        return None

    def _dismiss_target_changed(self, current, before, after):
        successor = self._match(self.node.next, current)
        if successor is None:
            return False
        changed_scene = self.observation.scene_id != current.scene_id
        if successor.target in PANEL_DISMISS_TARGETS and after is not None:
            if changed_scene:
                return True
            if before is None:
                return False
            first = self.observation.element(self.node.target)
            latest = current.element(successor.target)
            return (not first.bounds.supports_same_input(latest.bounds, (first.bounds.center,))
                    or different_panel_art(before.attributes.get("panel_signature"),
                                           after.attributes.get("panel_signature")))
        return changed_scene and (successor.scene in _BACK_PANELS or successor.id in _LOBBY_NODES)

    def validate_candidate(self, observation, decision):
        node = self.node
        if node is None or decision.move.action != node.action:
            return super().validate_candidate(observation, decision)
        back = node.action == "back" and node.scene in _BACK_PANELS
        if not back and node.target not in PANEL_DISMISS_TARGETS and node.id not in _LOBBY_NODES:
            return super().validate_candidate(observation, decision)
        current = self.current_observation(observation)
        original = self.observation
        if (original.observer_id != current.observer_id
                or (original.frame.width, original.frame.height) != (current.frame.width, current.frame.height)):
            raise WorkflowViolation("弹窗复拍的识别器或画面尺寸已改变")
        before, after = _dismissible_panel(original), _dismissible_panel(current)
        if node.id in _LOBBY_NODES:
            if original.scene_id != current.scene_id:
                popup = self._match(self.candidates, current)
                if popup and (popup.scene in _BACK_PANELS or (after is not None and popup.target in PANEL_DISMISS_TARGETS)):
                    raise WorkflowScreenChanged("点击或确认大厅前出现了弹窗，将按当前画面重新定位")
            return super().validate_candidate(current, decision)
        if (before is not None or back) and self._dismiss_target_changed(current, before, after):
            raise WorkflowScreenChanged("点击前复拍时弹窗已改变或目标已移动，将按当前画面重新定位")
        super().validate_candidate(current, decision)
        if back:
            return
        if before is None or after is None:
            raise WorkflowViolation("缺少关闭目标所属的前景弹窗")
        if not same_close_panel(before.bounds, after.bounds, before.attributes.get("panel_signature"),
                                after.attributes.get("panel_signature")):
            raise WorkflowViolation("点击前复拍时关闭目标所属的弹窗已改变")
        if self.node.target == "startup_poster_backdrop":
            for frame, panel in ((original, before), (current, after)):
                if frame.element(self.node.target).bounds.iou(panel.bounds) > 0:
                    raise WorkflowViolation("灰色遮罩点击区域与海报重叠")


def startup_nodes(successors):
    """Add these nodes and STARTUP_ENTRIES to the containing workflow.

    Long loading transitions are observed with bounded waits, without tapping.
    After a dismissal, require a new panel or a verified successor before another input.
    """
    return (
        Node("startup_enter", STARTUP_TITLE, "tap", "从已识别的登录标题进入游戏",
             target="startup_start", next=successors, max_waits=90, max_visits=2),
        Node("startup_home", STARTUP_WORLD, "tap", "从已识别的场景导航返回主页",
             target="startup_world_home", next=successors, max_waits=45, max_visits=2),
        *(Node(key, page, "tap", "点击前景弹窗右上角的关闭按钮",
               target="startup_close", overlays=("present",), next=successors, max_waits=12)
          for key, page in (*_NAMED_PANELS, ("startup_close_overlay", STARTUP_OVERLAY))),
        Node("startup_close_preorder", STARTUP_PREORDER, "back", "返回并关闭已识别的预购宣传弹窗",
             overlays=("present",), next=successors, max_waits=12, max_visits=2),
        Node("startup_dismiss_christmas_preorder", STARTUP_CHRISTMAS_PREORDER, "tap",
             "点击圣诞预约海报外的灰色遮罩", target="startup_poster_backdrop", label="海报外的灰色遮罩",
             overlays=("present",), next=successors, max_waits=12, max_visits=2),
        Node("startup_dismiss_activity", STARTUP_ACTIVITY_BACKDROP, "tap", "点击活动弹窗外的空白遮罩",
             target="startup_poster_backdrop", label="弹窗外的空白遮罩",
             overlays=("present",), next=successors, max_waits=12),
        Node("startup_update_required", STARTUP_UPDATE_REQUIRED, "stop", "启动遇到商店版本更新，请先更新客户端",
             overlays=("present",)),
        Node("startup_download_required", STARTUP_DOWNLOAD_REQUIRED, "stop", "启动遇到游戏数据下载确认，等待用户处理",
             overlays=("present",)),
    )


def startup_effect(pending, observation, effect, navigation=STARTUP_ENTRIES, closing_signature=None):
    """Keep a still-visible startup control pending rather than clicking again."""
    if pending and pending.node.id in navigation:
        if pending.node.target in PANEL_DISMISS_TARGETS and (panel := _dismissible_panel(observation)):
            # A restored navigation may only retain its named scene, without the old artwork.
            if pending.before in _IDENTIFIED_PANELS and observation.scene_id in _IDENTIFIED_PANELS:
                replaced = pending.before != observation.scene_id
            else:
                replaced = different_panel_art(closing_signature, panel.attributes.get("panel_signature"))
            return effect if replaced else effect.model_copy(update={"status": "no_effect"})
        if observation.classified_scene in STARTUP_WAIT_SCENES or observation.classified_scene == pending.before:
            return effect.model_copy(update={"status": "no_effect"})
    return effect
