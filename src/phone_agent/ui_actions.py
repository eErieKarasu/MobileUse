"""Verify a named control or text insertion against the device's current UI tree."""
from dataclasses import dataclass, field
from functools import partial
import re
from typing import Literal

from mobile.adb import DeviceError, DeviceOffline, DeviceUnauthorized
from phone_agent.actions import apply_move, read_device
from phone_agent.control import ChatHalted
from phone_agent.decisions import GoalCheck, TextArgs, TextInput
from phone_agent.ui_evidence import bind_tap, bind_text, sensitive_screen, text_mismatch, verify_ui_change
from phone_agent.steps import dispatch_input


class SensitiveScreen(ChatHalted):
    """The observed screen contains a protected control or prompt."""


@dataclass(frozen=True)
class ControlRequest:
    action: Literal["tap", "text"]
    value: str = field(repr=False)
    field_name: str | None = None
    destination: bool = False

    @property
    def answer(self):
        if self.destination:
            return f"已进入「{self.value}」。"
        return "已输入文字。" if self.action == "text" else "已点击指定控件。"


def requested_control(goal):
    match = re.fullmatch(r"(?:请(?:你)?\s*)?(?:帮我\s*)?"
                         r"(?:(?:在(?P<field>[^。！？；，\n]{0,30}?(?:输入框|搜索框))(?:中|里|内)?)?(?P<text>输入)|"
                         r"(?:点击|点按)(?:一下)?|(?P<destination>进入|切换到|前往))\s*[：:]?\s*(?P<value>.+)", goal.strip())
    if not match:
        return None
    action = "text" if match["text"] else "tap"
    value = match["value"]
    qualifier = r"(?:文字|文本)" if action == "text" else "按钮"
    if re.fullmatch(qualifier, value):
        return None
    value = re.sub(r"^" + qualifier + r'\s*(?:[：:]\s*|(?=[「“"]))', "", value)
    for left, right in (("「", "」"), ("“", "”"), ('"', '"')):
        if value.startswith(left):
            end = value.find(right, 1)
            if end < 1 or value[end + 1:] not in {"", "。", "！", "!"}:
                return None
            value = value[1:end]
            break
    else:
        if action == "tap":
            value = value.removesuffix("。")
        # Multi-clause or qualified commands need the full goal planner.
        if re.search(r'[「」“”"。！？?!，,；;\n]|并|然后|接着|之后|再|告诉我|是否|密码|验证码|口令'
                     r'|后(?:返回|发送|提交|点击|打开|按)|(?:到|在).*(?:框|栏)', value):
            return None
        if action == "text" and value.startswith(("刚才", "上面", "之前", "这段", "那段", "我的", "用户名", "手机号")):
            return None
    if not value.strip() or len(value) > (1000 if action == "text" else 100):
        return None
    name = match["field"]
    if name in {"输入框", "当前输入框", "已聚焦的输入框"}:
        name = None
    return ControlRequest(action, value, name, bool(match["destination"]))


def _current_tree(device, remaining, *, expected_package=None, read=None):
    read = read or getattr(device, "read_ui_tree", None)
    if not callable(read):
        return None, None

    try:
        package = read_device(device, "foreground_package", remaining)
        if expected_package and package and package != expected_package:
            return None, None
        if sensitive_screen(None, package):
            raise SensitiveScreen("当前界面涉及敏感系统操作，请在设备上处理。")
        tree = read()
        remaining()
        if tree is None or read_device(device, "foreground_package", remaining) != package:
            return None, None
        remaining()
    except (DeviceOffline, DeviceUnauthorized):
        raise
    except DeviceError:
        remaining()
        return None, None
    package = package or tree.sole_package
    if expected_package and package != expected_package:
        return None, None
    if sensitive_screen(tree, package):
        raise SensitiveScreen("当前界面涉及凭据、身份验证或敏感授权，请在设备上处理。")
    return tree, package


def bind_control(device, request, remaining, *, point=None, expected_package=None):
    tree, package = _current_tree(device, remaining, expected_package=expected_package)
    if tree is None:
        return None
    if request.action == "text":
        target = bind_text(tree, package, request.value)
        if target and request.field_name is not None:
            name = request.field_name.removesuffix("框").removesuffix("输入").strip("「」“”\"")
            if not {request.field_name, name}.intersection(filter(None, (target.node.hint, target.node.description))):
                return None
        return target
    target = bind_tap(tree, package, request.value, point=point)
    if request.destination and target and target.node.checkable:
        return None
    return target


def wait_for_control_effect(device, target, changes, remaining):
    mismatch = False

    def probe():
        nonlocal mismatch
        tree, package = _current_tree(device, remaining)
        evidence = verify_ui_change(target, tree, package)
        mismatch = not evidence and text_mismatch(target, tree, package)
        return evidence

    evidence = changes.wait_until(probe, timeout=2.0, interval=.25)
    if evidence is None and mismatch:
        raise ChatHalted("操作已发送，目标输入框的内容与本次输入不符。")
    return evidence


def try_control_request(turn, request):
    """A local control gets one input. Only its result check may fall back to vision."""
    device, steps, remaining = turn.device, turn.steps, turn.remaining
    if any(rule.strip() for rule in turn.context["extra_forbidden"]):
        return None
    tap = getattr(device, "tap_ui_target", None)
    if request.action == "tap" and not callable(tap):
        return None
    target = bind_control(device, request, remaining)
    if target is None or not target.locally_actionable:
        return None
    if request.action == "tap":
        title = "进入指定页面" if request.destination else "点击指定控件"
        expected = "可见指定控件对应的新页面或选中状态。仅看见原按钮不足以证明。"
        args = dict(x=target.x, y=target.y)
        send = partial(tap, **args)
    else:
        title, expected = "输入文字", "目标输入框中出现用户要求的完整文字。"
        move = TextInput(action="text", args=TextArgs(text=request.value))
        args = move.args.model_dump()
        send = partial(apply_move, device, move, turn.chat, turn.serial)
        steps.input_texts.add(request.value)

    turn.context["stage"] = "control"
    steps.begin(1, request.action, title, expected=expected)
    sent = dispatch_input(turn.control, remaining, steps, turn.context, send,
                          move=dict(action=request.action, args=args), target=title, expected=expected,
                          validate=lambda: bind_control(device, request, remaining) == target)
    if not sent:
        return None
    completed = turn.observe_input(request.action, None, target, request, expected, turn.changes)
    remaining()
    if completed:
        return completed
    package = target.node.package
    check = GoalCheck(success_criteria=expected, candidate_answer=request.answer, foreground_app=package)
    return turn.check_goal(check, package=package, dispatched=True, retry=False)
