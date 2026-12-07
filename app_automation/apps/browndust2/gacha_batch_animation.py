"""Identify the two playback controls on a Y700 portrait batch-draw animation."""
import re
from functools import lru_cache
from . import RESOURCE_DIR

from .gacha_batch_progress import batch_animation_progress
from perception.observation import Evidence, ScreenObservation, VisualElement
from perception.text import normalized_text
from perception.types import Box


BATCH_ANIMATION = "gacha_batch_animation"
_SEARCH = (1150, 190, 1904, 690)
_SKIP_ORIGIN = (1742, 381)
_PLAY_PATCH = (1553, 389, 1593, 427)
_PLAY_CENTER = (1571, 408)
_CONTROL_STRIP = (1516, 352, 1830, 466)
_CONFLICT = re.compile(r"确认|確認|确定|確定|是否|取消|购买|購買|支付|消耗|充值|抽抽[乐樂][记記][录錄]|抽[0-9]+次|抽取[结結]果")


@lru_cache(maxsize=2)
def _template(control):
    import cv2
    path = RESOURCE_DIR / "gacha" / f"batch-animation-{control}.png"
    template = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if template is None:
        raise ValueError(f"Missing batch animation control template: {path.name}")
    return template


def _has_play_ring(white, cx, cy):
    """Both rotating arrow arcs remain visible around the static play triangle."""
    import numpy as np
    y, x = np.ogrid[-40:41, -40:41]
    radius_squared = x*x + y*y
    ring = (radius_squared >= 32**2) & (radius_squared <= 40**2)
    patch = white[cy-40:cy+41, cx-40:cx+41]
    return all(.22 <= (patch[ring & horizontal & vertical] > 0).mean() <= .68
               for horizontal in (x < 0, x >= 0) for vertical in (y < 0, y >= 0))


def classify_batch_animation(image, spans, frame, observer_id, producer):
    """Localize paired controls, or report a plainly blank strip on a dark transition."""
    if (frame.width, frame.height) != (1904, 3040) or any(
            _CONFLICT.search(normalized_text(span.text)) for span in spans):
        return None

    # A template mismatch alone cannot separate consecutive appearances. Only
    # report disappearance when the whole toolbar is blank on a dark frame.
    if not spans:
        strip_colors = image.crop(_CONTROL_STRIP).convert("RGB").getextrema()
        blank_strip = all(high <= 32 and high - low <= 2 for low, high in strip_colors)
        if blank_strip and all(high <= 32 for _, high in image.convert("RGB").getextrema()):
            left, top, right, bottom = _CONTROL_STRIP
            bounds = Box(left=left, top=top, right=right, bottom=bottom)
            blank = Evidence(source="image", producer=producer, frame_fingerprint=frame.fingerprint,
                             region=bounds, detail="暗色过场中两枚动画控件所在区域均为空")
            strip = VisualElement(id="batch_animation_controls_blank", key="batch_animation_controls_blank",
                                  role="image", name="动画控件区域为空", bounds=bounds, enabled=False, evidence=[blank])
            return ScreenObservation(frame=frame, observer_id=observer_id, evidence=[blank], elements=[strip])

    import cv2
    import numpy as np
    left, top, _, _ = _SEARCH
    rgb = np.asarray(image.crop(_SEARCH).convert("RGB"))
    white = (rgb.min(axis=2) >= 242).astype("uint8") * 255
    skip = _template("skip")
    scores = cv2.matchTemplate(white, skip, cv2.TM_CCOEFF_NORMED)
    _, skip_score, _, (x, y) = cv2.minMaxLoc(scores)
    dx, dy = left + x - _SKIP_ORIGIN[0], top + y - _SKIP_ORIGIN[1]
    if skip_score < .94 or abs(dx) > 8 or abs(dy) > 8:
        return None
    # Adjacent alignment peaks belong to the same physical glyph.
    scores[max(y-8, 0):y+9, max(x-8, 0):x+9] = -1
    if scores.max() >= .85:
        return None

    px, py, right, bottom = _PLAY_PATCH
    play_patch = white[py+dy-top:bottom+dy-top, px+dx-left:right+dx-left]
    play_score = float(cv2.matchTemplate(play_patch, _template("play"), cv2.TM_CCOEFF_NORMED).item())
    cx, cy = _PLAY_CENTER[0] + dx, _PLAY_CENTER[1] + dy
    if play_score < .94 or not _has_play_ring(white, cx-left, cy-top):
        return None

    bounds = Box(left=x+left, top=y+top, right=x+left+skip.shape[1], bottom=y+top+skip.shape[0])
    skip_icon = Evidence(source="template", producer=producer, frame_fingerprint=frame.fingerprint,
                         region=bounds, score=min(1., skip_score), detail="白色双箭头与末端竖线")
    play_icon = Evidence(source="image", producer=producer, frame_fingerprint=frame.fingerprint,
                         region=Box(left=cx-48, top=cy-48, right=cx+49, bottom=cy+49),
                         score=min(1., play_score), detail="快进左侧的环形播放控件")
    target = VisualElement(id="batch_animation_skip", key="batch_animation_skip", role="button",
                           name="抽卡动画快进", bounds=bounds, enabled=True, occluded=False,
                           evidence=[skip_icon, play_icon])
    progress = batch_animation_progress(image, frame, producer)
    return ScreenObservation(frame=frame, observer_id=observer_id, scene_id=BATCH_ANIMATION,
                             scene_status="known", overlay_state="not_observed", description="抽卡动画",
                             evidence=[skip_icon, play_icon], elements=[target, progress] if progress else [target])
