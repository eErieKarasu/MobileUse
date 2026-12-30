"""Closed, typed phone tools. Review one plan, then execute and verify in order."""
from typing import ClassVar, Literal

from pydantic import Field

from core.schemas import StrictModel
from phone_agent.control import ChatHalted
from phone_agent.decisions import SearchArgs, SkillMove, valid_search_query
from phone_agent.skill import SkillContext, SkillRejected, SkillResult
from phone_agent.tools import PhoneTools
from phone_agent.ui_evidence import sensitive_action


class OpenApp(StrictModel):
    tool: Literal["open_app"]
    name: str = Field(min_length=1, max_length=100)


class TapUI(StrictModel):
    tool: Literal["tap_ui"]
    target: str = Field(min_length=1, max_length=100)


class TypeText(StrictModel):
    tool: Literal["type_text"]
    text: str = Field(min_length=1, max_length=1000, repr=False)


class Press(StrictModel):
    tool: Literal["press"]
    key: Literal["home", "recents", "back", "enter"]


class SearchInApp(StrictModel):
    tool: Literal["search"]
    query: str = Field(min_length=1, max_length=1000, repr=False)


class ToolSequenceArgs(StrictModel):
    steps: list[OpenApp | TapUI | TypeText | Press | SearchInApp] = Field(min_length=1, max_length=8)


class ToolSequence(StrictModel, SkillMove):
    title: ClassVar[str] = "组合工具"
    action: Literal["tool_sequence"]
    args: ToolSequenceArgs

    def input_texts(self):
        return tuple(step.text if isinstance(step, TypeText) else step.query
                     for step in self.args.steps if isinstance(step, (TypeText, SearchInApp)))


_KEY_TITLES = {"home": "返回桌面", "recents": "显示最近任务", "back": "返回上一层", "enter": "使用键盘搜索"}


class ToolSequenceSkill:
    name = "tool_sequence"
    move = ToolSequence
    description = (
        "一次规划 1 到 8 个顺序执行的原生操作，均须由 goal 明确授权，无条件、无消费。"
        "open_app(name) 用原应用名。tap_ui(target) 用明确的导航控件或输入框文字、描述或精确资源 ID，勿猜坐标。"
        "type_text(text) 填写原文，限当前已聚焦的空框或紧接 tap_ui 聚焦的空框。"
        "press(key) 支持 home、recents、back，之后只能接 open_app。enter 只在最后一步提交刚输入的搜索词，禁止发送消息。"
        "打开应用后搜索优先用 open_app + search(query)，search 仅末步，自动输入并提交原词且核验结果页。"
        "应用名和所有输入逐字取自 goal。需看画面才能决定的步骤留给下一轮，on_success 填 continue。"
    )

    def __init__(self, ctx, apps, search, policy, tools):
        self.apps, self.search, self.policy = apps, search, policy
        self.device, self.goal, self.tools = ctx.device, ctx.chat.goal, tools
        self.steps, self.max_steps = ctx.steps, ctx.limits.max_steps
        self.enabled = search.enabled and apps.can_observe

    def bind(self, args: ToolSequenceArgs, source: str | None) -> dict:
        """Reject an invalid tail before sending even the first input."""
        if self.steps.current.get("number", 1) + len(args.steps) - 1 > self.max_steps:
            raise ChatHalted("剩余步数不足以执行整个组合，未开始操作。")
        package, launches = source, {}
        for index, step in enumerate(args.steps):
            last = index == len(args.steps) - 1
            previous = args.steps[index - 1] if index else None
            if isinstance(step, OpenApp):
                if not step.name.strip() or step.name not in self.goal:
                    raise SkillRejected("仅允许打开本次指令指定的应用。")
                task = self.apps.resolve_requested(step.name)
                if not task.package or (task.package != package and not self.apps.can_launch(task)):
                    raise SkillRejected("无法唯一确定可启动的应用。")
                launches[index] = task
                package = task.package
            elif not package:
                raise SkillRejected("无法确认组合操作的前台应用。")
            elif isinstance(step, TapUI):
                if (not callable(getattr(self.device, "tap_ui_target", None)) or not step.target.strip()
                        or not step.target.isprintable() or sensitive_action(step.target)):
                    raise SkillRejected("该控件不适合原生组合操作。")
            elif isinstance(step, TypeText):
                if (not self.tools["text"] or step.text not in self.goal or not valid_search_query(step.text)
                        or (index and not isinstance(previous, TapUI))):
                    raise SkillRejected("输入必须绑定本轮原文和指定的输入框。")
            elif isinstance(step, SearchInApp):
                if not last or not valid_search_query(step.query):
                    raise SkillRejected("应用内搜索必须是最后一步且使用有效的原词。")
                self.search.bind(SearchArgs(app_name=None, query=step.query), package)
            elif isinstance(step, Press):
                if step.key == "enter":
                    if (not last or not isinstance(previous, TypeText)
                            or not callable(getattr(self.device, "prepare_bound_ime_search", None))):
                        raise SkillRejected("回车仅用于刚刚填写且可绑定的键盘搜索。")
                    self.search.bind(SearchArgs(app_name=None, query=previous.text), package)
                elif not self.tools[step.key]:
                    raise SkillRejected("设备不支持指定的按键。")
                # A system key may leave the app. No old selector can target
                # the new foreground until a named launch binds it again.
                package = None
        return dict(plan=args.steps, source=source, launches=launches)

    def run(self, ctx: SkillContext, *, plan, source, launches) -> SkillResult:
        number = ctx.steps.current["number"]
        tools = PhoneTools(ctx, self.apps, self.search, self.policy, source)
        receipts = []
        for index, step in enumerate(plan):
            ctx.remaining()
            if index:
                ctx.steps.begin(number + index)
            if self.apps.current_package() != tools.package:
                raise ChatHalted("组合操作期间前台应用已改变，已停止后续操作。")
            if isinstance(step, OpenApp):
                result = tools.open_app(launches[index])
            elif isinstance(step, TapUI):
                ctx.steps.update("reviewing", action="tap", title=f"点击 · {step.target}")
                result = tools.tap_ui(step.target)
            elif isinstance(step, TypeText):
                ctx.steps.update("reviewing", action="text", title="输入文字")
                following = plan[index + 1] if index + 1 < len(plan) else None
                result = tools.type_text(step.text, require_focus_step=index > 0,
                                         for_search=isinstance(following, Press) and following.key == "enter")
            elif isinstance(step, Press):
                ctx.steps.update("reviewing", action="search" if step.key == "enter" else step.key,
                                 title=_KEY_TITLES[step.key])
                result = tools.press(step.key, query=plan[index - 1].text if step.key == "enter" else None)
                if index + 1 < len(plan):
                    tools.package = self.apps.current_package()
            elif isinstance(step, SearchInApp):
                result = self.search.run(ctx, package=tools.package, query=step.query)
            else:
                raise ChatHalted("无法识别组合工具，已停止操作。")
            if result.status != "success":
                return result
            receipts.append(result.reason)
        return SkillResult("success", "".join(receipts), data=dict(tools=[s.tool for s in plan], **result.data))
