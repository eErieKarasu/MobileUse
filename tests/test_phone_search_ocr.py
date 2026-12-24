from dataclasses import replace
from unittest.mock import Mock

import pytest
from PIL import Image

from core.schemas import TargetBounds
from cli.demo import make_screen
from perception.observation import FrameInfo, ObservationError
from perception.text import TextResult, TextSpan
from perception.types import Box
from phone_agent.search_ocr import SearchTextReader
from test_phone_search_frames import snapshot


FIELD = TargetBounds(left=100, top=200, right=399, bottom=259)
WORD = Box(left=145, top=218, right=245, bottom=242)


def span(text="海边正常穿搭", bounds=WORD, score=.99):
    return TextSpan(text=text, bounds=bounds, score=score)


def reader_for(screen, spans):
    reader = SearchTextReader()
    reader.backend = Mock()
    reader.backend.recognize_region.return_value = TextResult(
        frame=FrameInfo.from_screen(screen), producer="local fixture", spans=spans, elapsed_ms=1)
    return reader


def test_search_ocr_blindly_reads_whole_span_from_current_editor_in_original_pixels():
    screen = make_screen(0)
    word = span(" 搜索, 鲜花！")
    reader = reader_for(screen, [word])
    log = []
    assert reader.read(screen, FIELD, 1, record_geometry=log.append) == word
    image, region, budget = reader.backend.recognize_region.call_args.args
    assert image is screen and region == Box(left=100, top=200, right=400, bottom=260) and 0 < budget <= 1
    assert log[0]["reported_rects"] == [[145, 218, 245, 242]]
    assert word.text not in repr(log)


@pytest.mark.parametrize("spans", [[], [span(), span("女", Box(left=250, top=218, right=268, bottom=242))]])
def test_search_ocr_does_not_pick_the_requested_substring_out_of_the_crop(spans):
    screen = make_screen(0)
    assert reader_for(screen, spans).read(screen, FIELD, 1) is None


@pytest.mark.parametrize("populated", [True, False])
def test_recorded_18_pixel_overhang_is_only_diagnostic(populated):
    screen = snapshot(Image.new("RGB", (1904, 3040), "white"))
    field = TargetBounds(left=166, top=118, right=1600, bottom=238)
    word = span(bounds=Box(left=148, top=153, right=425, bottom=210), score=.5)
    reader = reader_for(screen, [word])
    log = []
    assert reader.read(screen, field, 2, record_geometry=log.append, populated_autocomplete=populated) == word
    reader.backend.recognize_region.assert_called_once()
    assert log[0]["android_input_rect"] == [166, 118, 1601, 239]
    assert log[0]["reported_rects"] == [[148, 153, 425, 210]]
    assert log[0]["stage"] == ("EXISTING_QUERY_READBACK" if populated else "POST_PASTE_VERIFICATION")


def test_search_ocr_declines_wrong_frame_unavailable_backend_and_expired_or_invalid_crop():
    screen = make_screen(0)
    reader = reader_for(screen, [span()])
    assert reader.read(replace(screen, captured_at=screen.captured_at + 1), FIELD, 1) is None
    reader.backend.recognize_region.side_effect = ObservationError("unavailable")
    assert reader.read(screen, FIELD, 1) is None
    reader.backend = None
    assert reader.read(screen, FIELD, 1) is None
    del reader.backend
    assert reader.read(screen, FIELD, 0) is None
    assert reader.read(screen, FIELD.model_copy(update={"right": screen.width}), 1) is None
    assert "backend" not in vars(reader)


def test_missing_optional_ocr_is_checked_once_without_interrupting_search(monkeypatch):
    setup = Mock(side_effect=ValueError("No bundled local OCR models installed"))
    monkeypatch.setattr("phone_agent.search_ocr.sys.platform", "linux")
    monkeypatch.setattr("perception.rapid_text.RapidOcrTextBackend", setup)
    reader, screen = SearchTextReader(), make_screen(0)
    setup.assert_not_called()
    assert reader.read(screen, FIELD, 1) is None
    assert reader.read(screen, FIELD, 1) is None
    setup.assert_called_once_with()


@pytest.mark.parametrize("case", ["distinct", "same row", "same text", "editor", "outside window", "low score", "bare query"])
def test_suggestion_ocr_requires_distinct_rows_in_app_below_editor(case):
    screen = snapshot(Image.new("RGB", (800, 600), "white"))
    query = "海边正常穿搭"
    first = span(query + "男", Box(left=82, top=280, right=205, bottom=310), .5)
    second_top = {"same row": 295, "editor": 230}.get(case, 345)
    second_text = {"same text": first.text, "bare query": query}.get(case, query + "女")
    second = span(second_text, Box(left=81, top=second_top, right=211, bottom=second_top + 31),
                  .3 if case == "low score" else .5)
    bottom = 355 if case == "outside window" else 590
    app = {"bounds": [0, 0, 790, bottom], "excluded": []}
    reader = reader_for(screen, [first, second])
    assert reader.has_completions(screen, FIELD, query, 1, app_region=app) is (case == "distinct")
