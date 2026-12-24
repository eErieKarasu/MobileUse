"""Screenshot values and image comparisons, independent of the device transport."""
from __future__ import annotations

import hashlib
import io
import time
from dataclasses import dataclass

from PIL import Image, ImageChops, ImageStat, ImageFilter, ImageDraw, UnidentifiedImageError


class ScreenshotError(RuntimeError):
    pass


@dataclass(frozen=True)
class Screenshot:
    png: bytes
    width: int
    height: int
    captured_at: float
    fingerprint: str

    @classmethod
    def from_png(cls, data: bytes) -> "Screenshot":
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ScreenshotError("ADB did not return a PNG screenshot")
        try:
            with Image.open(io.BytesIO(data)) as source:
                source.load()
                if source.width * source.height > 25_000_000:
                    raise ScreenshotError("Screenshot dimensions exceed limit")
                rgb = source.convert("RGB")
                fingerprint = hashlib.sha256(rgb.tobytes()).hexdigest()
                return cls(data, rgb.width, rgb.height, time.monotonic(), fingerprint)
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
            raise ScreenshotError("Invalid or incomplete PNG screenshot") from exc

    def image(self) -> Image.Image:
        with Image.open(io.BytesIO(self.png)) as source:
            return source.convert("RGB")

    def difference(self, other: "Screenshot") -> float:
        """Mean absolute RGB difference in [0, 1]; no OCR or template matching."""
        if (self.width, self.height) != (other.width, other.height):
            return 1.0
        if self.fingerprint == other.fingerprint:
            return 0.0
        a = self.image().resize((160, 160))
        b = other.image().resize((160, 160))
        return sum(ImageStat.Stat(ImageChops.difference(a, b)).mean) / (3 * 255)

    def max_tile_difference(self, other: "Screenshot") -> float:
        """Local changes must not disappear into a mostly unchanged full-screen average."""
        if (self.width, self.height) != (other.width, other.height):
            return 1.0
        if self.fingerprint == other.fingerprint:
            return 0.0
        delta = ImageChops.difference(self.image().resize((160, 160)),
                                     other.image().resize((160, 160)))
        return max(sum(ImageStat.Stat(delta.crop((x, y, x + 20, y + 20))).mean) / (3 * 255)
                   for x in range(0, 160, 20) for y in range(0, 160, 20))

    def target_difference(self, other: "Screenshot", bounds, *, include_context: bool = True,
                          brightness_tolerance: int = 0) -> float:
        """Compare the complete target, optionally including surrounding context."""
        if (self.width, self.height) != (other.width, other.height):
            return 1.0
        if self.fingerprint == other.fingerprint:
            return 0.0
        padding = max(16, round(min(bounds.right - bounds.left, bounds.bottom - bounds.top) * 0.15)) if include_context else 0
        box = (max(0, bounds.left - padding), max(0, bounds.top - padding),
               min(self.width, bounds.right + padding + 1), min(self.height, bounds.bottom + padding + 1))
        first, last = self.image().crop(box), other.image().crop(box)
        if brightness_tolerance:
            # A single bounded luminance offset preserves local changes to text, shape and colour.
            shift = round(ImageStat.Stat(last.convert("L")).mean[0] - ImageStat.Stat(first.convert("L")).mean[0])
            shift = min(brightness_tolerance, max(-brightness_tolerance, shift))
            if shift:
                first = first.point(lambda value: value + shift)
        delta = ImageChops.difference(first, last)
        if not delta.getbbox():
            return 0.0
        # Small tiles catch changed text, prices, overlays or a shifted button even in a large box.
        scores = []
        for y in range(0, delta.height, 16):
            for x in range(0, delta.width, 16):
                patch = delta.crop((x, y, min(x + 16, delta.width), min(y + 16, delta.height)))
                scores.append(sum(ImageStat.Stat(patch).mean) / (3 * 255))
        return max(scores)

    def novel_change(self, reviewed: "Screenshot", latest: "Screenshot", *, samples=()) -> float:
        """Reject new changes outside the motion already compared by the visual guard.

        This is an additional pixel gate, never an independent assertion of semantic safety.
        """
        if len({(s.width, s.height) for s in (self, reviewed, latest, *samples)}) != 1:
            return 1.0
        images = [s.image().resize((320, 320)) for s in (self, reviewed, latest)]
        old_delta = ImageChops.difference(images[0], images[1])
        channels = old_delta.split()
        prior_motion = ImageChops.lighter(ImageChops.lighter(channels[0], channels[1]), channels[2])
        for sample in samples:
            delta = ImageChops.difference(sample.image().resize((320, 320)), images[1])
            channels = delta.split()
            prior_motion = ImageChops.lighter(prior_motion,
                ImageChops.lighter(ImageChops.lighter(channels[0], channels[1]), channels[2]))
        prior_motion = prior_motion.point(lambda value: 255 if value > 8 else 0).filter(ImageFilter.MaxFilter(9))
        new_delta = ImageChops.difference(images[1], images[2])
        uncovered = Image.composite(Image.new("RGB", new_delta.size), new_delta, prior_motion)
        return max(sum(ImageStat.Stat(uncovered.crop((x, y, x + 20, y + 20))).mean) / (3 * 255)
                   for x in range(0, 320, 20) for y in range(0, 320, 20))

    def target_context_novel_change(self, reviewed: "Screenshot", latest: "Screenshot", bounds, *, samples=()) -> float:
        """Full-resolution novelty around a target; never mask its protected interior.

        The global downsampled motion check can miss small nearby overlays. This
        additional check uses original pixels, a small motion margin, and fine tiles.
        Changes inside the complete target are checked separately without any mask.
        """
        if len({(s.width, s.height) for s in (self, reviewed, latest, *samples)}) != 1:
            return 1.0
        padding = max(16, round(min(bounds.right - bounds.left, bounds.bottom - bounds.top) * 0.15))
        box = (max(0, bounds.left - padding), max(0, bounds.top - padding),
               min(self.width, bounds.right + padding + 1), min(self.height, bounds.bottom + padding + 1))
        images = [s.image().crop(box) for s in (self, reviewed, latest)]
        old = ImageChops.difference(images[0], images[1])
        channels = old.split()
        motion = ImageChops.lighter(ImageChops.lighter(channels[0], channels[1]), channels[2])
        for sample in samples:
            delta = ImageChops.difference(sample.image().crop(box), images[1])
            channels = delta.split()
            motion = ImageChops.lighter(motion,
                ImageChops.lighter(ImageChops.lighter(channels[0], channels[1]), channels[2]))
        motion = motion.point(lambda value: 255 if value > 8 else 0).filter(ImageFilter.MaxFilter(5))
        delta = ImageChops.difference(images[1], images[2])
        uncovered = Image.composite(Image.new("RGB", delta.size), delta, motion)
        # The target interior has its own strict pixel/OCR gate. This metric is
        # exclusively for new changes in the surrounding context.
        ImageDraw.Draw(uncovered).rectangle((bounds.left - box[0], bounds.top - box[1],
                                             bounds.right - box[0], bounds.bottom - box[1]), fill="black")
        return max(sum(ImageStat.Stat(uncovered.crop((x, y, min(x + 16, delta.width),
                                                      min(y + 16, delta.height)))).mean) / (3 * 255)
                   for y in range(0, delta.height, 16) for x in range(0, delta.width, 16))
