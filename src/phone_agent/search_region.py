"""Locate the visible application content and system bars in the current screen coordinates."""
from core.schemas import TargetBounds
from mobile.ui_tree import UiTree
from perception.screenshot import Screenshot


_DECOR = {"com.android.internal.policy.DecorView", "com.android.internal.policy.impl.PhoneWindow$DecorView"}
_CONTENT_CONTAINERS = {"android.widget.FrameLayout", "android.widget.RelativeLayout", "android.widget.LinearLayout",
                       "android.view.ViewGroup", "androidx.constraintlayout.widget.ConstraintLayout"}
_BAR_BACKGROUNDS = {"android:id/statusBarBackground", "android:id/navigationBarBackground"}
_SYSTEM_BARS = {"com.android.systemui:id/status_bar", "com.android.systemui:id/navigation_bar_frame",
                "com.android.systemui:id/navigation_bar_view"}


def _inside(inner, outer):
    return outer[0] <= inner[0] and outer[1] <= inner[1] and inner[2] <= outer[2] and inner[3] <= outer[3]


def _inclusive(bounds):
    left, top, right, bottom = bounds
    return [left, top, right - 1, bottom - 1]


def search_region(tree: UiTree | None, package: str, screen: Screenshot | None = None) -> dict | None:
    if not tree:
        return None
    screen_bounds = (0, 0, screen.width, screen.height) if screen is not None else None
    window = tree.window_bounds if tree.sole_package == package else None
    if window and screen_bounds and not _inside(window, screen_bounds):
        return None  # The current screenshot cannot corroborate these window coordinates.
    limit = window or screen_bounds
    nodes = [n for n in tree.nodes if n.package == package]
    editors = [n for n in nodes if n.focused and n.class_name == "android.widget.EditText"]
    content = set()
    decor = set()
    bars = set(tree.system_bar_bounds)
    for n in tree.nodes:
        if ((n.resource_id in _BAR_BACKGROUNDS and n.package in {package, "com.android.systemui"})
                or (n.resource_id in _SYSTEM_BARS and n.package == "com.android.systemui")):
            bars.add(n.bounds)
        if n.package != package or (limit and not _inside(n.bounds, limit)):
            continue
        # Select the content by ancestry. Its geometry must remain independent of an
        # editor positioned outside it, or that conflict would erase the constraint.
        if any(e.path[:len(n.path)] != n.path for e in editors):
            continue
        if n.resource_id == "android:id/content" and n.class_name in _CONTENT_CONTAINERS:
            content.add(n.bounds)
        elif len(n.path) == 1 and n.class_name in _DECOR:
            decor.add(n.bounds)
    if len(content) == 1:
        bounds, source = content.pop(), "android_content"
    elif len(decor) == 1:
        bounds, source = decor.pop(), "decor_view"
    else:
        bounds, source = window, "application_window" if window else "system_bars"
    excluded = [_inclusive(b) for b in sorted(bars) if not screen_bounds or _inside(b, screen_bounds)]
    if not (bounds or excluded):
        return None
    return {"coordinate_space": "original_pixel_xyxy_inclusive", "source": source,
            "bounds": _inclusive(bounds) if bounds else None, "excluded": excluded}


def accepts_editor(region: dict | None, field: TargetBounds) -> bool:
    """An unknown region contributes no veto. Rectangles here include both endpoints."""
    if region is None:
        return True
    box = (field.left, field.top, field.right, field.bottom)
    if region["bounds"] and not _inside(box, region["bounds"]):
        return False
    return all(box[0] > right or box[1] > bottom or box[2] < left or box[3] < top
               for left, top, right, bottom in region["excluded"])
