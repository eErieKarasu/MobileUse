from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest

from mobile.adb import ADB, DeviceError, DeviceOffline
from mobile.device import MobileRuntime
from mobile.ui_tree import parse_ui_tree, read_ui_tree
from phone_agent.ui_evidence import bind_tap, bind_text, sensitive_screen, text_mismatch, verify_ui_change


PKG = "com.example.notes"


def view(text="", **attrs):
    base = {"text": text, "package": PKG, "class": "android.widget.TextView", "bounds": "[5,10][105,70]",
            "enabled": "true", "password": "false", "selected": "false"}
    return ET.Element("node", {**base, **{k.replace("_", "-"): v for k, v in attrs.items()}})


def xml(*views):
    root = ET.Element("hierarchy", rotation="0")
    root.extend(views)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def tree(*views):
    result = parse_ui_tree(xml(*views))
    assert result is not None
    return result


def editor(value="", **attrs):
    return view(value, **{"class": "android.widget.EditText", "focused": "true",
                          "resource_id": PKG + ":id/search_input", **attrs})


def button(label="目录", **attrs):
    return view(label, **{"class": "android.widget.Button", "clickable": "true",
                          "resource_id": PKG + ":id/nav_button", **attrs})


def test_adapter_streams_one_active_window_without_files_and_taps_only_one_fresh_center():
    adb = Mock(spec=ADB)
    adb.command.return_value = xml(button()) + b"UI hierchary dumped to: /proc/self/fd/1\n"
    runtime = MobileRuntime(adb)
    snapshot = runtime.read_ui_tree()
    assert snapshot.sole_package == PKG
    adb.command.assert_called_once_with("exec-out", "uiautomator dump /proc/self/fd/1 | cat")
    target = bind_tap(snapshot, PKG, "目录")
    assert target.locally_actionable and (target.x, target.y) == (55, 40)
    assert runtime.size is None
    with pytest.raises(DeviceError):
        runtime.tap_ui_target(3, 4)
    runtime.tap_ui_target(target.x, target.y)
    adb.command.assert_called_with("shell", "input", "tap", "55", "40")
    with pytest.raises(DeviceError):
        runtime.tap_ui_target(target.x, target.y)


def test_unavailable_ui_tool_preserves_connection_errors_and_clears_tap_binding():
    adb = Mock(spec=ADB)
    adb.command.side_effect = [xml(button()), DeviceError("unavailable")]
    runtime = MobileRuntime(adb)
    assert runtime.read_ui_tree() is not None and runtime.read_ui_tree() is None
    with pytest.raises(DeviceError):
        runtime.tap_ui_target(55, 40)
    adb.command.side_effect = DeviceOffline()
    with pytest.raises(DeviceOffline):
        read_ui_tree(adb)


@pytest.mark.parametrize("data", [b"ERROR: could not get idle state.", b"<hierarchy><node>",
                                 b"<!DOCTYPE hierarchy []><hierarchy></hierarchy>", b"a" * 2_000_001])
def test_incomplete_or_nonstandard_dump_yields_no_local_evidence(data):
    assert parse_ui_tree(data) is None


def test_passwords_and_hidden_text_do_not_survive_parsing_or_appear_in_repr():
    secret = "sensitive account value"
    hidden = view("invisible title", visible_to_user="false")
    hidden.append(button())
    snapshot = tree(editor(secret, password="true", content_desc=secret, hint=secret), hidden)
    assert len(snapshot.nodes) == 1
    assert snapshot.nodes[0].text == snapshot.nodes[0].description == snapshot.nodes[0].hint == ""
    assert secret not in repr(snapshot.nodes[0]) and secret not in repr(snapshot)
    assert sensitive_screen(snapshot, PKG) and bind_text(snapshot, PKG, "literal") is None


def test_unmarked_editor_is_not_retained_and_user_text_is_not_a_credential_prompt():
    field = editor("private typed value")
    field.attrib.pop("password")
    snapshot = tree(field)
    assert snapshot.nodes[0].text == "" and bind_text(snapshot, PKG, "literal") is None
    target = bind_text(tree(editor()), PKG, "读一本叫密码的书")
    assert verify_ui_change(target, tree(editor("读一本叫密码的书")), PKG)


@pytest.mark.parametrize("other", [
    view("请输入验证码"), view("是否允许应用访问相机？"), view("", resource_id=PKG + ":id/passwordEdit"),
    view("", package="com.android.permissioncontroller")])
def test_challenge_or_permission_dialog_is_reported_even_on_an_ordinary_focused_field(other):
    snap = tree(editor(), other)
    assert sensitive_screen(snap, PKG)
    assert bind_text(snap, PKG, "abc") is None


def test_reading_about_passwords_does_not_prevent_navigation_or_an_ordinary_search():
    snapshot = tree(view("文章：为什么软件会请求授权并要求输入密码？"), button(), editor())
    assert not sensitive_screen(snapshot, PKG)
    assert bind_text(snapshot, PKG, "搜索").locally_actionable


def test_system_ui_quick_settings_and_keyguard_have_distinct_handling():
    package = "com.android.systemui"
    settings = tree(button("设置", package=package))
    assert not sensitive_screen(settings, package) and bind_tap(settings, package, "设置") is None
    keyguard = tree(view(package=package, resource_id=package + ":id/keyguard_pattern_view"))
    assert sensitive_screen(keyguard, package)


def test_only_fresh_conflicting_content_on_the_same_focused_field_is_a_contradiction():
    target = bind_text(tree(editor("a")), PKG, "new")
    for visible in ["a", "prefix-new-wrong", "unrelated"]:
        assert text_mismatch(target, tree(editor(visible)), PKG)
    for unavailable in [None, tree(editor("a", focused="false")), tree(editor("a", password="true")),
                        tree(editor("a", resource_id="another.field")), tree(view(), editor("a"))]:
        assert not text_mismatch(target, unavailable, PKG)
    assert not text_mismatch(target, tree(editor("anew")), PKG)
    assert not text_mismatch(target, tree(editor("a")), "other.package")


@pytest.mark.parametrize(("before", "value", "after", "succeeded"), [
    ("", "字符", "字符", True), ("aabb", "x", "aaxbb", True), ("ab", "ac", "acab", True),
    ("替换选择", "overwritten", "overwritten", True), ("a", "a", "a", False),
    ("prior", "literal", "wrong-prefix literal", False), ("", "exact", "exactly", False)])
def test_input_requires_an_exact_change_in_one_focused_field(before, value, after, succeeded):
    target = bind_text(tree(editor(before)), PKG, value)
    assert target.locally_actionable
    result = verify_ui_change(target, tree(editor(after)), PKG)
    assert bool(result) == succeeded
    if result:
        assert value not in result
    assert "value=" not in repr(target)


def test_focus_package_or_identity_changes_and_duplicate_fields_do_not_verify_input():
    target = bind_text(tree(editor()), PKG, "demo")
    for invalid in [tree(editor("demo", focused="false")), tree(editor("demo", resource_id="other")),
                    tree(editor("demo"), editor("demo")), tree(editor("demo", enabled="false")),
                    tree(editor("demo"), view("ad", package="other.package"))]:
        assert verify_ui_change(target, invalid, PKG) is None
    assert bind_text(tree(editor(resource_id="")), PKG, "demo") is None
    assert bind_text(tree(editor()), PKG, "text\nsubmit") is None
    assert verify_ui_change(target, tree(editor("demo")), "other.package") is None


def test_tap_requires_a_unique_named_click_owner_and_a_target_specific_effect():
    tab = view("", clickable="true", resource_id=PKG + ":id/tab")
    tab.append(view("目录"))
    target = bind_tap(tree(tab), PKG, "目录", point=(10, 20))
    assert target and target.locally_actionable
    assert bind_tap(tree(tab, button()), PKG, "目录") is None
    assert bind_tap(tree(tab, button("覆盖")), PKG, "目录") is None
    assert bind_tap(tree(tab), PKG, "目录", point=(999, 999)) is None
    assert verify_ui_change(target, tree(tab, view("收到消息")), PKG) is None
    tab.set("selected", "true")
    assert "选中" in verify_ui_change(target, tree(tab), PKG)
    assert verify_ui_change(target, tree(tab), "other.package") is None


def test_click_requires_a_new_named_heading_or_a_checkable_state_change():
    heading = view("目录", resource_id=PKG + ":id/toolbar_title")
    target = bind_tap(tree(button()), PKG, "目录")
    assert "标题栏" in verify_ui_change(target, tree(heading), PKG)
    assert verify_ui_change(target, tree(view("目录")), PKG) is None
    already = bind_tap(tree(button(), heading), PKG, "目录")
    assert verify_ui_change(already, tree(heading), PKG) is None
    before = tree(button("深色模式", checkable="true", checked="false"))
    toggle = bind_tap(before, PKG, "深色模式")
    assert toggle.locally_actionable
    assert verify_ui_change(toggle, before, PKG) is None
    assert "勾选" in verify_ui_change(toggle, tree(button("深色模式", checkable="true", checked="true")), PKG)


@pytest.mark.parametrize("label", ["发布", "确认付款", "同意", "删除"])
def test_writable_external_actions_cannot_be_dispatched_solely_from_a_matching_label(label):
    target = bind_tap(tree(button(label)), PKG, label)
    assert target is not None and not target.locally_actionable


def native_tabs(label, *, kind="android.widget.TabWidget", row_id="custom",
                nested=False, selected=False, sibling_selected=True):
    tabs = view(**{"class": kind, "bounds": "[0,0][210,80]"})
    other = button("推荐", selected=str(sibling_selected).lower(), bounds="[105,10][205,70]")
    item = view("", clickable="true", resource_id=PKG + ":id/" + row_id, selected=str(selected).lower())
    item.append(view(label))
    if nested:
        row = view()
        row.append(item)
        item = row
    tabs.extend([other, item])
    return tree(tabs)


def test_native_tab_structure_verifies_custom_tab_labels_without_a_name_allowlist():
    label = "随手记"
    target = bind_tap(native_tabs(label), PKG, label)
    assert target.locally_actionable
    assert verify_ui_change(target, native_tabs(label), PKG) is None
    assert "选中" in verify_ui_change(target, native_tabs(label, selected=True, sibling_selected=False), PKG)


@pytest.mark.parametrize("resource, label, selected, role", [
    ("filterOptions", "仅可借阅", "true", "select"),
    ("filterOptions", "仅可借阅", "false", None),
    ("payment_filter", "保存银行卡", "true", None),
    ("choices", "仅可借阅", "true", None),
    ("sortOptions", "确认购买", "true", None),
])
def test_native_panel_needs_clear_role_and_selection(resource, label, selected, role):
    group = view(resource_id=resource, bounds="[0,0][210,80]")
    group.extend([button(label), button("全部", selected=selected, bounds="[110,10][205,70]")])
    target = bind_tap(tree(group), PKG, label)
    assert target.role == role and not target.locally_actionable


@pytest.mark.parametrize(("label", "options"), [
    ("随手记", {"kind": "android.widget.LinearLayout"}), ("随手记", {"nested": True}),
    ("随手记", {"sibling_selected": False}), ("立即支付", {}), ("发布笔记", {}), ("授权登录", {}),
    ("Delete Account", {}), ("随手记", {"row_id": "buttonSubmitPayment"})])
def test_only_an_unambiguous_ordinary_direct_native_tab_can_bypass_visual_review(label, options):
    target = bind_tap(native_tabs(label, **options), PKG, label)
    assert target is not None and not target.locally_actionable
