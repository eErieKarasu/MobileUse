import pytest

from models.base import Reply
from cli.demo import make_screen
from perception.observation import FrameInfo, ObservationUncertainty, ScreenObservation, ObservationError
from perception.types import Box
from perception.vision_observer import FactDraft, FactElement, DraftUncertainty, VisionObservationProvider
from app_automation.apps.browndust2.mail_facts import interpret_mail


def raw_uncertain(scope="element", aspect="identity", index=0, region=None):
    return DraftUncertainty(scope=scope,aspect=aspect,element_index=index,bounds=region,detail="Uncertain fact")


def observed(uncertainties):
    # Element index 0 intentionally sorts after the mail icon. Binding must use
    # the original array index, not the host's sorted element order.
    elements=[FactElement(role="icon",name="expand",text=None,
        bounds=Box(left=700,top=100,right=750,bottom=150),enabled=None,occluded=False),
        FactElement(role="icon",name="信封",text=None,
        bounds=Box(left=100,top=10,right=150,bottom=60),enabled=True,occluded=False)]
    draft=FactDraft(description="Generic observation",overlay_state="not_observed",elements=elements,
                    uncertainties=uncertainties)
    class Stub:
        def observe_facts(self,*args):return Reply(draft.model_dump_json(),0,{})
    observer=VisionObservationProvider(Stub,model_identity="uncertainty-test")
    return observer.observe(make_screen(0))


def test_unrelated_element_identity_doubt_is_preserved_without_blocking_mail_dependencies():
    raw=observed([raw_uncertain()])
    assert raw.element(raw.uncertainty_items[0].element_key).name=="expand"
    interpreted=interpret_mail(raw).observation
    assert interpreted.classified_scene=="home"
    assert interpreted.uncertainty_items==raw.uncertainty_items
    assert interpreted.element(interpreted.uncertainty_items[0].element_key).name=="expand"


@pytest.mark.parametrize("uncertainty",[
    "Legacy unscoped text is never auto-reclassified",
    raw_uncertain(scope="scene",index=None),
    raw_uncertain(aspect="overlay"),
    raw_uncertain(index=1,aspect="enabled"),
    raw_uncertain(scope="region",index=None,region=Box(left=95,top=5,right=160,bottom=70)),
])
def test_scene_overlay_relevant_element_or_overlapping_region_doubt_blocks(uncertainty):
    raw=observed([uncertainty])
    assert interpret_mail(raw).observation.scene_status=="unknown"


def test_disjoint_region_doubt_does_not_become_global():
    raw=observed([raw_uncertain(scope="region",index=None,
        region=Box(left=600,top=300,right=650,bottom=350))])
    assert interpret_mail(raw).observation.classified_scene=="home"


def test_normalized_uncertainty_region_uses_the_same_host_transform_as_elements():
    draft=FactDraft(description="x",overlay_state="not_observed",elements=[],uncertainties=[
        raw_uncertain(scope="region",index=None,region=Box(left=100,top=200,right=300,bottom=400))])
    class Stub:
        def observe_facts(self,*args):return Reply(draft.model_dump_json(),0,{},"normalized_1000")
    raw=VisionObservationProvider(Stub,model_identity="normalized").observe(make_screen(0))
    assert raw.uncertainty_items[0].region==Box(left=90,top=120,right=270,bottom=240)


@pytest.mark.parametrize("scope,index,region",[("scene",0,None),("element",None,None),
    ("element",0,Box(left=1,top=1,right=5,bottom=5)),("region",None,None)])
def test_invalid_or_ambiguous_scopes_are_rejected(scope,index,region):
    with pytest.raises(ValueError):raw_uncertain(scope=scope,index=index,region=region)


def test_out_of_range_model_index_cannot_become_an_unrelated_element():
    with pytest.raises(ValueError):observed([raw_uncertain(index=2)])


def test_host_contract_rejects_orphan_uncertainty_and_cross_frame_region():
    raw=observed([])
    screen=make_screen(0)
    raw=ScreenObservation.model_validate({**raw.model_dump(),"frame":FrameInfo.from_screen(screen)})
    for u in [ObservationUncertainty(scope="element",aspect="text",element_key="absent",region=None,detail="x"),
              ObservationUncertainty(scope="region",aspect="bounds",element_key=None,
                region=Box(left=800,top=500,right=1000,bottom=700),detail="x")]:
        invalid=raw.model_copy(update={"uncertainty_items":[u]})
        with pytest.raises(ObservationError):invalid.validate_for(screen)
