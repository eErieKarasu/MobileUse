"""Read the card order from the diamond row and its illuminated pointer."""
from perception.observation import Evidence, VisualElement
from perception.types import Box


def _diamond_centers(image):
    import numpy as np
    # Even batches straddle the screen center. Odd batches center one slot there.
    gray = np.asarray(image.crop((0, 2660, 1904, 2754)).convert("L")).astype("int16")
    offset = np.arange(8, 36)
    slots = []
    for slot in range(-9, 10):
        cx = round(952 + 60.75 * slot)
        # Sample the four diagonal borders away from their rounded corners.
        for dx, dy in ((-1, -1), (-1, 1), (1, -1), (1, 1)):
            x = cx + dx * offset
            inner = gray[47 + dy * (42 - offset), x]
            outer = gray[47 + dy * (50 - offset), x]
            if ((inner >= 125) & (inner - outer > 26)).mean() < .80:
                break
        else:
            slots.append(slot)
    if not slots or slots != list(range(1 - len(slots), len(slots), 2)):
        return []
    return [round(952 + 60.75 * slot) for slot in slots]


def _pointer(image):
    import cv2
    import numpy as np
    top = 2752
    pixels = np.asarray(image.crop((0, top, 1904, 2808)).convert("RGB")).astype("int16")
    white = (pixels.min(axis=2) >= 230).astype("uint8")
    contours, _ = cv2.findContours(white, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    candidates = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if not (14 <= w <= 19 and 11 <= h <= 16 and x >= 6 and y >= 4 and x+w+6 <= 1904 and y+h+4 <= len(pixels)):
            continue
        corners = cv2.approxPolyDP(contour, 2.3, True).reshape(-1, 2)
        if len(corners) != 3:
            continue
        left, tip, right = sorted(corners.tolist())
        if abs(tip[0] - (x+w/2)) > 2 or tip[1] > y+1 or min(left[1], right[1]) < y+h-3:
            continue
        halo = pixels[y-4:y+h+4, x-6:x+w+6]
        red, green, blue = halo.transpose(2, 0, 1)
        if ((red >= 65) & (green >= 45) & (red-green > 9) & (green-blue > 25)).mean() >= .55:
            candidates.append(Box(left=x, top=y+top, right=x+w, bottom=y+h+top))
    return candidates[0] if len(candidates) == 1 else None


def batch_animation_progress(image, frame, producer):
    pointer = _pointer(image)
    if pointer is None:
        return None
    centers = _diamond_centers(image)
    index = next((i for i, x in enumerate(centers, 1) if abs(x - pointer.center[0]) <= 3), None)
    if index is None:
        return None
    bounds = Box(left=centers[0]-45, top=2660, right=centers[-1]+46, bottom=2808)
    row = Evidence(source="image", producer=producer, frame_fingerprint=frame.fingerprint, region=bounds,
                   detail=f"底部居中排列 {len(centers)} 枚菱形卡位")
    selected = Evidence(source="image", producer=producer, frame_fingerprint=frame.fingerprint, region=pointer,
                        detail=f"金色光晕中的白色上三角指向第 {index} 张")
    return VisualElement(id="batch_animation_progress", key="batch_animation_progress", role="image",
                         name="抽卡动画卡序", bounds=bounds, enabled=False,
                         attributes={"index": str(index), "total": str(len(centers))}, evidence=[row, selected])
