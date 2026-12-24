"""Search affordances shared by all Android apps. No package-name routing."""
import re

from mobile.ui_tree import UiNode, UiTree
from phone_agent.search_visual import SEARCH_BUTTON_LABELS, adjacent_button, native_bounds, searched_field_role
from phone_agent.ui_evidence import _SENSITIVE_ACTION, _under, unique_node, usable_point


CLEAR_LABELS = frozenset({
    "清除搜索词", "清除搜索内容", "清空搜索框", "清除查询文字", "清除查询内容", "清除查询",
    "清除文字", "清除文本", "Clear query", "Clear search", "Clear search text", "Clear text",
})
CLEAR_IDS = frozenset({
    "search_close_btn", "search_clear", "search_clear_btn", "search_clear_button",
    "clear_search", "clear_search_btn", "clear_query", "clear_query_button", "text_input_end_icon",
})
SUBMIT_IDS = frozenset({"search_submit_button", "search_submit_btn", "search_go_btn"})
SUBMIT_LABELS = frozenset({"Submit query", "提交查询", "提交搜索", "执行搜索"})
ENTRY_IDS = frozenset({
    "open_search", "action_open_search", "open_search_button", "search_entry",
    "search_entry_button", "nav_search", "home_search", "home_search_icon", "search_bar", "search_icon",
})
ENTRY_LABELS = frozenset({"打开搜索", "进入搜索", "Open search"})
_ENTRY_EXACT_LABELS = frozenset({"搜索", "搜尋", "search"})
_NON_ENTRY_ID_WORDS = frozenset({
    "clear", "close", "cancel", "submit", "go", "result", "results",
    "history", "suggest", "suggestion", "suggestions", "hint", "hot",
    "input", "edit", "editor", "et", "query", "delete", "back", "tab",
    "filter", "sort", "voice", "scan", "camera", "lens", "item", "list",
    "title", "text", "keyword", "word", "tag", "recommend", "empty",
})
EDITOR_HEADINGS = frozenset({
    "搜索历史", "历史搜索", "最近搜索", "搜索建议", "猜你想搜",
    "Search history", "Recent searches", "Suggested searches",
})


def conflicting_action(node: UiNode, *, entry: bool = False) -> bool:
    name = node.resource_id.rsplit("/", 1)[-1]
    words = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name).replace("_", " ").casefold()
    if entry:
        return bool(_SENSITIVE_ACTION.search(words) or re.search(r"\b(?:close|cancel|chat)\b|关闭|取消|清除|清空", words))
    return bool(_SENSITIVE_ACTION.search(re.sub(r"\bsubmit\b", "", words)) or re.search(r"clear|close|cancel|chat|清除|清空", words))


def entry_action_label(label: str) -> bool:
    cleaned = re.sub(r"[,，\s]*(?:按钮|\bbutton)$", "", label.strip(), flags=re.I).strip()
    return bool(
        _SENSITIVE_ACTION.fullmatch(cleaned)
        or cleaned in CLEAR_LABELS | SUBMIT_LABELS
        or cleaned.casefold() in {"关闭", "取消", "清除", "close", "cancel"}
    )


def identified_node(node: UiNode, ids: frozenset[str] | set[str], labels: frozenset[str] | set[str]) -> bool:
    return node.resource_id.rsplit("/", 1)[-1].lower() in ids or bool(labels.intersection((node.text, node.description)))


def _is_entry_identity(node: UiNode) -> bool:
    if (
        node.class_name == "android.widget.EditText"
        or identified_node(node, SUBMIT_IDS | CLEAR_IDS, SUBMIT_LABELS | CLEAR_LABELS)
        or conflicting_action(node, entry=True)
    ):
        return False
    if identified_node(node, ENTRY_IDS, ENTRY_LABELS):
        return True
    if not node.clickable:
        for raw in (node.text, node.description):
            cleaned = re.sub(r"[,，\s]*(?:按钮|图标|\bbutton|\bicon)$", "", raw.strip(), flags=re.I).strip().casefold()
            if cleaned in _ENTRY_EXACT_LABELS:
                return True
    name = node.resource_id.rsplit("/", 1)[-1]
    if name:
        words = set(re.findall(r"[a-z0-9]+", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name).casefold()))
        if "search" in words and not (words & _NON_ENTRY_ID_WORDS):
            return True
    return False


def find_native_entry(tree: UiTree | None, evidence: dict) -> UiNode | None:
    rows = evidence["android_candidates"] = []
    if not tree or not tree.sole_package:
        evidence["android_selection"] = "tree_unavailable" if not tree else "different_or_mixed_packages"
        return None
    nodes = tree.nodes
    labels = {label for n in nodes for label in (n.text, n.description) if label}
    headings = {text for n in nodes if not n.clickable for text in (n.text, n.description)} & EDITOR_HEADINGS
    editing = (any(n.class_name == "android.widget.EditText" or identified_node(n, SUBMIT_IDS, SUBMIT_LABELS)
                   for n in nodes) or len(headings) > 1 or bool(headings and labels & {"搜索", "搜尋", "Search"}))
    owners = {n.path: n for n in nodes if n.clickable or n.checkable}
    named = set()
    for n in nodes:
        if not _is_entry_identity(n):
            continue
        path = n.path
        while path and path not in owners:
            path = path[:-1]
        if path and (n.enabled or path == n.path):
            named.add(path)
        elif not path:
            rows.append(dict(bounds=list(n.bounds), reason="no_clickable_owner"))

    eligible = []
    for path, n in owners.items():
        reason = "eligible"
        if path not in named:
            reason = "no_search_identity"
        elif editing or headings:
            reason = "already_on_search_page"
        elif not n.enabled or not n.clickable or n.checkable:
            reason = "not_enabled_clickable_entry"
        elif not usable_point(tree, n):
            reason = "center_unavailable"
        elif any(
            child.checkable or (child.clickable and child != n)
            or conflicting_action(child, entry=True)
            or any(entry_action_label(label) for label in (child.text, child.description))
            for child in nodes
            if _under(child, n)
        ):
            reason = "contains_other_action"
        else:
            eligible.append(n)
        rows.append(dict(bounds=list(n.bounds), reason=reason))
    control = unique_node(eligible)
    selection = "selected" if control else "ambiguous" if eligible else "no_eligible_candidate"
    evidence["android_selection"] = "already_on_search_page" if editing or (headings and named) else selection
    for row in rows:
        if row["reason"] == "eligible":
            row["reason"] = selection
    return control


def in_search_row(tree: UiTree, editor: UiNode, button: UiNode) -> bool:
    if not adjacent_button(native_bounds(editor), native_bounds(button)):
        return False
    return any(label.strip().casefold() in SEARCH_BUTTON_LABELS
               for node in tree.nodes if _under(node, button) for label in (node.text, node.description))


def find_submit_button(tree: UiTree, editor: UiNode, app_button_only: bool) -> UiNode | None:
    # The text "Search" can also be a suggestion. Bind the actionable owner
    # beside the field, or an explicit submit action on a focused search form.
    candidates = []
    for node in tree.nodes:
        if not node.enabled or not node.clickable or _under(node, editor) or _under(editor, node):
            continue
        explicit = (editor.focused and not app_button_only and identified_node(node, SUBMIT_IDS, SUBMIT_LABELS)
                    and node.class_name in {"android.widget.Button", "android.widget.ImageButton", "android.widget.TextView"})
        if not explicit and not in_search_row(tree, editor, node):
            continue
        if usable_point(tree, node) and all(
            child.enabled and not child.checkable and not conflicting_action(child)
            and (child == node or not child.clickable)
            and all(not label or label.strip().casefold() in SEARCH_BUTTON_LABELS for label in (child.text, child.description))
            for child in tree.nodes if _under(child, node)
        ):
            candidates.append(node)
    return unique_node(candidates)


def is_native_result(tree: UiTree | None, package: str, query: str) -> str | None:
    if not tree or tree.sole_package != package:
        return None
    field = unique_node(
        n for n in tree.nodes
        if n.class_name == "android.widget.EditText" and searched_field_role(tree, n) == "search"
    )
    if not field or field.showing_hint is True or field.text != query:
        return None
    for node in tree.nodes:
        if (
            node.class_name not in {
                "android.widget.ListView",
                "android.widget.GridView",
                "androidx.recyclerview.widget.RecyclerView",
            }
            or not (node.description.strip().casefold() in {"搜索结果", "搜尋結果", "search results"}
                    or (not node.description and node.resource_id.rsplit("/", 1)[-1] in
                        {"search_results", "search_result_list", "search_results_list"}))
        ):
            continue
        for row in tree.nodes:
            if not row.enabled or row == node or not _under(row, node):
                continue
            if (row.resource_id.rsplit("/", 1)[-1] in {"search_result_item", "search_result", "search_result_title", "result_item"}
                    and (row.text or row.description)):
                return "已在目标应用确认原词和搜索结果列表。"
            if not row.clickable and row.text in {"暂无搜索结果", "未找到相关结果", "No results found"}:
                return "已在目标应用确认原词和空结果页。"
    return None
