import io
import json

import pytest
from PIL import Image,ImageDraw

from perception.grounding import LocalGrounder,ReferenceLocator,normalized_text
from perception.observation import FrameInfo,ObservationError,ScreenObservation,VisualElement,Evidence
from perception.screenshot import Screenshot
from perception.text import TextSpan,TextResult
from perception.types import Box


def screen(image):
    b=io.BytesIO();image.save(b,format='PNG');return Screenshot.from_png(b.getvalue())


def raw(s,*,role='button',enabled=True,occluded=False,text='Save',box=None):
    box=box or Box(left=26,top=36,right=98,bottom=66)
    return ScreenObservation(frame=FrameInfo.from_screen(s),observer_id='fixture',overlay_state='unknown',
        elements=[VisualElement(id='id',key='save',role=role,name='Save',text=text,bounds=box,
            enabled=enabled,occluded=occluded,evidence=[Evidence(source='vision',producer='fixture',
                frame_fingerprint=s.fingerprint,region=box)])])


class Text:
    fingerprint='fixture-local-text'
    def __init__(self,spans):self.spans=spans
    def recognize(self,s,timeout):
        return TextResult(frame=FrameInfo.from_screen(s),producer=self.fingerprint,spans=self.spans,elapsed_ms=0)


def text_span(text='Save',box=None):
    return TextSpan(text=text,bounds=box or Box(left=48,top=45,right=75,bottom=57),score=0.9)


@pytest.mark.parametrize('left,right',[('1.2','12'),('$1','1'),('O/100','0/100')])
def test_generic_text_comparison_preserves_costs_quantities_and_distinct_glyphs(left,right):
    assert normalized_text(left)!=normalized_text(right)


@pytest.fixture
def controls(tmp_path):
    pytest.importorskip('cv2')
    target=Image.new('RGB',(64,24),'#224466');d=ImageDraw.Draw(target)
    d.rectangle((1,1,62,22),outline='white',width=2);d.line((3,4,45,19),fill='red',width=3)
    canvas=Image.new('RGB',(160,100),'#181818');canvas.paste(target,(30,40))
    target.save(tmp_path/'target.png')
    (tmp_path/'detector.json').write_text(json.dumps({'templates':[{'id':'save','label':'save',
        'image':'target.png','threshold':0.99}]}))
    (tmp_path/'references.json').write_text(json.dumps({'version':1,'detector':'detector.json',
        'references':[{'id':'save','role':'button','texts':['Save'],'enabled':True,'bounds_kind':'complete_control'}]}))
    return screen(canvas),ReferenceLocator(tmp_path/'references.json'),canvas,target,tmp_path


def test_text_is_corroborated_but_only_full_control_reference_refines_button(controls):
    s,locator,*_=controls
    result=LocalGrounder(Text([text_span()]),locator).refine(s,raw(s),2)
    target=result.element('save')
    assert target.bounds==Box(left=30,top=40,right=94,bottom=64)
    assert target.bounds!=text_span().bounds
    assert {e.source for e in target.evidence}=={'vision','ocr','template'}
    assert target.enabled is True and result.overlay_state=='unknown'
    assert not result.uncertainty_items


def test_text_only_evidence_cannot_certify_complete_button_bounds():
    s=screen(Image.new('RGB',(160,100),'black'))
    result=LocalGrounder(Text([text_span()])).refine(s,raw(s),2)
    assert result.element('save').bounds==raw(s).element('save').bounds
    assert any(u.aspect=='bounds' for u in result.uncertainty_items)
    assert result.element('save').attributes['local_text_status']=='verified'


def test_unknown_enabled_or_occlusion_is_not_promoted_by_matching_reference(controls):
    s,locator,*_=controls
    result=LocalGrounder(Text([text_span()]),locator).refine(s,raw(s,enabled=None,occluded=None),2)
    assert result.element('save').enabled is None and result.element('save').occluded is None


def test_conflicting_visual_state_blocks_without_overwriting_model_state(controls):
    s,locator,*_=controls
    result=LocalGrounder(Text([text_span()]),locator).refine(s,raw(s,enabled=False),2)
    assert result.element('save').enabled is False
    assert any(u.aspect=='enabled' for u in result.uncertainty_items)


@pytest.mark.parametrize('spans',[[text_span('5/100')],[text_span(),text_span()]])
def test_wrong_or_duplicate_ocr_text_blocks_without_fuzzy_guessing(spans):
    s=screen(Image.new('RGB',(160,100),'black'))
    result=LocalGrounder(Text(spans)).refine(s,raw(s),2)
    assert any(u.aspect=='text' for u in result.uncertainty_items)


def test_unrelated_copy_is_ambiguous_not_selected_by_highest_score(controls):
    s,locator,canvas,target,_=controls
    canvas.paste(target,(30,70));s=screen(canvas)
    obs=raw(s,box=Box(left=25,top=35,right=100,bottom=100))
    result=LocalGrounder(Text([text_span()]),locator).refine(s,obs,2)
    assert result.element('save').bounds==obs.element('save').bounds
    assert result.element('save').attributes['local_control_status']=='ambiguous'


def test_stale_local_evidence_cannot_be_attached_to_new_capture():
    s=screen(Image.new('RGB',(160,100),'black'))
    stale=Text([]).recognize(s,1)
    class Stale(Text):
        def recognize(self,screen,timeout):return stale
    later=Screenshot.from_png(s.png)
    with pytest.raises(ObservationError):LocalGrounder(Stale([])).refine(later,raw(later),2)
