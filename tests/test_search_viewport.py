from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from core.schemas import TargetBounds
from mobile.ui_tree import parse_ui_tree
from phone_agent.search_region import accepts_editor, search_region
from test_mobile_ime_search import DUMP_WINDOWS, PACKAGE, device, snapshot
from test_phone_ui_tree import PKG, editor, tree, view


def field(left, top, right, bottom):
    return TargetBounds(left=left, top=top, right=right, bottom=bottom)


def container(bounds, **attrs):
    return view(**{"class": "android.widget.FrameLayout", "resource_id": "android:id/content", "bounds": bounds, **attrs})


def test_content_and_system_bars_share_screenshot_coordinates_in_landscape():
    decor = view(**{"class": "com.android.internal.policy.DecorView", "bounds": "[0,0][2400,1080]"})
    content = container("[78,36][2350,1080]")
    content.append(editor(bounds="[135,48][320,91]"))
    decor.append(content)
    decor.append(view(resource_id="android:id/statusBarBackground", bounds="[0,0][2400,36]"))
    # Edge-to-edge application content can overlap an independently exposed system bar.
    decor.append(view(resource_id="android:id/navigationBarBackground", bounds="[2300,0][2400,1080]"))
    hierarchy = ET.Element("hierarchy", rotation="3")
    hierarchy.append(decor)
    t = parse_ui_tree(ET.tostring(hierarchy))
    region = search_region(t, PKG, SimpleNamespace(width=2400, height=1080))
    assert t.display_rotation == 3 and region["source"] == "android_content"
    assert region["bounds"] == [78, 36, 2349, 1079]
    assert region["excluded"] == [[0, 0, 2399, 35], [2300, 0, 2399, 1079]]
    assert accepts_editor(region, field(78, 36, 2299, 70))
    assert not accepts_editor(region, field(77, 36, 2299, 70))
    assert not accepts_editor(region, field(78, 35, 2299, 70))
    assert not accepts_editor(region, field(78, 36, 2300, 70))


def test_unknown_tree_and_unrelated_resource_ids_do_not_invent_a_candidate_region():
    orphan = container("[0,0][200,300]")
    app_lookalike = view(**{"class": "example.DecorView", "bounds": "[0,0][800,600]"})
    app_lookalike.append(view(resource_id=PKG + ":id/status_bar", bounds="[0,0][800,30]"))
    fake_framework_id = view(resource_id="android:id/content", bounds="[0,0][800,300]")
    other_app = container("[0,0][800,300]", package="third.party")
    current = tree(orphan, app_lookalike, fake_framework_id, other_app, editor(bounds="[30,200][400,250]"))
    screen = SimpleNamespace(width=800, height=600)
    assert search_region(current, PKG, screen) is None
    assert search_region(None, PKG, screen) is None and accepts_editor(None, field(0, 0, 20, 20))


def test_only_system_bar_evidence_excludes_the_observed_strip_without_guessing_an_inset():
    nodes = [editor(), view(resource_id="com.android.systemui:id/navigation_bar_view",
                            package="com.android.systemui", bounds="[0,52][12,225]")]
    region = search_region(tree(*nodes), PKG, SimpleNamespace(width=400, height=300))
    assert region["bounds"] is None and region["source"] == "system_bars"
    assert not accepts_editor(region, field(2, 55, 20, 62))
    assert accepts_editor(region, field(0, 0, 12, 40))


def test_native_only_uses_observed_content_even_if_the_editor_is_outside_its_parent():
    content = container("[0,118][400,600]")
    content.append(editor(bounds="[38,30][315,91]"))
    region = search_region(tree(content), PKG)
    assert region["source"] == "android_content"
    assert not accepts_editor(region, field(38, 30, 314, 90))
    assert search_region(tree(editor()), PKG) is None


def test_two_content_roots_fall_back_to_the_unique_decor():
    decor = view(**{"class": "com.android.internal.policy.DecorView", "bounds": "[40,24][750,420]"})
    decor.extend([container("[40,24][250,420]"), container("[250,24][750,420]")])
    region = search_region(tree(decor), PKG, SimpleNamespace(width=800, height=600))
    assert region["source"] == "decor_view" and region["bounds"] == [40, 24, 749, 419]


def test_focused_multiwindow_snapshot_preserves_current_app_bounds_without_an_additional_device_probe():
    root = snapshot()
    display = root.find("display")
    display.set("rotation", "1")
    app = display.find("window")
    app.set("bounds", "[100,20][260,140]")
    app.find("hierarchy/node").set("bounds", "[120,30][190,48]")
    for layer, kind, bounds in [(4, "TYPE_STATUS_BAR", "[0,0][300,20]"),
                                (1, "TYPE_NAVIGATION_BAR", "[260,0][300,220]"),
                                (-1, "TYPE_STATUS_BAR", "[0,0][300,220]"),
                                (2, "TYPE_APPLICATION", "[0,20][100,140]")]:
        ET.SubElement(display, "window", type=kind, focused="false", layer=str(layer), bounds=bounds)
    runtime = device(root)
    t = runtime.read_focused_app_editor(PACKAGE)
    runtime.adb.command.assert_called_once_with(*DUMP_WINDOWS)
    r = search_region(t, PACKAGE, SimpleNamespace(width=300, height=220))
    assert t.display_rotation == 1
    assert r["source"] == "application_window" and r["bounds"] == [100, 20, 259, 139]
    assert r["excluded"] == [[0, 0, 299, 19], [260, 0, 299, 219]]
    assert accepts_editor(r, field(120, 30, 189, 47))
    assert not accepts_editor(r, field(5, 30, 50, 47))
    assert search_region(t, PACKAGE, SimpleNamespace(width=220, height=300)) is None


@pytest.mark.parametrize("owner,expected", [("com.android.systemui", [[0, 25, 9, 89]]), ("other.app", [])])
def test_system_window_title_requires_android_system_ui_ownership(owner, expected):
    root = snapshot()
    bar = ET.SubElement(root.find("display"), "window", type="TYPE_SYSTEM", title="NavigationBar0",
                        focused="false", layer="3", bounds="[0,25][10,90]")
    ET.SubElement(ET.SubElement(bar, "hierarchy"), "node", package=owner)
    t = device(root).read_focused_app_editor(PACKAGE)
    assert search_region(t, PACKAGE)["excluded"] == expected


@pytest.mark.parametrize("value,expected", [(None, None), ("9", None), ("-1", None), ("0", 0), ("2", 2)])
def test_absent_and_invalid_rotation_remain_unknown(value, expected):
    root = ET.Element("hierarchy")
    if value is not None:
        root.set("rotation", value)
    root.append(editor(focused="false", accessibility_focused="true", editable="false"))
    t = parse_ui_tree(ET.tostring(root))
    assert t.display_rotation == expected
    assert t.nodes[0].editable is False and not t.nodes[0].focused


def test_explicit_noneditable_receiver_and_inconsistent_window_rotation_decline_the_snapshot():
    root = snapshot()
    hierarchy = root.find("./display/window/hierarchy")
    hierarchy.find("node").set("editable", "false")
    assert device(root).read_focused_app_editor(PACKAGE) is None
    hierarchy.find("node").set("editable", "true")
    hierarchy.set("rotation", "1")
    root.find("display").set("rotation", "3")
    assert device(root).read_focused_app_editor(PACKAGE) is None
