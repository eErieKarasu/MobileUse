"""Recognize the lobby envelope and ordinary mailbox on the portrait Y700 layout."""
import hashlib
from pathlib import Path

from PIL import Image

from .mail_contents import mail_contents
from .gacha_overlay import has_interior_panel
from perception.observation import Evidence, ScreenObservation, VisualElement
from perception.pages import PageRecognizer
from perception.resources import resource_file
from perception.template_observer import TemplatePageObserver
from perception.types import Box


_ASSETS = Path("games/browndust2/resources/detectors/mail-lobby")
# Original-pixel crop origins of white glyphs. The envelope excludes its badge.
_GLYPHS = {"envelope": (1452, 314), "friends": (256, 605),
           "tasks": (1248, 2248), "bag": (582, 2251)}


def _shape_weights(glyph):
    """Score bright strokes against the gaps just inside and outside their edges."""
    import cv2
    import numpy as np

    strokes = glyph >= 220
    # Skip the antialiased pixels touching each stroke. Sample the next two
    # pixels of its outline, beyond which the animated background can vary.
    near = cv2.dilate(glyph, np.ones((3, 3), np.uint8))
    outer = cv2.dilate(glyph, np.ones((7, 7), np.uint8))
    gaps = (outer >= 220) & (near < 220)
    if not strokes.any() or not gaps.any():
        raise ValueError("Lobby glyph requires visible strokes and contrasting gaps")
    weights = np.zeros(glyph.shape, np.float32)
    weights[strokes] = 1 / strokes.sum()
    weights[gaps] = -1 / gaps.sum()
    return weights


class MailPageObserver(TemplatePageObserver):
    id = "browndust2-mail-pages-v1"

    def __init__(self, recognizer, project_root: Path):
        import numpy as np

        super().__init__(recognizer)
        digest = hashlib.sha256((self.fingerprint + ":variable-mail-panels-v4:lobby-shapes-v1").encode())
        self.shape_weights = {}
        for name in _GLYPHS:
            with Image.open(resource_file(project_root, str(_ASSETS / (name + ".png")))) as image:
                glyph = np.array(image.convert("L"))
            self.shape_weights[name] = _shape_weights(glyph)
            digest.update(glyph.tobytes())
        self.fingerprint = digest.hexdigest()

    def observe(self, screen):
        original = super().observe(screen)
        if original.scene_id in {"mail_available", "reward"}:
            return mail_contents(screen, original, self.recognizer, self.fingerprint)
        if (original.scene_status != "unknown" or original.scene_id not in (None, "home")
                or (screen.width, screen.height) != (1904, 3040)):
            return original
        import cv2
        import numpy as np

        image = screen.image()
        matches = {}
        for name, (left, top) in _GLYPHS.items():
            weights = self.shape_weights[name]
            height, width = weights.shape
            left, top = left - 5, top - 5
            roi = image.crop((left, top, left + width + 10, top + height + 10))
            bright = (np.asarray(roi).min(axis=2) >= 220).astype(np.float32)
            # Bright fraction on strokes minus bright fraction in the gaps.
            # A solid white patch scores zero regardless of its position.
            scores = cv2.matchTemplate(bright, weights, cv2.TM_CCORR)
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            if score < 0.96:
                return original
            x, y = left + x, top + y
            bounds = Box(left=x, top=y, right=x + width, bottom=y + height)
            matches[name] = Evidence(source="template", producer=self.fingerprint, frame_fingerprint=screen.fingerprint,
                                     region=bounds, detail=name, score=min(score, 1))
        # A center dialog may leave every menu glyph lit. Repeat the panel check
        # on the final capture as well as the proposal and independent review.
        reduced = np.asarray(image.convert("L").resize((238, 380)))
        if has_interior_panel(cv2, reduced, (0, 0, 238, 380)):
            return original
        envelope = matches["envelope"]
        box = envelope.region
        target = VisualElement(id="lobby_envelope", key="open_mail", name="邮件入口", role="icon",
            bounds=Box(left=box.left - 22, top=box.top - 29, right=box.right + 33, bottom=box.bottom + 22),
            evidence=[envelope])
        # The animated lobby relies on structural evidence in addition to its
        # glyphs. The workflow reviews these candidates before dispatch.
        panel_check = Evidence(source="image", producer=self.fingerprint, frame_fingerprint=screen.fingerprint,
            detail="当前画面未检测到中央面板")
        observation = ScreenObservation(frame=original.frame, observer_id=original.observer_id,
            scene_status="known", scene_id="home", overlay_state="not_observed",
            description="大厅右上角信封与好友、任务、背包菜单可见", evidence=[*matches.values(), panel_check], elements=[target])
        observation.validate_for(screen)
        return observation


def build_mail_observer(binding, root):
    if binding.resource is None or binding.parameters:
        raise ValueError("Mail page recognition requires a page manifest and no extra parameters")
    return MailPageObserver(PageRecognizer(resource_file(root, binding.resource)), root)
