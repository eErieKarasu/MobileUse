"""Visual reference for a short-lived tap marker on the live mirror."""
from base64 import b64encode
from time import time

from PIL import Image


def make_chat_target(screen, x, y, bounds=None, *, serial):
    width, height = screen.width, screen.height
    if not serial or not (0 <= x < width and 0 <= y < height):
        return None
    box = None if bounds is None else [bounds.left, bounds.top, bounds.right, bounds.bottom]
    # Compare both the overall page and the area around the tap. The video and
    # screencap may have different sizes and slightly different codec colors.
    radius = max(16, min(width, height) // 12)
    region = [max(0, x - radius), max(0, y - radius),
              min(width, x + radius + 1), min(height, y + radius + 1)]
    image = screen.image()
    signature = bytearray()
    for crop in (None, region):
        tile = image.resize((16, 16), Image.Resampling.BOX, box=crop)
        signature.extend(tile.tobytes())
    return dict(serial=serial, width=width, height=height, x=x, y=y, bounds=box,
                region=region, sample=b64encode(signature).decode("ascii"),
                expires_at=round(time() * 1000) + 2000)
