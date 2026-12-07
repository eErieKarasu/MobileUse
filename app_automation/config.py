from pathlib import Path

import yaml
from pydantic import Field, field_validator, model_validator

from core.schemas import StrictModel
from mobile.device import PACKAGE_RE


TASK_GOALS = {
    "login_reward": "领取今日可免费领取的签到奖励。",
    "mail_reward": "领取所有邮件中可免费领取的奖励；已领取或无可领取邮件则完成。不要删除邮件。",
    "idle_reward": "领取当前免费的挂机收益，不使用加速、额外购买或稀有道具。",
    "free_shop_reward": "只领取独立免费页面中明确标为免费的礼包；遇到付费商店页面立即停止。",
    "daily_reward": "领取已完成的每日任务奖励及活跃度奖励，不额外完成其他任务。",
    "daily_dungeon": "进入配置指定的普通日常副本并扫荡或开启自动战斗，只消耗普通自然恢复体力。",
    "spend_stamina": "在配置指定的普通副本消耗现有自然恢复体力，不买体力、不用恢复道具。",
}


class TaskConfig(StrictModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]+$")
    skill: str | None = None
    goal: str = ""
    allow_natural_stamina: bool = False
    explicit_only: bool = False

    @model_validator(mode="after")
    def custom_task_requires_binding_and_goal(self):
        if self.id not in TASK_GOALS and not (self.skill and self.goal.strip()):
            raise ValueError("Custom task IDs require a bound skill and explicit goal")
        return self


class GameInfo(StrictModel):
    name: str
    package: str

    @field_validator("package")
    @classmethod
    def package_valid(cls, value: str) -> str:
        if not PACKAGE_RE.fullmatch(value):
            raise ValueError("Invalid Android package name")
        return value


class GameConfig(StrictModel):
    game: GameInfo
    tasks: list[TaskConfig] = Field(default_factory=list)
    autonomous: TaskConfig | None = None
    blocked_regions: list[list[float]] = Field(default_factory=list)

    @model_validator(mode="after")
    def autonomous_binding(self):
        if not self.tasks and self.autonomous is None:
            raise ValueError("Configure at least one task or an explicit autonomous entry")
        if self.autonomous and (not self.autonomous.skill or self.autonomous.allow_natural_stamina or
                                self.autonomous.id in {t.id for t in self.tasks}):
            raise ValueError("Autonomous entry needs a distinct bound task and no implicit stamina grant")
        return self

    @field_validator("tasks", mode="before")
    @classmethod
    def expand_tasks(cls, value):
        if isinstance(value, list):
            return [{"id": task} if isinstance(task, str) else task for task in value]
        return value

    @field_validator("tasks")
    @classmethod
    def unique_tasks(cls, value):
        if len({task.id for task in value}) != len(value):
            raise ValueError("Task IDs must be unique")
        for task in value:
            if task.id in {"daily_dungeon", "spend_stamina"} and not task.goal.strip():
                raise ValueError("Stamina/dungeon tasks require an explicit dungeon and spending goal")
        return value

    @field_validator("blocked_regions")
    @classmethod
    def normalized_rectangles(cls, values):
        for rect in values:
            if len(rect) != 4 or not (0 <= rect[0] < rect[2] <= 1 and 0 <= rect[1] < rect[3] <= 1):
                raise ValueError("Each protected region is [left, top, right, bottom] in 0..1")
        return values


def load_game(root: Path, game_id: str) -> GameConfig:
    import re
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", game_id):
        raise ValueError("Invalid game ID")
    return GameConfig.model_validate(yaml.safe_load(
        (root / game_id / "config.yaml").read_text(encoding="utf-8")))
