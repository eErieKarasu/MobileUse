"""Local RapidOCR adapter using the ONNX models bundled in the wheel."""
from collections import OrderedDict
from importlib.metadata import version
import math
from pathlib import Path
import time

from perception.observation import FrameInfo, ObservationError
from perception.screenshot import Screenshot
from perception.text import TextResult, TextSpan, recognize_text_region
from perception.types import Box


class RapidOcrTextBackend:
    def __init__(self):
        try:
            import onnxruntime
            import rapidocr
        except ImportError as exc:
            raise ValueError('Install RapidOCR with `pip install -e ".[vision]"` for the free-draw workflow') from exc
        models = Path(rapidocr.__file__).resolve().parent / "models"
        paths = {
            "Det.model_path": models / "PP-OCRv6_det_small.onnx",
            "Rec.model_path": models / "PP-OCRv6_rec_small.onnx",
            "Cls.model_path": models / "ch_ppocr_mobile_v2.0_cls_mobile.onnx",
        }
        if not all(path.is_file() for path in paths.values()):
            raise ValueError("The installed RapidOCR package is missing its bundled models")
        try:
            onnxruntime.disable_telemetry_events()
            self._engine = rapidocr.RapidOCR(params={
                **{key: str(path) for key, path in paths.items()},
                "Global.log_level": "error",
                "Global.text_score": 0.0,
                "Global.use_cls": False,
                "EngineConfig.onnxruntime.intra_op_num_threads": 4,
                "EngineConfig.onnxruntime.inter_op_num_threads": 1,
            })
        except Exception as exc:
            raise ValueError("Could not initialize local RapidOCR and ONNX Runtime") from exc
        self.fingerprint = f"rapidocr:{version('rapidocr')}:onnxruntime:{version('onnxruntime')}:ppocr-v6-small"
        self._cache: OrderedDict[tuple[str, int, int], list[TextSpan]] = OrderedDict()

    def recognize(self, screen: Screenshot, timeout: float) -> TextResult:
        if timeout <= 0:
            raise ObservationError("Local OCR deadline exhausted")
        frame = FrameInfo.from_screen(screen)
        key = (screen.fingerprint, screen.width, screen.height)
        if (cached := self._cache.get(key)) is not None:
            self._cache.move_to_end(key)
            return TextResult(frame=frame, producer=self.fingerprint, spans=cached, elapsed_ms=0, cached=True)

        started = time.monotonic()
        try:
            output = self._engine(screen.png)
        except Exception as exc:
            raise ObservationError("Local RapidOCR inference failed") from exc
        try:
            spans = []
            rows = zip(output.txts or (), output.scores or (),
                       output.boxes if output.boxes is not None else (), strict=True)
            for label, score, polygon in rows:
                x, y = zip(*polygon)
                left, top = max(0, math.floor(min(x))), max(0, math.floor(min(y)))
                right = min(screen.width, math.ceil(max(x)))
                bottom = min(screen.height, math.ceil(max(y)))
                if left < right and top < bottom and label.strip():
                    spans.append(TextSpan(text=label, score=float(score),
                        bounds=Box(left=left, top=top, right=right, bottom=bottom)))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ObservationError("Invalid RapidOCR text or geometry") from exc
        elapsed = time.monotonic() - started
        if elapsed > timeout:
            raise ObservationError("Local OCR response arrived after deadline")
        result = TextResult(frame=frame, producer=self.fingerprint, spans=spans, elapsed_ms=elapsed * 1000)
        result.validate_for(screen)
        self._cache[key] = spans
        if len(self._cache) > 8:
            self._cache.popitem(last=False)
        return result

    def recognize_region(self, screen: Screenshot, bounds: Box, timeout: float) -> TextResult:
        return recognize_text_region(self, screen, bounds, timeout)
