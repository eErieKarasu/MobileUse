from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit
from typing import Literal

import yaml
from pydantic import Field, field_validator

from core.schemas import StrictModel


class ModelEndpoint(StrictModel):
    base_url: str = "https://api.openai.com/v1"
    name: str = ""
    api_key_env: str = "OPENAI_API_KEY"
    timeout_seconds: float = Field(default=45, gt=0, le=120)

    @field_validator("base_url")
    @classmethod
    def https_only(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Model base_url must be HTTPS without credentials, query, or fragment")
        return value.rstrip("/")


class ModelSettings(ModelEndpoint):
    response_format: str = "json_schema"
    max_completion_tokens: int = Field(default=2000, ge=256, le=16000)
    coordinate_space: Literal["original_pixel", "normalized_1000"] = "original_pixel"
    # Only the phone client sends this optional provider-specific parameter.
    phone_reasoning: Literal["disabled", "none", "minimal", "low"] | None = None

    @field_validator("response_format")
    @classmethod
    def format_supported(cls, value: str) -> str:
        if value not in {"json_schema", "json_object"}:
            raise ValueError("Use json_schema, or json_object for a compatible gateway")
        return value


class PhoneLiveSettings(StrictModel):
    # Null uses a separate visual observer on the configured phone gateway.
    realtime: ModelEndpoint | None = None
    interval_seconds: float = Field(default=1.0, ge=0.25, le=5)
    max_frames: int = Field(default=120, ge=1, le=1200)


class DeviceSettings(StrictModel):
    adb_path: str = "adb"
    serial: str | None = None
    timeout_seconds: float = Field(default=15, gt=0, le=60)

    def adb_executable(self, project_root: Path) -> str:
        if os.path.dirname(self.adb_path) and not os.path.isabs(self.adb_path):
            return str(project_root / self.adb_path)
        return self.adb_path


class Limits(StrictModel):
    max_steps: int = Field(default=50, ge=1, le=500)
    max_seconds: float = Field(default=600, gt=0, le=3600)
    api_attempts: int = Field(default=3, ge=1, le=5)
    max_consecutive_failures: int = Field(default=3, ge=1, le=5)
    retry_delay_seconds: float = Field(default=1, ge=0, le=10)
    settle_seconds: float = Field(default=1.5, ge=0, le=30)
    max_unchanged_screens: int = Field(default=3, ge=2, le=20)
    unchanged_threshold: float = Field(default=0.001, ge=0, le=0.1)
    max_repeated_actions: int = Field(default=3, ge=2, le=20)
    max_no_effect_attempts: int = Field(default=2, ge=1, le=5)
    max_observation_age_seconds: float = Field(default=100, gt=0, le=300)
    search_focus_review_seconds: float = Field(default=15, gt=0, le=120)
    search_focus_review_attempts: int = Field(default=2, ge=1, le=5)
    pre_action_change_threshold: float = Field(default=0.015, ge=0, le=0.2)
    max_replans: int = Field(default=3, ge=0, le=5)


class SafetySettings(StrictModel):
    min_confidence: float = Field(default=0.9, ge=0.8, le=1)
    # Additional semantic prohibitions are added to both prompts; built-ins cannot be removed.
    extra_forbidden: list[str] = Field(default_factory=list)


class TargetingSettings(StrictModel):
    # Optional local evidence. A workflow's text backend takes precedence when present.
    ocr_worker: str | None = None


class Settings(StrictModel):
    device: DeviceSettings = Field(default_factory=DeviceSettings)
    model: ModelSettings = Field(default_factory=ModelSettings)
    phone_live: PhoneLiveSettings = Field(default_factory=PhoneLiveSettings)
    phone_model: ModelSettings | None = None
    # Optional separate guard provider/model; otherwise the same provider gets a separate request.
    guard_model: ModelSettings | None = None
    limits: Limits = Field(default_factory=Limits)
    safety: SafetySettings = Field(default_factory=SafetySettings)
    targeting: TargetingSettings = Field(default_factory=TargetingSettings)
    logs_dir: str = "logs"


def load_settings(path: Path) -> Settings:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Config must be a YAML mapping")
    return Settings.model_validate(data)
