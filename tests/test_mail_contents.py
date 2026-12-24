"""Rebuild variable mail contents from the distributed calibration assets."""
from io import BytesIO
import json

from PIL import Image, ImageDraw
import pytest

from app_automation.apps.browndust2.mail import MailWorkflow
from app_automation.apps.browndust2.mail_lobby import MailPageObserver
from perception.pages import PageRecognizer
from perception.screenshot import Screenshot
from tasks.skills import PROJECT_ROOT
from tasks.workflow import WorkflowViolation


ASSETS = PROJECT_ROOT / "apps/browndust2/resources/detectors/mail-ui"
FIXTURES = PROJECT_ROOT / "tests/fixtures/browndust2-mail"


@pytest.fixture
def observer():
    pytest.importorskip("cv2")
    return MailPageObserver(PageRecognizer(ASSETS / "pages.yaml"), PROJECT_ROOT)


def _screen(image):
    stream = BytesIO()
    image.save(stream, format="PNG")
    return Screenshot.from_png(stream.getvalue())


def _frame(thumb, *anchors):
    image = thumb.resize((1904, 3040))
    locations = json.loads((ASSETS / "provenance.json").read_text())["anchors"]
    for name in anchors:
        with Image.open(ASSETS / (name + ".png")) as glyph:
            image.paste(glyph, tuple(locations[name][1][:2]))
    return _screen(image)


def _list(count, *, popup=False, zero=False):
    available = Image.open(ASSETS / "mail_available_layout.png").convert("RGB")
    empty = Image.open(ASSETS / "mail_empty_layout.png").convert("RGB")
    # Remove the illustration and message that belong to an empty mailbox.
    empty.paste(empty.crop((96, 149, 97, 191)).resize((44, 42)), (97, 149))
    empty.paste(available.crop((0, 318, 238, 380)), (0, 318))
    for index, top in enumerate((51, 88, 126, 163, 201, 238, 276)[:count]):
        source_top = (126, 51, 201)[index % 3]
        empty.paste(available.crop((12, source_top, 226, source_top + 35)), (12, top))
    if popup:
        ImageDraw.Draw(empty).rectangle((63, 98, 178, 135), fill="white")
    anchors = ["ordinary_title", "ordinary_tab", "claim_enabled"]
    if zero:
        anchors.append("empty_counter")
    return _frame(empty, *anchors)


def _reward(count, *, plain=False):
    # Vary the amount of artwork and brighten the blue chevrons as they
    # animate. Keep the positions of the title, item slots and dismiss hint.
    original = Image.open(ASSETS / "reward_layout.png").convert("RGB")
    reward = original.copy()
    ribbon = reward.crop((0, 162, 238, 218)).point(lambda value: min(255, value + 40))
    for y in range(18, 43):
        ribbon.paste(ribbon.crop((0, y - 18, 238, y - 17)), (0, y))
    reward.paste(ribbon, (0, 162))
    if plain:
        ImageDraw.Draw(reward).rectangle((0, 162, 237, 217), fill=(42, 98, 152))
    for index in range(count):
        source = (78, 105, 133, 160)[index % 4]
        slot = round(119 + 27.5 * (index - (count - 1) / 2))
        reward.paste(original.crop((source - 11, 181, source + 11, 204)), (slot - 11, 181))
    return _frame(reward, "reward_title", "reward_continue")


@pytest.mark.parametrize("count", [1, 2, 3, 4, 6, 7])
def test_populated_mail_rows_are_independent_of_item_identity_or_list_length(observer, count):
    workflow = MailWorkflow(observer)
    observation = observer.observe(_list(count))
    action = workflow.propose(observation)
    assert (observation.classified_scene, workflow.planned_label) == ("mail_available", "claim_all")
    assert workflow.requires_review(action)


@pytest.mark.parametrize("count", [1, 2, 4, 7])
def test_animated_reward_needs_proven_claim_and_independent_review(observer, count):
    observation = observer.observe(_reward(count))
    workflow = MailWorkflow(observer)
    assert observation.classified_scene == "reward"
    assert workflow.propose(observation).move.action == "stop"
    workflow.action_executed(workflow.propose(observer.observe(_list(2))))
    dismiss = workflow.propose(observation)
    assert workflow.planned_label == "dismiss_reward" and workflow.requires_review(dismiss)


def test_unknown_overlays_and_contradictory_mail_evidence_stop(observer):
    for screen in (_list(2, popup=True), _list(1, zero=True), _list(0), _reward(0), _reward(3, plain=True)):
        assert observer.observe(screen).classified_scene == "unknown"


def test_open_lobby_mail_recognizes_recorded_eight_mail_inbox(observer):
    workflow = MailWorkflow(observer)
    lobby = Screenshot.from_png((FIXTURES / "lobby-menu-crops.png").read_bytes())
    open_mail = workflow.propose(observer.observe(lobby))
    assert open_mail.move.action == "tap" and workflow.planned_label == "open_mail"
    workflow.action_executed(open_mail)

    # 2026-11-28 15:33:04, run 153236_mail_reward_6a4598ac, step_002.png.
    # The original 1904x3040 frame retains the side handle and 8/100 counter.
    with Image.open(FIXTURES / "eight-mails.webp") as inbox:
        observed = observer.observe(_screen(inbox))
        claim = workflow.propose(observed)
        assert observed.classified_scene == "mail_available"
        assert claim.move.action == "tap" and workflow.planned_label == "claim_all"
        assert workflow.requires_review(claim)
        workflow.validate_candidate(observed, claim)
        assert 1435 <= claim.move.args.x < 1845 and 2810 <= claim.move.args.y < 2914
        assert not workflow.claim_attempted

        # A broad obstruction at the display edge leaves the title, selected
        # tab, and claim button intact. It must invalidate the final recheck.
        blocked = inbox.copy()
        ImageDraw.Draw(blocked).rectangle((0, 64, 119, 175), fill="white")
        obscured = observer.observe(_screen(blocked))
        assert obscured.classified_scene == "unknown"
        with pytest.raises(WorkflowViolation):
            workflow.validate_candidate(obscured, claim)


def test_recorded_eight_item_reward_confirms_one_claim_then_empty_mailbox(observer):
    with Image.open(FIXTURES / "eight-mails.webp") as image:
        inbox = observer.observe(_screen(image))
    # Recorded 2026-11-28 15:37:59, run 153657_mail_reward_f92d1750, step_003.png.
    with Image.open(FIXTURES / "eight-rewards.webp") as image:
        reward_image = image.convert("RGB")
    reward = observer.observe(_screen(reward_image))
    assert reward.classified_scene == "reward"
    assert MailWorkflow(observer).propose(reward).move.action == "stop"

    workflow = MailWorkflow(observer)
    claim = workflow.propose(inbox)
    assert claim.move.action == "tap" and workflow.planned_label == "claim_all"
    workflow.action_executed(claim)
    assert workflow.propose(inbox).move.action == "wait"
    dismiss = workflow.propose(reward)
    assert workflow.reward_seen and workflow.last_effect.status == "transition_verified"
    assert dismiss.move.action == "tap" and workflow.planned_label == "dismiss_reward"
    assert workflow.requires_review(dismiss)
    # Both a panel over the item cards and a larger overlay at the position
    # of the tablet's left handle must block dismissal on the final capture.
    for bounds in ((455, 1420, 1445, 1730), (0, 810, 119, 929)):
        blocked = reward_image.copy()
        ImageDraw.Draw(blocked).rectangle(bounds, fill="#f5f5f5")
        obscured = observer.observe(_screen(blocked))
        assert obscured.classified_scene == "unknown"
        with pytest.raises(WorkflowViolation):
            workflow.validate_candidate(obscured, dismiss)
    workflow.validate_candidate(reward, dismiss)
    workflow.action_executed(dismiss)
    assert workflow.propose(reward).move.action == "wait"
    assert workflow.completion_outcome is None

    # The stopped run has no post-dismissal capture. Use the calibrated empty state.
    with Image.open(ASSETS / "mail_empty_layout.png") as layout:
        empty = observer.observe(_frame(layout, "ordinary_title", "ordinary_tab", "claim_disabled",
                                        "empty_message", "empty_counter"))
    assert workflow.propose(empty).move.action == "finish"
    workflow.complete(empty)
    assert workflow.completion_outcome == "claimed"


@pytest.mark.parametrize("handle", ["absent", "reshaped"])
def test_claim_and_reward_review_ignore_tablet_handle(observer, handle):
    def with_system_edge(filename):
        with Image.open(FIXTURES / filename) as source:
            frame = source.convert("RGB")
        # Restore the nearby background over the photographed system handle.
        frame.paste(frame.crop((32, 780, 64, 970)), (0, 780))
        if handle == "reshaped":
            ImageDraw.Draw(frame).rounded_rectangle((0, 1350, 31, 1480), radius=8, fill="white")
        return observer.observe(_screen(frame))

    workflow = MailWorkflow(observer)
    inbox = with_system_edge("eight-mails.webp")
    claim = workflow.propose(inbox)
    assert claim.move.action == "tap" and workflow.planned_label == "claim_all"
    assert workflow.requires_review(claim)
    workflow.validate_candidate(inbox, claim)
    workflow.action_executed(claim)
    reward = with_system_edge("eight-rewards.webp")
    dismiss = workflow.propose(reward)
    assert dismiss.move.action == "tap" and workflow.planned_label == "dismiss_reward"
    assert workflow.requires_review(dismiss)
    workflow.validate_candidate(reward, dismiss)


def test_empty_mailbox_still_confirms_with_a_bright_system_edge(observer):
    with Image.open(ASSETS / "mail_empty_layout.png") as layout:
        empty = _frame(layout, "ordinary_title", "ordinary_tab", "claim_disabled",
                       "empty_message", "empty_counter").image()
    ImageDraw.Draw(empty).rounded_rectangle((0, 795, 31, 1005), radius=8, fill="white")
    observation = observer.observe(_screen(empty))
    assert observation.classified_scene == "mail_empty"
    assert MailWorkflow(observer).propose(observation).move.action == "finish"
