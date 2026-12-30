"""Decode the length-delimited scrcpy Annex B feed, without opening any input channel."""
from dataclasses import dataclass
from io import BytesIO
import struct
from time import monotonic

from PIL import Image, ImageChops, ImageStat


@dataclass(frozen=True)
class VideoSample:
    arrival: float
    image: Image.Image

    @classmethod
    def from_screen(cls, screen):
        image = screen.image()
        image.thumbnail((1024, 1024))
        return cls(screen.captured_at, image)

    @property
    def width(self):
        return self.image.width

    @property
    def height(self):
        return self.image.height

    def moved(self, previous):
        """A list moved substantially, even if a later frame returns to the same view."""
        if self.image.size != previous.image.size:
            return True
        delta = ImageChops.difference(self.image.resize((64, 64)), previous.image.resize((64, 64)))
        return max(ImageStat.Stat(delta).mean) > 9

    def matches_screen(self, screen, bounds):
        # Rotation or an overlay during inference can redirect a tap to a different control.
        # Compare at video scale; full-resolution proof is still checked before dispatch.
        if abs(self.width * screen.height / screen.width - self.height) > max(8, self.height * .02):
            return False
        native = screen.image().resize(self.image.size)

        def matches(first, second, size):
            diff = ImageChops.difference(first.resize(size), second.resize(size))
            return max(ImageStat.Stat(diff).mean) <= 6 and max(c[1] for c in diff.getextrema()) <= 60

        if not matches(self.image, native, (96, 96)):
            return False
        if bounds is None:
            return True
        box = (bounds.left, bounds.top, bounds.right + 1, bounds.bottom + 1)
        return matches(self.image.crop(box), native.crop(box), (32, 32))

    def changed(self, previous):
        if previous is None or self.image.size != previous.image.size:
            return True
        # Ignore encoder noise, but preserve a localized control or dialog appearing.
        size = (96, 96)
        diff = ImageChops.difference(self.image.resize(size), previous.image.resize(size))
        return max(ImageStat.Stat(diff).mean) > 1.5 or max(c[1] for c in diff.getextrema()) > 44

    def jpeg(self):
        buf = BytesIO()
        self.image.save(buf, format="JPEG", quality=82)
        return buf.getvalue()


def decode_samples(records):
    import av

    decoder = None
    config = b""
    for record in records:
        arrival = monotonic()
        kind, length, pts = struct.unpack_from(">BIQ", record)
        data = record[13:]
        if length != len(data) or kind not in (0, 1, 2):
            raise ValueError("Invalid video packet")
        if kind == 0:
            config = data
            decoder = None
            continue
        if decoder is None:
            if kind != 1 or not config:
                continue
            decoder = av.CodecContext.create("h264", "r")
            decoder.thread_count = 1  # no frame-thread lookahead on a stationary display
            data = config + data
        packet = av.Packet(data)
        packet.pts = pts
        for frame in decoder.decode(packet):
            yield VideoSample(arrival, frame.to_image())
