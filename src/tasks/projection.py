"""Read-only desktop tasks have a source identity and never acquire an Android device."""
from pathlib import Path
from typing import Literal

import yaml

from pydantic import AliasChoices, Field

from app_automation.apps import registered_projection
from app_automation.config import GameConfig
from core.schemas import StrictModel
from tasks.skills import prepare_tasks


class ProjectionSource(StrictModel):
    name: str
    package: Literal['desktop:projection']


class ProjectionConfig(GameConfig):
    game: ProjectionSource = Field(validation_alias=AliasChoices('app', 'game'))


def analyze_projection(game_id, task_id, request, root: Path):
    app = registered_projection(game_id)
    if app is None:
        raise ValueError('应用未注册投屏分析任务')
    config = ProjectionConfig.model_validate(yaml.safe_load((root / app.PROJECTION_CONFIG).read_text('utf-8')))
    (task, skill), = prepare_tasks(config, game_id, task_id, root)
    if skill is None:
        raise ValueError('投屏任务缺少技能')
    return [app.analyze_projection(task.id, skill, request)]
