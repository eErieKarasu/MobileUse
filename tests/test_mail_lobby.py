import io

import pytest
from PIL import Image, ImageDraw, ImageEnhance

from app_automation.config import load_game
from perception.screenshot import Screenshot
from tasks.skills import PROJECT_ROOT, prepare_tasks, prepare_workflows
from tasks.workflow import WorkflowViolation


FIXTURES = PROJECT_ROOT / "tests/fixtures/browndust2-mail"


@pytest.fixture
def mail():
    pytest.importorskip("cv2")
    game = load_game(PROJECT_ROOT / "apps", "browndust2")
    (workflow,) = prepare_workflows(prepare_tasks(game, "browndust2", "mail_reward"), PROJECT_ROOT)
    return workflow


def observe(workflow, image):
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return workflow.observer.observe(Screenshot.from_png(buffer.getvalue()))


@pytest.mark.parametrize(("fixture", "remove_badge"), [
    ("lobby-menu-crops.png", True),
    ("bright-lobby-menu-crops.png", False),
])
def test_lobby_envelope_requires_review(mail, fixture, remove_badge):
    with Image.open(FIXTURES / fixture) as image:
        if remove_badge:
            ImageDraw.Draw(image).rectangle((1510, 280, 1550, 313), fill="black")
        observation = observe(mail, image)
        assert observation.classified_scene == "home"
        decision = mail.propose(observation)
        assert decision.move.action == "tap" and mail.requires_review(decision)
        assert (decision.move.args.x, decision.move.args.y) == (1497, 339)
        mail.validate_candidate(observation, decision)
        ImageDraw.Draw(image).rectangle((450, 900, 1500, 1800), fill="#f5f5f5")
        with pytest.raises(WorkflowViolation, match="page changed"):
            mail.validate_candidate(observe(mail, image), decision)


@pytest.mark.parametrize("fault", ["dimmed", "missing_envelope", "missing_menu"])
def test_unconfirmed_lobby_cannot_open_mail(mail, fault):
    with Image.open(FIXTURES / "lobby-menu-crops.png") as image:
        if fault == "dimmed":
            image = ImageEnhance.Brightness(image).enhance(.55)
        else:
            box = (1430, 285, 1565, 395) if fault == "missing_envelope" else (1240, 2240, 1325, 2340)
            ImageDraw.Draw(image).rectangle(box, fill="black")
        assert mail.propose(observe(mail, image)).move.action == "stop"


@pytest.mark.parametrize("replacement", ["white_block", "filled_envelope", "neighboring_bell"])
def test_bright_lobby_requires_distinct_envelope_shape(mail, replacement):
    with Image.open(FIXTURES / "bright-lobby-menu-crops.png") as image:
        if replacement == "neighboring_bell":
            bell = image.crop((1284, 275, 1388, 385))
            image.paste(bell, (1440, 275))
        elif replacement == "filled_envelope":
            # Keep the envelope outline but erase the flap and seal.
            ImageDraw.Draw(image).rectangle((1458, 322, 1524, 366), fill="white")
        else:
            image.paste("white", (1440, 275, 1544, 385))
        assert mail.propose(observe(mail, image)).move.action == "stop"
