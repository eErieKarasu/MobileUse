from pathlib import Path

import pytest
from pydantic import ValidationError

from app_automation.config import GameConfig, load_game
from core.settings import Limits, ModelSettings, load_settings


ROOT = Path(__file__).resolve().parents[1]


def test_shipped_configs_load():
    assert load_settings(ROOT / "config.yaml").limits.max_steps == 50
    assert load_game(ROOT / "apps", "game_a").tasks[0].id == "mail_reward"


@pytest.mark.parametrize("base_url", ["http://example.com/v1", "https://key:secret@example.com",
                                     "https://example.com?api_key=secret", "https://"])
def test_endpoint_must_not_embed_credentials(base_url):
    with pytest.raises(ValidationError):
        ModelSettings(base_url=base_url)


@pytest.mark.parametrize("limits", [{"max_steps": 0}, {"max_seconds": -1}, {"api_attempts": 100},
                                   {"max_seconds": float("inf")}, {"max_steps": True}])
def test_invalid_limits_are_rejected(limits):
    with pytest.raises(ValidationError):
        Limits(**limits)


def test_dungeon_task_must_specify_goal():
    with pytest.raises(ValidationError):
        GameConfig.model_validate({"game": {"name": "test", "package": "com.test.game"},
                                   "tasks": ["daily_dungeon"]})


def test_game_path_cannot_escape_root():
    with pytest.raises(ValueError):
        load_game(ROOT / "apps", "../../private")
