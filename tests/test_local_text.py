from collections import OrderedDict
import json
from dataclasses import replace
from types import SimpleNamespace
import subprocess

import pytest

from cli.demo import make_screen
from perception.observation import ObservationError
from perception.rapid_text import RapidOcrTextBackend
from perception.screenshot import Screenshot
from perception.text import MacVisionTextBackend
from perception.types import Box


def test_rapidocr_uses_png_and_maps_polygon_evidence_to_current_frame():
    backend = RapidOcrTextBackend.__new__(RapidOcrTextBackend)
    backend.fingerprint = "test-rapidocr"
    backend._cache = OrderedDict()
    dimensions = []

    def infer(png):
        screen = Screenshot.from_png(png)
        dimensions.append((screen.width, screen.height))
        return SimpleNamespace(txts=("免费1次",), scores=(.99,),
                               boxes=[[(30, 30), (90, 32), (88, 60), (30, 60)]])

    backend._engine = infer
    screen = make_screen(0)
    initial = backend.recognize(screen, 3)
    later = replace(screen, captured_at=screen.captured_at + 1)
    cached = backend.recognize(later, 3)
    cached.validate_for(later)
    assert initial.spans[0].bounds == Box(left=30, top=30, right=90, bottom=60)
    assert cached.cached and len(dimensions) == 1

    cropped = backend.recognize_region(later, Box(left=100, top=200, right=200, bottom=240), 3)
    cropped.validate_for(later)
    assert dimensions[-1] == (348, 168)
    assert cropped.spans[0].bounds == Box(left=102, top=202, right=122, bottom=212)


@pytest.fixture
def worker(tmp_path):
    path=tmp_path/'worker with spaces'
    path.write_bytes(b'not executable: subprocess is mocked')
    return path


def response(screen,**changes):
    return {"version":1,"width":screen.width,"height":screen.height,"revision":3,
        "coordinate_space":"normalized_top_left_xyxy","spans":[{"text":"保存", "score":0.9,
            "left":0.1,"top":0.2,"right":0.3,"bottom":0.4}],**changes}


def test_worker_uses_png_stdin_no_shell_and_rebinds_exact_pixel_cache(worker,monkeypatch):
    screen=make_screen(0)
    calls=[]
    def run(command,**kwargs):
        assert command==[str(worker)] and kwargs['input']==screen.png and 'shell' not in kwargs
        assert kwargs['timeout']<=2
        calls.append(True)
        return SimpleNamespace(returncode=0,stdout=json.dumps(response(screen)).encode())
    monkeypatch.setattr(subprocess,'run',run)
    backend=MacVisionTextBackend(worker)
    result=backend.recognize(screen,2)
    assert result.spans[0].bounds==Box(left=90,top=120,right=270,bottom=240)
    later=replace(screen,captured_at=screen.captured_at+1)
    cached=backend.recognize(later,2)
    cached.validate_for(later)
    with pytest.raises(ObservationError):result.validate_for(later)
    assert calls==[True] and cached.cached


@pytest.mark.parametrize('fault',['timeout','status','geometry','extra','coordinate','oversize'])
def test_failed_ocr_is_not_cached_or_silently_replaced(worker,monkeypatch,fault):
    screen=make_screen(0)
    def run(*args,**kwargs):
        if fault=='timeout':raise subprocess.TimeoutExpired('worker',1)
        data=response(screen)
        if fault=='geometry':data['width']+=1
        if fault=='extra':data['action']='tap'
        if fault=='coordinate':data['spans'][0]['right']=1.1
        stdout=b'x'*2_000_001 if fault=='oversize' else json.dumps(data).encode()
        return SimpleNamespace(returncode=3 if fault=='status' else 0,stdout=stdout)
    monkeypatch.setattr(subprocess,'run',run)
    backend=MacVisionTextBackend(worker)
    with pytest.raises(ObservationError):backend.recognize(screen,1)
    assert len(backend._cache)==0


def test_crop_resize_coordinates_map_to_original_frame(worker,monkeypatch):
    screen=make_screen(0)
    def run(*args,**kwargs):
        cropped=Screenshot.from_png(kwargs['input'])
        assert cropped.width<screen.width and cropped.height<screen.height
        return SimpleNamespace(returncode=0,stdout=json.dumps(response(cropped)).encode())
    monkeypatch.setattr(subprocess,'run',run)
    result=MacVisionTextBackend(worker).recognize_region(screen,Box(left=100,top=200,right=200,bottom=240),2)
    result.validate_for(screen)
    assert result.spans[0].bounds.left>=102 and result.spans[0].bounds.right<=128
    assert result.spans[0].bounds.top>=202 and result.spans[0].bounds.bottom<=216


@pytest.mark.parametrize('field',['left','right','top','bottom'])
def test_subpixel_ocr_border_roundoff_is_clipped_audited_and_cached(worker,monkeypatch,field):
    screen=make_screen(0);data=response(screen)
    extent=screen.width if field in {'left','right'} else screen.height
    data['spans'][0][field]=-.25/extent if field in {'left','top'} else 1+.25/extent
    monkeypatch.setattr(subprocess,'run',lambda *a,**kw:SimpleNamespace(returncode=0,stdout=json.dumps(data).encode()))
    backend=MacVisionTextBackend(worker);result=backend.recognize(screen,2)
    result.validate_for(screen)
    assert result.diagnostics and getattr(result.spans[0].bounds,field)==(0 if field in {'left','top'} else extent)
    assert backend.recognize(screen,2).diagnostics==result.diagnostics


@pytest.mark.parametrize('field',['left','right','top','bottom'])
def test_ocr_coordinates_beyond_one_pixel_still_fail_without_cache(worker,monkeypatch,field):
    screen=make_screen(0);data=response(screen)
    extent=screen.width if field in {'left','right'} else screen.height
    data['spans'][0][field]=-1.25/extent if field in {'left','top'} else 1+1.25/extent
    monkeypatch.setattr(subprocess,'run',lambda *a,**kw:SimpleNamespace(returncode=0,stdout=json.dumps(data).encode()))
    backend=MacVisionTextBackend(worker)
    with pytest.raises(ObservationError):backend.recognize(screen,2)
    assert not backend._cache
