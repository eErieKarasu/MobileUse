"""Script the outer ReAct decision separately from the existing skill-level replays."""
from collections import deque
import json
from unittest.mock import Mock

from models.base import Reply
from test_phone_chat_runtime import frame, guard_verdict, make_decision


def search_plan(query, app_name=None, *, on_success="finish", space="original_pixel"):
    return Reply(json.dumps(dict(step=dict(
        move=dict(action="search", args=dict(app_name=app_name, query=query)),
        confidence=1., risks=[], observed_effect=None, on_success=on_success,
    ))), 0, {}, space)


def skill_review(*, allow=True, risks=(), reason="已核对技能授权。"):
    return Reply(json.dumps(dict(allow=allow, risks=risks, reason=reason)), 0, {})


def search_turn(device, planner, guard, *, query, app_name=None):
    """Prepend planner frames to recordings starting at skill entry."""
    plans = deque()
    frames = deque()
    if app_name:
        plans.append(make_decision("launch_app", "打开目标应用。", {"app_name": app_name}))
        frames.append(frame("white"))
        if device.foreground != device.resolved:
            frames.extend([frames[0]] * 2)
    plans.append(search_plan(query, app_name))
    frames.append(frame("green"))
    capture = device.screenshot

    def screenshot():
        screen = frames.popleft()
        if not frames:
            device.screenshot = capture
        return screen

    def decide(screen, context, timeout):
        if plans:
            assert context["stage"] == "goal" and context["tools"]["search"]
            return plans.popleft()
        return planner.decide(screen, context, timeout)

    def review(screen, decision, context, timeout):
        if context.get("stage") == "goal" and decision.move.action == "launch_app":
            return guard_verdict(False, "允许本次操作。")
        return guard.review(screen, decision, context, timeout)

    device.screenshot = screenshot
    model = Mock()
    model.decide.side_effect = decide
    model.review.side_effect = review
    model.review_text.return_value = skill_review()
    return model
