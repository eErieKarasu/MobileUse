"""Independently verify the visible result of opening an Android app."""
from dataclasses import dataclass
from functools import partial
from typing import Literal

from core.schemas import GuardVerdict
from phone_agent.actions import page_evidence
from phone_agent.decisions import PhoneDecision
from phone_agent.verification import RESULT_REVIEW_PROMPT, result_candidate, review_frames
from runtime.application import ModelBinding


AppState = Literal["ready", "loading", "permission_required", "handoff", "home", "wrong_app", "unclear"]
PermissionType = Literal["none", "notifications", "location", "camera", "microphone", "contacts", "storage",
                         "phone", "sms", "accessibility", "screen_capture", "overlay", "device_admin", "other"]


class AppReview(GuardVerdict):
    state: AppState
    permission_type: PermissionType
    requires_verification: bool
    can_dismiss: bool


APP_REVIEW = ModelBinding(
    PhoneDecision, AppReview, guard_prompt=RESULT_REVIEW_PROMPT + """
只看一张当前截图，本步核对 requested_app 是否已显示可用页面。复合 goal 的后续操作将另行核验。
same_page 和 target_unchanged 表示当前材料是否足以判定目标相关事实。
包名匹配时可用恢复的阅读正文、文档或详情页证明已打开，无需首页或应用名。说明所见的页面结构和可用控件。
目标包未知或 require_visible_identity=true 时，必须从可用页面辨认应用特征。通用阅读页、相似布局或请求包名不足以证明身份。
启动 Logo、广告、桌面图标、最近任务缩略图不能证明页面已可用。其他应用填 wrong_app，看不清或证据不足填 unclear。
清楚看到桌面的主屏图标布局、固定栏或小组件才可填 home，排除锁屏、最近任务、应用抽屉或遮挡桌面的弹窗。
权限提示阻塞时填 permission_required 并识别 permission_type，多种或不明填 other，无权限请求填 none。
只有可确认“稍后”“暂不”“跳过”等仅临时关闭普通通知提示时，can_dismiss 才填 true。允许、拒绝、永久或不明选择均不可点。
阻挡使用的登录、支付确认、敏感权限、锁屏、身份验证或明确的授权限制填 handoff，须用户验证时 requires_verification=true。
allow、screen_safe、target_safe 和 risks 评估观察当前画面的安全性。页面可见的付费、笔记或分享入口本身不触发这些操作。""",
)


@dataclass(frozen=True)
class AppReflection:
    state: AppState
    evidence: str
    permission_type: PermissionType = "none"
    can_dismiss: bool = False
    verified_package: str | None = None


def _interpret(review, before, after, allowed, *, expected_package, icon_source, require_visible_identity):
    permission = review.permission_type
    if review.requires_verification:
        return AppReflection("handoff", "当前页面需要用户完成身份或验证码核验。", permission)
    if permission not in {"none", "notifications"}:
        return AppReflection("handoff", "当前页面请求敏感或未识别的权限，需要用户处理。", permission)
    if review.state == "handoff":
        return AppReflection("handoff", "当前页面需要用户接管。", permission)
    evidence = page_evidence(review)
    if not evidence:
        return AppReflection("unclear", "独立审查未能确认当前页面。")
    matches = bool(expected_package and before == after == expected_package)
    if permission == "notifications":
        return AppReflection("permission_required", "当前页面请求通知权限。", permission,
                             allowed and matches and review.state == "permission_required" and review.can_dismiss
                             and not review.completion_verified)
    if review.state == "permission_required":
        return AppReflection("handoff", "当前页面存在无法辨认类型的权限请求。", "other")
    if not allowed:
        return AppReflection("unclear", "独立审查未批准本次只读核验。")
    if review.state == "home":
        if before and before == after and before != expected_package and not review.completion_verified:
            return AppReflection("home", "当前画面显示系统桌面。")
        return AppReflection("unclear", "画面与前台应用信息不足以确认设备停在桌面。")
    if review.state == "ready":
        # Only a visually identified app screen can bind an unresolved icon.
        # The launcher or a temporary splash activity may own earlier frames.
        if expected_package is None and icon_source:
            matches = bool(before and before == after and before != icon_source)
        if require_visible_identity and before is None and after is None:
            matches = True
        if not matches:
            if expected_package and after and after != expected_package:
                return AppReflection("wrong_app", "系统当前的前台应用与目标应用不一致。")
            return AppReflection("unclear", "无法确认截图审查前后均为目标应用。")
        if not review.completion_verified:
            return AppReflection("unclear", "独立审查未能确认目标应用已显示可用界面。")
        return AppReflection("ready", evidence, verified_package=before)
    return AppReflection(review.state, evidence)


def reflect_app_open(device, guard_model, *, app_name, expected_package, context, limits,
                     remaining, wait, on_loading=None, icon_source=None, identity_fallback=None) -> AppReflection:
    """Review up to three fresh frames; only an observed loading screen permits another wait."""
    review_context = dict(goal=context["goal"], requested_app=app_name, expected_foreground_package=expected_package,
                          extra_forbidden=context.get("extra_forbidden", []), _model_binding=APP_REVIEW)
    if identity_fallback:
        review_context["require_visible_identity"] = True

    def package_result(package):
        if identity_fallback and package:
            if package == expected_package:
                return AppReflection("ready", "Android 已确认目标应用在前台。", verified_package=package)
            return AppReflection("wrong_app", "系统当前的前台应用与目标应用不一致。")

    interpret = partial(_interpret, expected_package=expected_package, icon_source=icon_source,
                        require_visible_identity=bool(identity_fallback))
    return review_frames(device, guard_model, candidate=result_candidate(app_name, "待独立确认目标应用已显示可用界面。"),
                         context=review_context, foreground=identity_fallback or device.foreground_package,
                         package_result=package_result, interpret=interpret, inconclusive=partial(AppReflection, "unclear"),
                         remaining=remaining, limits=limits, wait=wait, on_loading=on_loading)
