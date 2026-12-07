"""Identify the unobstructed lobby independently of any draw controls."""
import re
from . import RESOURCE_DIR

from .gacha_batch import CATEGORY_PAGE, BatchGachaObserver
from .gacha_perception import HOME, POOL, _brightness, _inside, _unique, _white_arrow
from .gacha_startup import STARTUP_WORLD, StartupRecognizer
from perception.observation import Evidence, ScreenObservation, VisualElement
from perception.template import TemplateDetector
from perception.text import normalized_text
from perception.types import Box


LOBBY = "startup_lobby"
# Fixed menu slots on the calibrated portrait layout. The seasonal banner and
# the destination of the bottom shortcut can vary with the player's last scene.
_MENU_GROUPS = {
    "social": (("我的小屋", (15, 580, 215, 680)), ("好友", (215, 580, 370, 680)), ("公会", (390, 580, 580, 680))),
    "main": (("角色", (320, 2305, 480, 2415)), ("背包", (540, 2305, 700, 2415)),
     ("剧情", (760, 2305, 920, 2415)), ("珍藏集", (960, 2305, 1160, 2415)),
     ("任务", (1180, 2305, 1380, 2415)), ("成就", (1400, 2305, 1600, 2415)),
     ("活动", (1620, 2305, 1830, 2415))),
    "shop": (("商店", (80, 2505, 285, 2615)), ("付费商店", (280, 2505, 525, 2615))),
    "shortcut": (("返回战场", (1200, 2820, 1500, 2970)),),
}


def _menu_labels(spans, gray, *, dimmed):
    labels = []
    count_groups = 0
    for group, slots in _MENU_GROUPS.items():
        found = [span for label, region in slots if (span := _unique(spans, region, label, .65))]
        # In the open lobby, at least two items in the main menu must be
        # readable. An open login poster may legitimately cover most of it.
        if not dimmed and group == "main" and len(found) < 2:
            return []
        if not found:
            continue
        # Mixed light and dim controls can belong to different visual layers.
        for span in found:
            brightness = _brightness(gray, span)
            if (dimmed and brightness >= 130) or (not dimmed and brightness < 180):
                return []
        count_groups += 1
        labels.extend(found)
    return labels if len(labels) >= 3 and count_groups >= 2 else []


class LobbyStartupRecognizer(StartupRecognizer):
    def dimmed_home(self, spans, gray):
        return _menu_labels(spans, gray, dimmed=True)


class StartGameObserver(BatchGachaObserver):
    id = "browndust2-startup-ocr-v1"
    startup_recognizer = LobbyStartupRecognizer
    detect_batch_animation = False

    def __init__(self, text):
        super().__init__(text)
        self.navigation = TemplateDetector(RESOURCE_DIR / "startup/world-navigation.yaml")
        self.fingerprint += ":lobby-menu-v1:" + self.navigation.fingerprint

    def _promo_background(self, spans, gray, home):
        return self.startup.dimmed_home(spans, gray)

    def _classify(self, screen, spans, deadline):
        observation = super()._classify(screen, spans, deadline)
        page = observation.classified_scene
        if observation.overlay_state == "present":
            return observation
        if page not in {HOME, "unknown", CATEGORY_PAGE, POOL, STARTUP_WORLD}:
            return observation
        frame = observation.frame
        if any(_inside(span, (300, 950, 1600, 2050)) and
               re.search(r"确认|確認|确定|確定|取消|是否|购买|購買|消耗|支付|充值|关闭|關閉", normalized_text(span.text))
               for span in spans):
            return ScreenObservation(frame=frame, observer_id=self.id, diagnostics=["前景可能有确认对话框"])
        if page == STARTUP_WORLD:
            return observation
        gray = screen.image().convert("L")
        if page in {CATEGORY_PAGE, POOL}:
            if _white_arrow(gray):
                bounds = Box(left=58, top=2826, right=153, bottom=2899)
                proof = Evidence(source="image", producer=self.fingerprint, frame_fingerprint=frame.fingerprint,
                                 region=bounds, detail="当前卡池页面左下角的白色返回箭头")
                back = VisualElement(id="lobby_back", key="lobby_back", role="button", name="返回",
                                     bounds=bounds, occluded=False, enabled=True, evidence=[proof])
                return observation.model_copy(update={"elements": [*observation.elements, back]})
            return observation

        labels = _menu_labels(spans, gray, dimmed=False)
        if labels:
            proof = [Evidence(source="ocr", producer=self.fingerprint, frame_fingerprint=frame.fingerprint,
                              region=span.bounds, score=span.score, detail=span.text) for span in labels]
            return ScreenObservation(frame=frame, observer_id=self.id, scene_status="known", scene_id=LOBBY,
                overlay_state="not_observed", description="大厅菜单", evidence=proof)

        # The exploration navigation bar also exists outside the arena. Verify
        # the home icon together with both flanking controls before tapping it.
        detection = self.navigation.detect(screen)
        match = {item.label: item for item in detection.detections}
        if not detection.truncated and len(detection.detections) == 3 and set(match) == {"home", "party", "bag"}:
            proof = [Evidence(source="template", producer=self.navigation.fingerprint,
                              frame_fingerprint=frame.fingerprint, region=item.bounds,
                              score=item.score, detail=item.label) for item in detection.detections]
            home = VisualElement(id="startup_world_home", key="startup_world_home", role="button", name="startup_world_home",
                                 bounds=match["home"].bounds, enabled=True, occluded=False, evidence=proof)
            return ScreenObservation(frame=frame, observer_id=self.id, scene_status="known", scene_id=STARTUP_WORLD,
                overlay_state="not_observed", evidence=proof, elements=[home], description="游戏内主页导航栏")
        return ScreenObservation(frame=frame, observer_id=self.id, diagnostics=["未识别到大厅或可核验的主页入口"])
