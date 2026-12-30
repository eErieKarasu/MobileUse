"""Bind a local UI observation to one user's input and verify that input's effect."""
from dataclasses import dataclass, field
import re
from typing import Literal

from mobile.ui_tree import UiNode, UiTree


_PROTECTED_APPS = {"com.android.permissioncontroller", "com.google.android.permissioncontroller",
                   "com.android.packageinstaller", "com.google.android.packageinstaller",
                   "com.android.credentialmanager"}
_PRIVATE_FIELD = re.compile(
    r"password|passcode|credential|verification.?code|one.?time.?code|captcha|(?:^|[_/])(?:otp|pin|cvv)(?:$|_)|"
    r"密码|口令|验证码|校验码|银行卡号|安全码", re.IGNORECASE)
_CREDENTIAL_PROMPT = re.compile(r"^(?:请(?:您)?输入|请输入|输入|验证|enter (?:your )?)"
                                r".{0,12}(?:密码|口令|验证码|校验码|password|passcode|verification code|otp|pin)"
                                r"[：:。.!！?？]?$", re.IGNORECASE)
_PERMISSION_PROMPT = re.compile(r"^(?:是否允许|要允许|是否授权|allow .{1,60} to (?:access|use))", re.IGNORECASE)
_NAVIGATION = frozenset({"首页", "主页", "书架", "目录", "设置", "发现", "详情", "搜索", "我的", "个人中心",
                         "Home", "Library", "Settings", "Search", "Profile", "关闭弹窗", "关闭广告", "Close ad"})
_DISPLAY_OPTIONS = frozenset({"深色模式", "夜间模式", "自动换行", "显示行号", "Dark mode", "Word wrap"})
_SENSITIVE_ACTION = re.compile(
    r"购买|付款|支付|转账|充值|订阅|下单|确认|提交|发布|发送|分享|删除|清空|移除|注销|退出|"
    r"授权|允许|同意|登录|安装|下载|拨打|上传|举报|拉黑|汇款|打款|发消息|发给|发帖|发文|改密|修改密码|绑定|解绑|"
    r"\b(?:buy|pay|payment|purchase|transfer|recharge|subscribe|checkout|confirm|submit|publish|post|"
    r"send|share|delete|remove|clear|erase|logout|login|allow|grant|agree|install|download|call|upload|report)\b",
    re.IGNORECASE)


def sensitive_action(label: str) -> bool:
    return bool(_SENSITIVE_ACTION.search(label) or _PRIVATE_FIELD.search(label))


def sensitive_screen(tree: UiTree | None, foreground: str | None) -> bool:
    if foreground in _PROTECTED_APPS:
        return True
    if tree is None:
        return False
    has_editor = any(n.class_name == "android.widget.EditText" for n in tree.nodes)
    permission_button = any(n.clickable and (n.text or n.description) in
                            {"允许", "拒绝", "不允许", "确认授权", "Allow", "Deny"} for n in tree.nodes)
    for node in tree.nodes:
        if node.password is True or node.package in _PROTECTED_APPS:
            return True
        is_editor = node.class_name == "android.widget.EditText"
        field_id = node.resource_id.rsplit("/", 1)[-1]
        if node.package == "com.android.systemui" and field_id in {
                "keyguard_password_view", "keyguard_pin_view", "keyguard_pattern_view", "lockPatternView"}:
            return True
        if _PRIVATE_FIELD.search(field_id) and (is_editor or re.search(r"edit|input|field|entry|keypad", field_id, re.I)):
            return True
        if is_editor and any(_PRIVATE_FIELD.search(label) for label in (node.hint, node.description)):
            return True
        # Plain article text mentioning a password or permission is not a prompt.
        for label in (node.text, node.description):
            if not label or len(label) > 100:
                continue
            if has_editor and (_CREDENTIAL_PROMPT.fullmatch(label.strip()) or
                               (not is_editor and _PRIVATE_FIELD.fullmatch(label.strip(" ：:")))):
                return True
            if (has_editor or permission_button) and _PERMISSION_PROMPT.match(label.strip()):
                return True
    return False


@dataclass(frozen=True)
class UiTarget:
    action: Literal["text", "tap"]
    node: UiNode = field(repr=False)
    label: str = field(repr=False)
    value: str = field(repr=False)
    role: Literal["text", "focus", "navigation", "toggle", "select", "selected"] | None
    had_heading: bool = False

    @property
    def locally_actionable(self):
        # Panel actions still require a navigation proposal and matching coordinates.
        return self.role in {"text", "navigation"}

    @property
    def x(self):
        return self.node.center[0]

    @property
    def y(self):
        return self.node.center[1]


def _usable(tree, foreground):
    return (tree is not None and foreground and foreground != "com.android.systemui"
            and tree.sole_package == foreground and not sensitive_screen(tree, foreground))


def _under(node, ancestor):
    return node.path[:len(ancestor.path)] == ancestor.path


def _in_webview(tree, node):
    return any(other.class_name == "android.webkit.WebView" and _under(node, other) for other in tree.nodes)


def unique_node(nodes):
    matches = set(nodes)
    return matches.pop() if len(matches) == 1 else None


def usable_point(tree, node, point=None):
    x, y = point if point is not None else node.center
    return (node.contains(x, y) and not _in_webview(tree, node) and not any(
        other.enabled and other.clickable and other.contains(x, y) and not _under(node, other)
        for other in tree.nodes))


def overlapping_controls(tree, point):
    """Nested click owners form one path. Unrelated owners compete for the same tap."""
    hits = [n for n in tree.nodes if n.enabled and n.clickable and n.contains(*point)]
    deepest = max(hits, key=lambda n: len(n.path), default=None)
    return any(not _under(deepest, n) for n in hits)


def simple_labels(tree, node, allowed):
    return all(child.text in allowed and child.description in allowed and (child == node or not child.clickable)
               for child in tree.nodes if _under(child, node))


def search_editor_role(node):
    name = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", node.resource_id.rsplit("/", 1)[-1])
    search = bool(re.search(r"(?:^|_)(?:search|query)(?:_|$)", name, re.I))
    conversation = r"评论|回复|消息|留言|comment|reply|message|chat"
    for label in (node.hint, node.description):
        if re.match(r"^(?:搜索|搜一搜|search\b)", label.strip(), re.I):
            search = True
        elif re.search(conversation, label, re.I):
            return "conversation"
    if search:
        return "search"
    return "conversation" if re.search(conversation, name, re.I) else None


def _ordinary_editor(tree, node):
    return (node is not None and node.class_name == "android.widget.EditText" and node.enabled
            and node.password is False and node.resource_id
            and sum(n.resource_id == node.resource_id for n in tree.nodes) == 1 and not _in_webview(tree, node))


def bind_text(tree: UiTree | None, foreground: str | None, value: str) -> UiTarget | None:
    if not _usable(tree, foreground) or not value or not value.isprintable():
        return None
    node = unique_node(n for n in tree.nodes if n.focused)
    if not _ordinary_editor(tree, node):
        return None
    return UiTarget("text", node, "", value, "text")


def _heading_present(tree, label):
    for node in tree.nodes:
        if node.clickable or node.class_name != "android.widget.TextView" or label not in (node.text, node.description):
            continue
        view_id = node.resource_id.rsplit("/", 1)[-1]
        if view_id in {"toolbar_title", "action_bar_title", "screen_title", "page_title"}:
            return True
        if any(_under(node, parent) and parent.class_name.endswith(".Toolbar") for parent in tree.nodes):
            return True
    return False


def _label_owners(tree, label, clickables):
    owners = {}
    for node in tree.nodes:
        if not node.enabled or label not in (node.text, node.description):
            continue
        path = node.path
        while path and path not in clickables:
            path = path[:-1]
        if path:
            owners[path] = clickables[path]
    return owners


def _resource_words(node):
    name = node.resource_id.rsplit("/", 1)[-1].replace("_", " ")
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name).casefold()


def _tap_role(tree, node, label):
    words = _resource_words(node)
    if sensitive_action(label + " " + words) or not simple_labels(tree, node, {"", label}):
        return None
    if not node.checkable and {"expand", "collapse"}.intersection(words.split()):
        return "toggle"
    if label in _NAVIGATION or (node.checkable and label in _DISPLAY_OPTIONS):
        return "navigation"
    parent = next((n for n in tree.nodes if n.path == node.path[:-1]), None)
    if not parent or not parent.enabled:
        return None
    group = _resource_words(parent)
    tab = parent.class_name == "android.widget.TabWidget"
    if not tab and (parent.clickable or sensitive_action(group) or not {"filter", "sort"}.intersection(group.split())):
        return None
    options = [n for n in tree.nodes if n.path[:-1] == parent.path and n.enabled and n.clickable]
    radio = parent.class_name == "android.widget.RadioGroup"
    if not tab and any(n.checkable != radio for n in options):
        return None
    states = [n.checked if radio else n.selected for n in options]
    if len(states) < 2 or None in states or sum(states) != 1:
        return None
    if tab:
        return "navigation"
    return "selected" if (node.checked if radio else node.selected) else "select"


def bind_tap(tree: UiTree | None, foreground: str | None, label: str, *, point=None) -> UiTarget | None:
    if not _usable(tree, foreground) or not label:
        return None
    clickables = {n.path: n for n in tree.nodes if n.clickable and n.enabled}
    node = unique_node(_label_owners(tree, label, clickables).values())
    if not node or not usable_point(tree, node, point):
        return None
    return UiTarget("tap", node, label, "", _tap_role(tree, node, label), _heading_present(tree, label))


def bind_ui_control(tree: UiTree | None, foreground: str, selector: str) -> UiTarget | None:
    """Resolve an exact label or resource id without treating the id as an action label."""
    if not _usable(tree, foreground) or not selector:
        return None
    owners = {n.path: n for n in tree.nodes if n.enabled and n.clickable}
    labels = _label_owners(tree, selector, owners)
    matches = labels.copy()
    for node in tree.nodes:
        if node.enabled and (selector in (node.resource_id, node.resource_id.rsplit("/", 1)[-1])
                             or (node.class_name == "android.widget.EditText" and node.hint == selector)):
            matches[node.path] = node
    node = unique_node(matches.values())
    if not node or not node.clickable or not usable_point(tree, node):
        return None
    if _ordinary_editor(tree, node):
        return UiTarget("tap", node, selector, "", "focus")
    # Resolve the visible label again so an id cannot bypass click policy or
    # stand in for evidence that a particular destination appeared.
    label = selector if node.path in labels else node.text or node.description
    target = bind_tap(tree, foreground, label)
    if target and target.node == node:
        return target


def native_scroll(tree, package, args):
    """Only vertical browsing inside one native list, away from actionable controls."""
    if not _usable(tree, package) or args.x1 != args.x2 or abs(args.y1 - args.y2) < 80:
        return False
    node = unique_node(n for n in tree.nodes if n.enabled and n.scrollable
                       and n.contains(args.x1, args.y1) and n.contains(args.x2, args.y2))
    return (node is not None and not node.clickable
            and node.class_name in {"android.widget.ScrollView", "android.widget.ListView", "androidx.recyclerview.widget.RecyclerView"}
            and usable_point(tree, node, (args.x1, args.y1)))


def dismiss_icon(screen, decision, tree):
    """Confirm the X itself, not just a planner's description of a dismiss action."""
    box, point = decision.target_bounds, decision.move.args
    text = " ".join(filter(None, (decision.target, decision.step_title)))
    if not re.search(r"关闭.{0,12}(?:弹窗|广告|浮层|弹框|窗口)|关闭按钮|叉号|[×✕]|\b(?:close|dismiss) (?:ad|popup|dialog)\b", text, re.I) or _SENSITIVE_ACTION.search(text):
        return False
    if tree and any(n.contains(point.x, point.y) and (n.clickable or n.checkable) for n in tree.nodes):
        return False  # A real Android control must be identified by its owner.
    w, h = box.right - box.left + 1, box.bottom - box.top + 1
    if min(w, h) < 12 or max(w, h) > min(2 * min(w, h), min(screen.width, screen.height) / 5):
        return False
    if abs(point.x - (box.left + box.right) / 2) > w / 5 or abs(point.y - (box.top + box.bottom) / 2) > h / 5:
        return False
    # Look for four contrasting diagonal arms around the tap, in either polarity.
    tile = screen.image().crop((box.left, box.top, box.right + 1, box.bottom + 1)).convert("L").resize((33, 33))
    pixels = tile.load()
    matches = 0
    for radius in (5, 7, 9, 11, 13):
        arms = [pixels[16 + x, 16 + y] for x in (-radius, radius) for y in (-radius, radius)]
        arms.append(pixels[16, 16])
        gaps = [pixels[16 + x, 16 + y] for x, y in ((0, radius), (radius, 0), (0, -radius), (-radius, 0))]
        if min(arms) - max(gaps) >= 65 or min(gaps) - max(arms) >= 65:
            matches += 1
    return matches >= 2


def _inserted(before, after, value):
    if before == after:
        return False
    if after == value:
        return True
    if len(after) != len(before) + len(value):
        return False
    # Any insertion must lie between the unchanged prefix and suffix. Repeated
    # letters can give several equivalent insertion points.
    prefix = next((i for i, (a, b) in enumerate(zip(before, after)) if a != b), len(before))
    suffix = next((i for i, (a, b) in enumerate(zip(reversed(before), reversed(after))) if a != b), len(before))
    return after.find(value, len(before) - suffix, prefix + len(value)) != -1


def _text_result(target, tree, foreground) -> bool | None:
    if target.action != "text" or target.node.package != foreground:
        return None
    current = bind_text(tree, foreground, target.value)
    if (not current or current.node.resource_id != target.node.resource_id
            or current.node.path != target.node.path):
        return None
    return _inserted(target.node.text, current.node.text, target.value)


def text_mismatch(target: UiTarget, tree: UiTree | None, foreground: str | None) -> bool:
    """After settling, a definite mismatch in the same ordinary field is contrary evidence."""
    return _text_result(target, tree, foreground) is False


def verify_ui_change(target: UiTarget, tree: UiTree | None, foreground: str | None) -> str | None:
    if target.action == "text":
        return "已通过同一输入框的内容变化确认文字输入。" if _text_result(target, tree, foreground) else None
    if not _usable(tree, foreground) or target.node.package != foreground:
        return None
    if target.role == "focus":
        current = unique_node(n for n in tree.nodes if n.focused)
        if (_ordinary_editor(tree, current) and current.resource_id == target.node.resource_id
                and current.path == target.node.path):
            return "Android 已确认目标输入框获得焦点。"
        return None
    current = bind_tap(tree, foreground, target.label)
    if current:
        old, new = target.node, current.node
        if (new.class_name != old.class_name or new.resource_id != old.resource_id
                or (not old.resource_id and new.path != old.path)):
            return None
        if (new.checkable and old.checkable and None not in (old.checked, new.checked) and new.checked != old.checked):
            return "已通过目标控件的勾选状态变化确认点击。"
        if new.selected is True and old.selected is False:
            return "已通过目标控件的选中状态变化确认点击。"
    elif (not target.had_heading and _heading_present(tree, target.label)
          and not _label_owners(tree, target.label, {n.path: n for n in tree.nodes if n.clickable})):
        return "已在新页面的标题栏确认目标页面。"
    return None
