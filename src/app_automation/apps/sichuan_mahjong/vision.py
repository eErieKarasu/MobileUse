"""Local projection reader. Coordinates are pixels of the profile's reference frame."""
from __future__ import annotations

from functools import cached_property
from pathlib import Path
import re
from typing import Annotated, Literal

from PIL import Image, ImageStat, ImageChops
from pydantic import Field, model_validator

from core.schemas import StrictModel
from perception.types import Box
from .state import Board, TILES

RESOURCES = Path(__file__).with_name('resources')


def _scaled_box(box, scale):
    return tuple(round(value * scale) for value in (box.left, box.top, box.right, box.bottom))


class TileReader:
    def __init__(self, faces=None):
        try:
            import cv2
            import numpy as np
        except ImportError as exc:
            raise ValueError('读牌需要安装视觉依赖：pip install -e ".[vision]"') from exc
        self.cv, self.np = cv2, np
        with Image.open(faces or RESOURCES / 'faces.png') as atlas:
            if atlas.width % 9 or atlas.height % 3:
                raise ValueError('牌面模板应为 9 列、3 行，顺序为万、条、筒')
            w, h = atlas.width // 9, atlas.height // 3
            self.faces = np.stack([self.features(atlas.crop((i*w, j*h, (i+1)*w, (j+1)*h)))
                                   for j in range(3) for i in range(9)])

    def features(self, face):
        # Compare colored ink with the nearest and second nearest glyph. Avoid
        # rounded corners and the shared white border dominating similarity.
        arr = self.np.asarray(face.convert('RGB').resize((27, 36), Image.Resampling.BILINEAR),
                              dtype='float32')[2:-2, 2:-2]
        ink = self.np.maximum(235 - arr, 0)
        vectors = []
        for size in ((23, 32), (9, 12), (4, 6)):
            feature = self.cv.resize(ink, size, interpolation=self.cv.INTER_AREA).ravel()
            vectors.append(feature / max(1., float(self.np.linalg.norm(feature))))
        return self.np.concatenate(vectors) / len(vectors)**.5

    def read(self, image):
        return [tile for tile, _ in self.read_faces(image)]

    def read_faces(self, image):
        rgb = self.np.asarray(image.convert('RGB'))
        white = (rgb.min(axis=2) > 192).astype('uint8')
        stats = self.cv.connectedComponentsWithStats(white)[2][1:]
        boxes = [(x, y, w, h) for x, y, w, h, area in stats
                 if w >= 10 and h >= 14 and .46 <= w/h <= 1.03 and area >= w*h*.20]
        # Rows may have slightly uneven baselines.
        boxes.sort(key=lambda b: b[1])
        groups = []
        for box in boxes:
            if not groups or box[1] - groups[-1][0][1] > min(box[3], groups[-1][0][3]) * .45:
                groups.append([])
            groups[-1].append(box)
        tiles = []
        for group in groups:
            for x, y, w, h in sorted(group):
                scores = self.faces @ self.features(image.crop((x, y, x+w, y+h)))
                runner, first = self.np.argsort(scores)[-2:]
                if scores[first] < .78 or scores[first] - scores[runner] < .025:
                    raise ValueError(f'牌面不清晰，请核对区域内 ({x}, {y}) 的牌')
                tiles.append((TILES[first], (x, y, w, h)))
        return tiles


class Reference(StrictModel):
    image: str
    box: Box | None = None  # Omit for an already cropped template.


class Indicator(StrictModel):
    box: Box
    values: Annotated[dict[str, Reference], Field(min_length=1)]


class TileZone(StrictModel):
    box: Box
    rotation: Literal[0, 90, 180, 270] = 0
    empty: Reference | None = None


class MeldZone(TileZone):
    # Some clients place the fourth tile directly on top of the center tile.
    # Enable only after this client convention has been checked on a kong.
    raised_middle_kong: bool = False


class SeatLayout(StrictModel):
    river: list[TileZone]
    melds: list[MeldZone]
    revealed: list[TileZone]
    missing: Indicator
    won: Indicator


class Layout(StrictModel):
    width: Annotated[int, Field(gt=0)]
    height: Annotated[int, Field(gt=0)]
    faces: str | None = None
    hand: TileZone
    drawn: TileZone | None = None
    phase: Indicator
    offers: Indicator
    incoming_seat: Indicator
    last_kong_gain: Indicator | None = None
    remaining: Indicator | Box  # A bare box uses the existing local OCR backend.
    seats: Annotated[list[SeatLayout], Field(min_length=4, max_length=4)]

    @model_validator(mode='after')
    def valid_regions(self):
        def check(value):
            if isinstance(value, Box):
                if not value.fits(self.width, self.height):
                    raise ValueError('观察框超出参考画面')
            elif isinstance(value, Reference):
                return
            elif isinstance(value, StrictModel):
                for key in type(value).model_fields:
                    check(getattr(value, key))
            elif isinstance(value, list):
                for elem in value:
                    check(elem)
        check(self)
        return self


class TableReader:
    def __init__(self, profile: Path):
        self.layout = Layout.model_validate_json(profile.read_text(encoding='utf-8'))
        self.root = profile.resolve().parent
        self.templates = {}
        self.tiles = TileReader(self.resource(self.layout.faces) if self.layout.faces else None)

    def resource(self, name):
        path = (self.root / name).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError('模板图片必须位于布局目录内')
        return path

    def reference(self, ref):
        key = ref.model_dump_json()
        if key not in self.templates:
            with Image.open(self.resource(ref.image)) as source:
                if ref.box is not None and not ref.box.fits(*source.size):
                    raise ValueError('标定模板超出参考图')
                image = source.crop(_scaled_box(ref.box, 1)) if ref.box else source
                self.templates[key] = image.convert('RGB')
        return self.templates[key]

    def distance(self, observed, ref):
        target = self.reference(ref)
        delta = ImageChops.difference(observed.resize(target.size), target)
        return sum(ImageStat.Stat(delta).rms) / (3 * 255)

    @cached_property
    def ocr(self):
        from perception.rapid_text import RapidOcrTextBackend
        return RapidOcrTextBackend()

    def observe(self, image):
        layout = self.layout
        scale = image.width / layout.width
        if abs(image.height - layout.height * scale) > 2:
            raise ValueError('投屏宽高比与标定不同，请重新选择窗口或布局')
        image = image.convert('RGB')

        def crop(box):
            return image.crop(_scaled_box(box, scale))

        def value(field):
            sample = crop(field.box)
            ranked = sorted((self.distance(sample, ref), label) for label, ref in field.values.items())
            if ranked[0][0] > .09 or (len(ranked) > 1 and ranked[1][0] - ranked[0][0] < .02):
                raise ValueError(f'标记未知或被遮挡：{field.box.left},{field.box.top}')
            return ranked[0][1]

        def read_faces(field):
            observed = crop(field.box)
            faces = self.tiles.read_faces(observed.rotate(field.rotation, expand=True))
            if not faces and field.empty and self.distance(observed, field.empty) < .055:
                return []
            if not faces:
                raise ValueError(f'未识别到牌或已标定的空区域：{field.box.left},{field.box.top}')
            return faces

        def zone(field):
            return [tile for tile, _ in read_faces(field)]

        phase = value(layout.phase)
        if phase == 'waiting':
            return None

        def row(zones):
            return [tile for field in zones for tile in zone(field)]

        seats = []
        for seat in layout.seats:
            melds = []
            for field in seat.melds:
                faces = read_faces(field)
                if faces:
                    tiles = [tile for tile, _ in faces]
                    if len(set(tiles)) != 1 or len(tiles) not in (3, 4):
                        raise ValueError('副露牌组不完整')
                    kind = 'gang' if len(tiles) == 4 else 'peng'
                    if len(faces) == 3:
                        left, middle, right = sorted(box for _, box in faces)
                        height = min(left[3], middle[3], right[3])
                        ys = [left[1], middle[1], right[1]]
                        if max(ys) - min(ys) > .12 * height:
                            if (not field.raised_middle_kong or abs(left[1] - right[1]) > .1 * height
                                    or min(left[1], right[1]) - middle[1] < .12 * height):
                                raise ValueError('副露有叠牌，需要核对杠的显示样式')
                            kind = 'gang'
                    melds.append({'kind': kind, 'tile': tiles[0]})
            missing = value(seat.missing)
            won = value(seat.won)
            if won not in ('yes', 'no'):
                raise ValueError('已胡标记只接受 yes/no')
            seats.append(dict(missing=None if missing == 'none' else missing, won=won == 'yes',
                              melds=melds, river=row(seat.river), revealed=row(seat.revealed)))
        if isinstance(layout.remaining, Indicator):
            remaining = value(layout.remaining)
        else:
            from io import BytesIO
            from perception.screenshot import Screenshot
            buffer = BytesIO()
            crop(layout.remaining).resize((180, 80)).save(buffer, format='PNG')
            spans = self.ocr.recognize(Screenshot.from_png(buffer.getvalue()), 3).spans
            if len(spans) != 1 or spans[0].score < .90:
                raise ValueError('剩余牌数无法确认')
            remaining = spans[0].text.strip()
        if not re.fullmatch(r'[0-9]{1,2}', remaining):
            raise ValueError('剩余牌数应为单一数字')
        incoming = value(layout.incoming_seat)
        offers = value(layout.offers)
        drawn = zone(layout.drawn) if layout.drawn and phase == 'discard' else []
        if len(drawn) > 1:
            raise ValueError('独立摸牌区应最多有一张牌')
        return Board(phase=phase, hand=zone(layout.hand), seats=seats, remaining=int(remaining),
                     offers=[] if offers == 'none' else offers.split('+'),
                     incoming_seat=None if incoming == 'none' else int(incoming),
                     last_kong_gain=int(value(layout.last_kong_gain)) if layout.last_kong_gain else 0,
                     drawn=drawn[0] if drawn else None)
