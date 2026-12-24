"""Freshness gates shared by automatic and visually supervised execution.

The complete target remains pixel-protected by default. A supervised, resource-free
navigation label may instead use frame-bound OCR evidence. Resource buttons cannot
use that exception. Surrounding motion still needs a full-screen semantic review.
"""
from typing import Protocol

from core.schemas import Decision, GuardVerdict
from perception.screenshot import Screenshot


class NavigationEvidence(Protocol):
    def matches(self, frames, bounds, target) -> bool: ...


class FreshnessViolation(ValueError):
    def __init__(self, message: str, *, user_reason: str = "无法确认当前画面仍满足操作条件。"):
        super().__init__(message)
        self.user_reason = user_reason


def validate_freshness(reference: Screenshot, reviewed: Screenshot, latest: Screenshot,
                       decision: Decision, guard: GuardVerdict, threshold: float,
                       navigation: NavigationEvidence | None = None, *, reviewed_samples=()) -> dict:
    if len({(s.width, s.height) for s in (reference, reviewed, latest, *reviewed_samples)}) != 1:
        raise FreshnessViolation("Screen size or orientation changed", user_reason="屏幕尺寸或方向已改变。")
    bounds = decision.target_bounds
    if decision.move.action in {"tap", "finish"} and bounds is None:
        raise FreshnessViolation("Missing complete target bounding box", user_reason="缺少完整的目标区域。")
    if not guard.same_page or (bounds is not None and not guard.target_unchanged):
        raise FreshnessViolation("Guard found a page or target change",
                                 user_reason="审查时页面已改变。" if not guard.same_page else "审查时目标已改变。")
    # Host-supplied OCR evidence is tied to all three exact frames and full bounds.
    # This is deliberately unavailable for resource-consuming or free-draw buttons.
    navigation_ok = bool(navigation and bounds and decision.move.action == "tap"
                         and guard.resource == "none" and guard.allow and guard.screen_safe
                         and guard.target_safe and not guard.risks and guard.background_only_change
                         and navigation.matches((reference, reviewed, latest, *reviewed_samples), bounds, decision.target))
    core = max(reference.target_difference(reviewed, bounds, include_context=False),
               reference.target_difference(latest, bounds, include_context=False),
               reviewed.target_difference(latest, bounds, include_context=False)) if bounds else None
    if bounds and reviewed_samples:
        core = max(core, *(reference.target_difference(s, bounds, include_context=False) for s in reviewed_samples))
    if core is not None and core > threshold and not navigation_ok:
        raise FreshnessViolation("Complete target changed; background cannot exempt target pixels",
                                 user_reason="复拍时目标区域的画面已改变。")
    before = reference.max_tile_difference(reviewed)
    after = reviewed.max_tile_difference(latest)
    context_before = reference.target_difference(reviewed, bounds) if bounds else 0.0
    context_after = max(reference.target_difference(latest, bounds),
                        reviewed.target_difference(latest, bounds)) if bounds else 0.0
    changed = max(before, after, context_before, context_after) > threshold
    exception = bool(bounds and decision.move.action in {"tap", "finish"}
                     and guard.allow and guard.screen_safe and guard.target_safe and not guard.risks
                     and guard.same_page and guard.target_unchanged and guard.background_only_change)
    metrics = dict(pre_guard_change=before, max_tile_difference=after,
                   target_difference=core, reviewed_sample_count=len(reviewed_samples), navigation_label_verified=navigation_ok, target_context_before=context_before,
                   target_context_after=context_after, background_exception=changed and exception)
    if changed:
        if not exception:
            raise FreshnessViolation("Guard did not establish background-only change",
                                     user_reason="画面有变化，无法确认只有背景发生了变化。")
        novelty = reference.novel_change(reviewed, latest, samples=reviewed_samples)
        context_novelty = reference.target_context_novel_change(reviewed, latest, bounds, samples=reviewed_samples)
        metrics.update(new_change=novelty, target_context_new_change=context_novelty)
        if max(novelty, context_novelty) > threshold:
            raise FreshnessViolation("New change outside background motion reviewed by guard",
                                     user_reason="复拍时发现审查画面中未出现的新变化。")
    return metrics
