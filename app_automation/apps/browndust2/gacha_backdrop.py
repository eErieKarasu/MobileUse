"""Find a dismiss target on a dimmed Y700 lobby with an activity popup."""
import re

from PIL import ImageChops, ImageStat

from perception.observation import Evidence, ScreenObservation, VisualElement
from perception.text import normalized_text
from perception.types import Box
from . import gacha_overlay
from .gacha_perception import _brightness, _inside


STARTUP_ACTIVITY_BACKDROP = "gacha_startup_activity_backdrop"
_EVENT = re.compile(r"活动|活動|公告|簽到|签到|登[录錄入]加成|^登[录錄入]$")
_DETAIL = re.compile(r"活动|活動|公告|簽到|签到|加成|^登[录錄入]$|第\d+天|还剩\d+天|還剩\d+天")
_DIALOG_PROMPT = re.compile(
    r"^(?:支付|付款|[购購][买買]|充值)(?:确认|確認)[:?？]?$|"
    r"^(?:请|請)?(?:确认|確認)(?:支付|付款|[购購][买買]|充值)|"
    r"^是否.{0,32}(?:支付|付款|[购購][买買]|消耗|充值)|"
    r"^(?:是否)?允[许許].{0,32}(?:[访訪][问問]|存取|使用|[读讀]取|[发發]送通知)|"
    r"^(?:[权權]限(?:[请請]求|申[请請])|允[许許]|不允[许許]|仅此一次|僅此一次|"
    r"paymentconfirmation|confirmpurchase|permissionrequest|don[’']tallow|allow)$"
)
_CONFLICT = re.compile(
    r"是否|确[认定]|確[認定]|取消|同意|允许|允許|权限|權限|购买|購買|消耗|支付|充值|付[费費]|"
    r"下[载載]|更新|\b(?:confirm|cancel|allow|purchase|update|download)\b|[¥￥$€]|^([x×✕✖]|关闭|關閉)$"
)


def clear_backdrop(image, guard, *, allow_black):
    """Check original pixels throughout the margin around a proposed tap."""
    patch = image.crop((guard.left, guard.top, guard.right, guard.bottom)).convert("RGB")
    color = ImageStat.Stat(patch)
    if (not allow_black and max(color.mean) < 3) or any(high > 72 for _, high in color.extrema):
        return False
    width, height = patch.size
    for dx, dy in ((1, 0), (0, 1)):
        first = patch.crop((0, 0, width - dx, height - dy))
        neighbor = patch.crop((dx, dy, width, height))
        if any(high > 24 for _, high in ImageChops.difference(first, neighbor).getextrema()):
            return False
    return True


def _gutter(image, panel, spans):
    # Stable original-pixel targets in the side margins, away from system
    # gestures. Each candidate needs clear space around the entire tap box.
    for y in (1800, 1520, 1240, 2020):
        if not panel.top < y < panel.bottom:
            continue
        for x in (1740, 160):
            guard = Box(left=x - 96, top=y - 96, right=x + 96, bottom=y + 96)
            if guard.iou(panel) or any(guard.iou(span.bounds) for span in spans):
                continue
            if clear_backdrop(image, guard, allow_black=True):
                return guard, Box(left=x - 40, top=y - 40, right=x + 40, bottom=y + 40)
    return None


def identify_activity_overlay(image, spans, frame, observer_id, producer, background, detections, templates):
    """Prefer the panel's unique X. Check its gutter only for a recognized activity."""
    if not background:
        return None
    visible = gacha_overlay.visible_panel(image)
    if visible is None:
        return None
    panel, signature = visible
    inside = [span for span in spans if span.bounds.iou(panel)]
    if any(_DIALOG_PROMPT.search(normalized_text(span.text)) for span in inside):
        return None
    close, saw_close = gacha_overlay.classify_panel_close(image, panel, detections, templates)
    if close is not None:
        return gacha_overlay.OwnedClose(panel, close, signature)
    if saw_close:
        return None

    if any(_CONFLICT.search(normalized_text(span.text)) for span in inside):
        return None
    gray = image.convert("L")
    region = (panel.left, panel.top, panel.right, panel.bottom)
    labels = [span for span in inside
              if span.score >= .8 and _inside(span, region)
              and _DETAIL.search(normalized_text(span.text)) and _brightness(gray, span) >= 135]
    titles = [span for span in labels if _EVENT.search(normalized_text(span.text))]
    if not any(other.bounds.iou(title.bounds) == 0 for title in titles for other in labels):
        return None
    gutter = _gutter(image, panel, spans)
    if gutter is None:
        return None

    guard, bounds = gutter
    identity = [Evidence(source="ocr", producer=producer, frame_fingerprint=frame.fingerprint,
                         region=span.bounds, score=span.score, detail=span.text) for span in labels]
    boundary = Evidence(source="image", producer=producer, frame_fingerprint=frame.fingerprint,
                        region=panel, detail="暗色大厅上唯一的前景活动面板")
    margin = Evidence(source="image", producer=producer, frame_fingerprint=frame.fingerprint,
                      region=guard, detail="活动面板外无文字或控件的暗色遮罩")
    owner = VisualElement(id="startup_panel", key="startup_panel", role="dialog", bounds=panel,
                          attributes={"panel_signature": signature}, evidence=[boundary, *identity])
    target = VisualElement(id="startup_poster_backdrop", key="startup_poster_backdrop", role="button",
                           name="活动弹窗外的暗色遮罩", bounds=bounds, enabled=True, occluded=False,
                           attributes={"owner": owner.key}, evidence=[margin])
    return ScreenObservation(frame=frame, observer_id=observer_id, scene_id=STARTUP_ACTIVITY_BACKDROP,
                             scene_status="known", overlay_state="present", description="活动弹窗",
                             elements=[target, owner], evidence=[*background, *identity, boundary, margin])
