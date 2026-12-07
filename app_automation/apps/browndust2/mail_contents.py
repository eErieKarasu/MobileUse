"""Recognize variable contents inside the calibrated portrait mail panels."""
from perception.observation import Evidence
from perception.types import Box


_SIZE = (238, 380)  # One eighth of the calibrated Y700 viewport.
_ROW_TOPS = (51, 88, 126, 163, 201, 238, 276)


def _layout_matches(actual, expected, left_inset):
    """Keep the surrounding page visible even when a row or item changes."""
    import cv2
    import numpy as np

    difference = np.abs(actual[:, left_inset:] - expected[:, left_inset:]).mean(axis=2).astype("float32")
    # Score complete windows inside the game content.
    window = 12
    height, width = difference.shape
    means = cv2.blur(difference, (window, window), anchor=(0, 0))
    return means[:height - window + 1, :width - window + 1].max() <= 30


def _mail_rows(image, references, left_inset):
    import cv2
    import numpy as np

    expected = np.array(references["mail_empty"], dtype=np.int16)
    available = np.asarray(references["mail_available"], dtype=np.int16)
    # With a short list the middle is bare wallpaper. Remove the empty-state
    # illustration from that reference, retaining its local background tone.
    expected[149:191, 97:141] = expected[149:191, 96:97]
    # The tabs, counter and enabled action belong to the nonempty page.
    expected[318:] = available[318:]
    count = 0
    for index, top in enumerate(_ROW_TOPS):
        row = image[top:top + 35]
        left_edge = row[3:32, 14, 0] - row[3:32, 8, 0]
        right_edge = row[3:32, 223, 0] - row[3:32, 230, 0]
        edges = [(edge > 6).mean() >= .85 for edge in (left_edge, right_edge)]
        if not any(edges):
            continue
        title = row[3:12, 15:190]
        item = row[13:31, 203:220]
        text_area = row[3:19, 16:199].max(axis=2).astype("float32")
        if (not all(edges) or index != count or (title.min(axis=2) > 120).sum() < 12
                or (item.max(axis=2) > 120).sum() < 14 or cv2.blur(text_area, (6, 6)).max() > 185):
            return 0
        # Copy only the variable lines of text, expiry, and attachment. Check
        # their surrounding row chrome against a calibrated row, including
        # its empty bands where a popup or another panel would break the grid.
        reference_top = top if index < 5 else _ROW_TOPS[0]
        reference_row = expected[top:top + 35]
        reference_row[:, 12:226] = available[reference_top:reference_top + 35, 12:226]
        reference_row[3:19, 16:199] = row[3:19, 16:199]
        reference_row[24:32, 16:54] = row[24:32, 16:54]
        reference_row[12:33, 202:222] = row[12:33, 202:222]
        count += 1
    return count if count and _layout_matches(image, expected, left_inset) else 0


def _reward_cards(image, reference, left_inset):
    import numpy as np

    # The blue ribbon animates around one row of centered square item cards.
    # Its hue and the dark card corners survive changes in artwork or quantity.
    red, green, blue = image[162:218].transpose(2, 0, 1)
    ribbon = (blue - red > 50) & (blue - green > 22)
    left = image[[173, 177, 208], left_inset:58, 1]
    right = image[[173, 177, 208], ::-1, 1][:, left_inset:58]
    if np.ptp(left, axis=1).min() < 25 or np.abs(left - right).mean() > 5:
        return 0
    for count in range(1, 9):
        matches = ribbon.copy()
        for index in range(count):
            center = round(119 + 27.5 * (index - (count - 1) / 2))
            corners = image[[183, 201], center - 8]
            card = image[184:201, center - 9:center + 10]
            if (corners.max() > 100 or np.ptp(corners, axis=1).max() > 35
                    or (card.max(axis=2) > 125).sum() < 12):
                break
            matches[18:43, center - 12:center + 13] = True
        else:
            if matches[:, left_inset:].mean() > .99:
                expected = np.array(reference, dtype=np.int16)
                expected[162:218] = image[162:218]
                if _layout_matches(image, expected, left_inset):
                    return count
    return 0


def mail_contents(screen, original, recognizer, producer):
    """Use only a uniquely localized candidate from the reviewed mail manifest."""
    import numpy as np

    page = original.scene_id
    if (page not in {"mail_available", "reward"} or original.scene_status == "ambiguous"
            or (screen.width, screen.height) != (1904, 3040)
            or not {"mail_available", "mail_empty", "reward"} <= recognizer.references.keys()
            or any(reference.size != _SIZE for reference in recognizer.references.values())):
        return original
    result = recognizer.observe(screen)
    empty = next(c for c in result.candidates if c.page == "mail_empty")
    if page == "mail_available" and {"empty_message", "empty_counter", "claim_disabled"}.intersection(empty.matched):
        return original.model_copy(update={"scene_status": "unknown", "overlay_state": "unknown",
            "elements": [], "diagnostics": [*original.diagnostics, "领取按钮与空邮箱证据矛盾"]})
    if original.scene_status != "unknown":
        return original
    image = np.asarray(screen.image().resize(_SIZE), dtype=np.int16)
    left_inset = recognizer.config.layout_left_inset
    if page == "mail_available":
        count = _mail_rows(image, recognizer.references, left_inset)
        key, detail = "claim_all", f"普通邮箱里可见 {count} 行带附件的邮件"
        region = Box(left=96, top=408, right=1808, bottom=2488)
    else:
        count = _reward_cards(image, recognizer.references["reward"], left_inset)
        key, detail = "dismiss_reward", f"蓝色奖励栏中可见 {count} 张物品卡"
        region = Box(left=0, top=1296, right=1904, bottom=1744)
    if not count:
        return original
    evidence = Evidence(source="image", producer=producer, detail=detail,
                        region=region, frame_fingerprint=screen.fingerprint)
    return original.model_copy(update={"scene_status": "known", "overlay_state": "present" if page == "reward" else "not_observed",
        "description": detail, "elements": [original.element(key)], "evidence": [*original.evidence, evidence]})
