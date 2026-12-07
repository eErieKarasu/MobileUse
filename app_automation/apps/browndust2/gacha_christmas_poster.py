"""Dismissal target for the recorded Y700 anniversary Christmas preorder poster."""
from functools import lru_cache
from . import RESOURCE_DIR
import re

from PIL import Image, ImageChops, ImageStat

from .gacha_backdrop import clear_backdrop
from .gacha_overlay import panel_structure
from .gacha_perception import _brightness, _unique
from perception.observation import Evidence, ScreenObservation, VisualElement
from perception.text import normalized_text
from perception.types import Box


STARTUP_CHRISTMAS_PREORDER = "gacha_startup_christmas_preorder"
CHRISTMAS_POSTER_REFERENCE = RESOURCE_DIR / "startup/christmas-preorder-reference.png"
_ART = Box(left=324, top=402, right=1580, bottom=2390)
# Include the opt-out control under the artwork in the panel footprint.
_PANEL = Box(left=324, top=402, right=1580, bottom=2525)
_GUARD = Box(left=1640, top=1680, right=1840, bottom=1920)
_BACKDROP = Box(left=1700, top=1760, right=1780, bottom=1840)
_LABELS = (
    ((885, 1170, 1180, 1280), {"anniversary"}),
    ((535, 1270, 1435, 1585), {"christmas"}),
    ((605, 1610, 1285, 1825), {"事前预约启动", "事前預約啟動"}),
    ((1190, 2210, 1470, 2345), {"前往查看"}),
    ((1170, 2410, 1550, 2540), {"7天内不再显示", "7天內不再顯示"}),
)
_CONFLICT = re.compile(r"确认|確認|确定|確定|取消|是否|同意|购买|購買|消耗|支付|充值|下载|下載|^([x×✕✖]|关闭|關閉)$")


@lru_cache(maxsize=1)
def _reference():
    with Image.open(CHRISTMAS_POSTER_REFERENCE) as image:
        return image.convert("RGB")


def identify_christmas_poster(image, spans, frame, observer_id, producer, background):
    """The caller supplies OCR observations for its independently verified dimmed lobby."""
    if image.size != (1904, 3040) or not background:
        return None
    if any(span.bounds.iou(_GUARD) or (span.bounds.iou(_PANEL) and _CONFLICT.search(normalized_text(span.text)))
           for span in spans):
        return None
    labels = [_unique(spans, region, expected.__contains__, .85) for region, expected in _LABELS]
    if not all(labels):
        return None
    gray = image.convert("L")
    if any(_brightness(gray, label) < 160 for label in labels):
        return None

    # An exact-sized foreground anchored by text at its top, middle and footer.
    # Bound every thumbnail cell so an extra close icon or a nested dialog
    # cannot be hidden by averaging it against the other artwork.
    poster = image.crop((_ART.left, _ART.top, _ART.right, _ART.bottom)).convert("RGB")
    reference = _reference()
    sample = poster.resize(reference.size, Image.Resampling.BOX)
    difference = ImageStat.Stat(ImageChops.difference(sample, reference))
    if max(difference.mean) > 3 or any(high > 14 for _, high in difference.extrema):
        return None

    if not clear_backdrop(image, _GUARD, allow_black=False):
        return None

    evidence = [Evidence(source="ocr", producer=producer, frame_fingerprint=frame.fingerprint,
                         region=label.bounds, score=label.score, detail=label.text) for label in labels]
    art = Evidence(source="image", producer=producer, frame_fingerprint=frame.fingerprint,
                   region=_PANEL, detail="周年圣诞预约海报画面、边界及下方不再显示控件")
    gutter = Evidence(source="image", producer=producer, frame_fingerprint=frame.fingerprint,
                      region=_GUARD, detail="海报右侧无文字或控件的暗色遮罩")
    colors = poster.resize((8, 8), Image.Resampling.BOX).tobytes()
    signature = (colors + panel_structure(image, _ART)).hex()
    owner = VisualElement(id="startup_panel", key="startup_panel", role="dialog", bounds=_PANEL,
                          attributes={"panel_signature": signature}, evidence=[art, *evidence])
    target = VisualElement(id="startup_poster_backdrop", key="startup_poster_backdrop", role="button",
                           name="预约海报右侧的灰色区域", bounds=_BACKDROP, enabled=True, occluded=False,
                           attributes={"owner": owner.key}, evidence=[gutter])
    return ScreenObservation(frame=frame, observer_id=observer_id, scene_id=STARTUP_CHRISTMAS_PREORDER,
                             scene_status="known", overlay_state="present", description="周年圣诞预约海报",
                             evidence=[*background, *evidence, art, gutter], elements=[target, owner])
