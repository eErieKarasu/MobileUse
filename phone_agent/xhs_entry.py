"""Measure the Xiaohongshu search capsule or magnifier in a proposed screenshot region."""
from core.schemas import TargetBounds


XHS_PACKAGE = "com.xingin.xhs"


def measure_search_entry(screen, hint):
    from phone_agent.control import ChatHalted
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise ChatHalted("本地搜索入口定位需要 OpenCV，未执行点击。") from exc

    w, h = hint.right - hint.left + 1, hint.bottom - hint.top + 1
    left, top = max(0, hint.left - w // 3), max(0, hint.top - h)
    crop = screen.image().crop((left, top, min(screen.width, hint.right + w // 3 + 1),
                                min(screen.height, hint.bottom + h + 1)))
    gray = np.asarray(crop.convert("L"))

    def magnifiers(patch):
        # A magnifier has a hollow round lens and a handle continuing down and right.
        background = int(np.median(patch))
        ink = (np.abs(patch.astype(np.int16) - background) > 20).astype(np.uint8)
        shapes, hierarchy = cv2.findContours(ink, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
        found = []
        for i, shape in enumerate(shapes):
            child = hierarchy[0, i, 2]
            if child < 0 or hierarchy[0, child, 0] >= 0:
                continue
            x, y, width, height = cv2.boundingRect(shape)
            hole = shapes[child]
            u, v, a, b = cv2.boundingRect(hole)
            if (min(a, b) < 5 or min(a, b) < .8 * max(a, b) or cv2.contourArea(hole) < .64 * a * b
                    or not (.50 * width <= a < width and .50 * height <= b < height)):
                continue
            tail_x, tail_y = x + width - u - a, y + height - v - b
            if (tail_x > u - x and tail_y > v - y
                    and ink[y + height - max(2, height // 8):y + height,
                            x + width - max(2, width // 8):x + width].any()):
                found.append((x, y, width, height))
        return found

    if w >= 2 * h:
        # Canny preserves the low-contrast outline on the captured gray-on-white toolbar.
        contours, _ = cv2.findContours(cv2.Canny(gray, 12, 28), cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        boxes = set()
        for contour in contours:
            x, y, width, height = cv2.boundingRect(contour)
            if (width < 2 * height or width < w / 2 or height < h / 4 or height > h * 2
                    or x == 0 or y == 0 or x + width == crop.width or y + height == crop.height
                    or cv2.contourArea(contour) < .78 * width * height):
                continue
            if len(magnifiers(gray[y:y + height, x:x + min(width, height * 3 // 2)])) == 1:
                boxes.add((x, y, width, height))
    else:
        boxes = {(x, y, width, height) for x, y, width, height in magnifiers(gray)
                 if min(w, h) / 4 <= min(width, height) <= max(w, h) * 1.5
                 and x > 0 and y > 0 and x + width < crop.width and y + height < crop.height}
    if len(boxes) == 1:
        x, y, width, height = boxes.pop()
        box = TargetBounds(left=left + x, top=top + y, right=left + x + width - 1, bottom=top + y + height - 1)
        # Padding recovers clipped edges. An unrelated icon wholly in the padding is not the proposed entry.
        if box.left <= hint.right and hint.left <= box.right and box.top <= hint.bottom and hint.top <= box.bottom:
            return box
