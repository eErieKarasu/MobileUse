from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4


LAUNCH_ID_ENV = "MOBILEUSE_DASHBOARD_LAUNCH_ID"


class RunLog:
    def __init__(self, root: Path, game_id: str, task_id: str, *, serial: str | None = None):
        now = datetime.now().astimezone()
        self.path = root / now.strftime("%Y-%m-%d") / game_id / (
            now.strftime("%H%M%S") + "_" + task_id + "_" + uuid4().hex[:8])
        self.path.mkdir(parents=True, exist_ok=False)
        self.events_path = self.path / "actions.jsonl"
        self.serial = serial

    def event(self, kind: str, **fields) -> None:
        record = {"timestamp": datetime.now().astimezone().isoformat(), "event": kind, **fields}
        if kind == "task_start" and self.serial:
            record["serial"] = self.serial
        if kind == "task_start" and (launch_id := os.environ.get(LAUNCH_ID_ENV)):
            try:
                token = UUID(launch_id)
            except ValueError:
                token = None
            if token and token.version == 4 and str(token) == launch_id:
                record["launch_id"] = launch_id
        with self.events_path.open("a", encoding="utf-8") as out:
            out.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
            out.flush()
            os.fsync(out.fileno())

    def screenshot(self, step: int, png: bytes, suffix: str = "") -> str:
        name = f"step_{step:03d}{suffix}.png"
        (self.path / name).write_bytes(png)
        self.event('screenshot',step=step,screenshot=name)
        return name

    def result(self, result: dict) -> None:
        temporary = self.path / "result.json.tmp"
        temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        temporary.replace(self.path / "result.json")
