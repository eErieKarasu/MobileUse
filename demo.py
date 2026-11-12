"""Deterministic synthetic UI and scripted model; no ADB, network, or game connection."""
from __future__ import annotations

import io
import json

from PIL import Image, ImageDraw

from agent.model import Reply
from agent.schemas import Decision, GuardVerdict
from mobile.screenshot import Screenshot


def make_screen(stage: int) -> Screenshot:
    image = Image.new("RGB", (900, 600), (20 + stage * 12, 28, 48))
    draw = ImageDraw.Draw(image)
    draw.text((40, 35), "GAME DAILY AGENT / SYNTHETIC OFFLINE DEMO", fill="white")
    titles = ["Home", "Mail rewards", "All mail rewards claimed"]
    draw.text((40, 105), titles[min(stage, 2)], fill="white")
    if stage < 2:
        draw.rounded_rectangle((300, 240, 600, 360), radius=18, fill=(50, 130, 95))
        draw.text((365, 290), "OPEN MAIL" if stage == 0 else "CLAIM ALL (FREE)", fill="white")
    else:
        draw.text((330, 290), "No rewards remaining", fill=(110, 240, 160))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return Screenshot.from_png(buffer.getvalue())


def make_decision(action: str = "tap", args: dict | None = None, **changes) -> Decision:
    data = {"move": {"action": action, "args": args if args is not None else (
        {"x": 450, "y": 300} if action == "tap" else {})},
        "reason": "执行明确的免费 UI 操作", "observation": "当前可领取免费邮件奖励",
        "target": "一键领取", "confidence": 0.99, "risks": [],
        "target_bounds": {"left": 300, "top": 240, "right": 600, "bottom": 360}
        if action in {"tap", "finish"} else None,
        "completion_evidence": "没有可领取奖励" if action == "finish" else ""}
    data.update(changes)
    return Decision.model_validate(data)


def safe_guard(**changes) -> GuardVerdict:
    data = {"allow": True, "screen_safe": True, "target_safe": True, "risks": [],
            "resource": "free", "reason": "合成场景中的免费领取操作", "completion_verified": True,
            "same_page": True, "target_unchanged": True, "background_only_change": False}
    data.update(changes)
    return GuardVerdict.model_validate(data)


class DemoRuntime:
    def __init__(self):
        self.stage = 0
        self.actions = []

    def set_deadline(self, deadline: float) -> None:
        pass

    def screenshot(self) -> Screenshot:
        return make_screen(self.stage)

    def tap(self, x: int, y: int) -> None:
        if not 300 <= x <= 600 or not 240 <= y <= 360:
            raise ValueError("Synthetic button missed")
        self.actions.append(("tap", x, y))
        self.stage = min(self.stage + 1, 2)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> None:
        self.actions.append(("swipe", x1, y1, x2, y2, duration))

    def back(self) -> None:
        self.actions.append(("back",))

    def home(self) -> None:
        self.actions.append(("home",))

    def launch_app(self, package_name: str) -> None:
        self.actions.append(("launch_app", package_name))

    def wait(self, seconds: float) -> None:
        # Offline simulation advances instantly.
        pass

    def assert_foreground(self, package_name: str) -> None:
        pass


class DemoModel:
    def __init__(self, scenario: str = "success"):
        self.index = 0
        self.scenario = scenario

    def decide(self, screen, context, timeout) -> Reply:
        if self.scenario == "unsafe":
            decision = make_decision(reason="候选动作错误地认为充值按钮是免费领取")
        elif self.index < 2:
            decision = make_decision(target="邮件入口" if self.index == 0 else "一键领取")
        else:
            decision = make_decision("finish")
        self.index += 1
        return Reply(decision.model_dump_json(), 0, {})

    def review(self, screen, decision, context, timeout) -> Reply:
        verdict = safe_guard()
        if self.scenario == "unsafe":
            verdict = safe_guard(allow=False, screen_safe=False, target_safe=False,
                                 risks=["recharge"], resource="premium",
                                 reason="模拟独立审查：目标是充值按钮", completion_verified=False)
        return Reply(verdict.model_dump_json(), 0, {})
