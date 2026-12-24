from subprocess import CompletedProcess, TimeoutExpired
from types import SimpleNamespace

import pytest

from mobile.adb import ADB, DeviceError, DeviceOffline, DeviceUnauthorized
from mobile.apps import AmbiguousApp, AppLaunchRejected, AppLaunchUnconfirmed
from mobile.device import ForegroundMismatch, MobileRuntime


QUERY = ("shell", "cmd", "package", "query-activities", "--components", "--user", "current",
         "-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER")
FOREGROUND = ("shell", "dumpsys", "activity", "activities")


class CatalogTransport:
    def __init__(self, components, listing=""):
        self.responses = {QUERY: components.encode()}
        self.listing = listing.encode()
        self.commands = []
        self.list_queries = 0

    def assert_connected(self):
        pass

    def command(self, *args):
        self.commands.append(args)
        return self.responses[args]

    def app_listing(self):
        self.list_queries += 1
        return self.listing


def test_exact_localized_labels_packages_and_current_user():
    long_name = "An unusually long application title"
    transport = CatalogTransport(
        "com.notes/.Main\ncom.notes/.Second\ncom.long/.Main\n",
        "[server] INFO: List of apps:\n * 私の メモ                        com.notes\n"
        f" - {long_name}\n{' ' * 34}com.long\n"
        " - 私の メモ                        com.otheruser\n",
    )
    device = MobileRuntime(transport)
    assert device.resolve_launchable_app("com.notes") == "com.notes" and transport.list_queries == 0
    assert device.resolve_launchable_app("私の メモ") == "com.notes"
    assert device.resolve_launchable_app(long_name) == "com.long"
    for unknown in ("私の", "com.otheruser", "笔记", "a; input keyevent 3"):
        assert device.resolve_launchable_app(unknown) is None
    assert set(transport.commands) == {QUERY}


def test_new_device_catalog_entry_resolves_without_app_registration():
    transport = CatalogTransport("example.fresh/.Main", " - 星图    example.fresh")
    device = MobileRuntime(transport)
    assert device.resolve_launchable_app("星图") == "example.fresh"
    assert device.resolve_launchable_app("Star Map") is None


def test_catalog_uses_unique_normalized_name_or_close_prefix_after_exact_matches():
    device = MobileRuntime(CatalogTransport(
        "org.book/.Main\norg.notes/.Main\norg.star/.Main\norg.starpro/.Main",
        " - 阅读空间２    org.book\n - Quick-Notes   org.notes\n - 星图    org.star\n - 星图2    org.starpro"))
    assert device.resolve_launchable_app("阅读空间") == "org.book"
    assert device.resolve_launchable_app("Quick Notes") == "org.notes"
    assert device.resolve_launchable_app("QUICKNOT") == "org.notes"
    assert device.resolve_launchable_app("星图") == "org.star"
    for query in ("阅读", "图2", "Quick", "org.boo", "空间"):
        assert device.resolve_launchable_app(query) is None


def test_catalog_lists_possible_versions_without_guessing():
    device = MobileRuntime(CatalogTransport(
        "org.first/.Main\norg.second/.Main", " - 星图2    org.first\n - 星图3    org.second"))
    with pytest.raises(AmbiguousApp) as error:
        device.resolve_launchable_app("星图")
    assert error.value.candidates == ("星图2（org.first）", "星图3（org.second）")


def test_compact_search_reads_the_launcher_catalog_only_once_per_turn():
    transport = CatalogTransport("org.book/.Main", " - 阅读空间    org.book")
    device = MobileRuntime(transport)
    device.set_deadline(100)
    assert device.resolve_launchable_app("阅读空间搜索自然") is None
    assert device.resolve_launchable_app("阅读空间") == "org.book"
    assert transport.commands == [QUERY] and transport.list_queries == 1
    device.set_deadline(200)
    transport.listing = b""
    assert device.resolve_launchable_app("阅读空间") is None
    assert transport.list_queries == 2


@pytest.mark.parametrize("stage", ["components", "labels"])
def test_catalog_capability_failure_can_fall_back_only_while_connected(stage):
    transport = CatalogTransport("example.notes/.Main")
    def unavailable(*args):
        raise DeviceError("Unsupported catalog operation")
    if stage == "components":
        transport.command = unavailable
    else:
        transport.app_listing = unavailable
    device = MobileRuntime(transport)
    assert device.resolve_launchable_app("笔记") is None
    transport.assert_connected = unavailable
    with pytest.raises(DeviceError):
        device.resolve_launchable_app("笔记")


def test_duplicate_installed_label_requires_a_package_to_distinguish_apps():
    transport = CatalogTransport("com.copy/.Icon\ncom.gallery/.Launcher",
                                 " - 相册      com.copy\n * 相册      com.gallery")
    device = MobileRuntime(transport)
    with pytest.raises(AmbiguousApp):
        device.resolve_launchable_app("相册")
    for package in ("com.copy", "com.gallery"):
        assert device.resolve_launchable_app(package) == package
    assert transport.list_queries == 1


def test_availability_is_separate_from_package_binding_and_sends_no_launch():
    transport = CatalogTransport("com.gallery/.Launcher")
    device = MobileRuntime(transport)
    assert device.resolve_launchable_app("相册") is None
    assert device.resolve_launchable_app("com.gallery") == "com.gallery"
    probe = ("shell", "command -v am || :")
    for output, available in [(b"", False), (b"/system/bin/am\n", True)]:
        transport.responses[probe] = output
        assert device.can_launch_app() is available
    transport.responses[QUERY] = b"No activities found"
    assert device.resolve_launchable_app("com.gallery") is None
    assert transport.commands == [QUERY, QUERY, probe, probe, QUERY]


STARTING = b"Starting: Intent { act=android.intent.action.MAIN cmp=com.gallery/.Icon$Alias }"


@pytest.mark.parametrize(("stdout", "stderr", "code", "error"), [
    (STARTING, b"", 0, None),
    (STARTING, b"Warning: Activity not started, its current task has been brought to the front", 0, None),
    (STARTING, b"Warning: Activity not started, intent has been delivered to currently running top-most instance.", 0, None),
    (STARTING, b"Warning: Activity not started because the current activity is being kept for the user.", 0, AppLaunchRejected),
    (STARTING, b"Error: Activity not started, unable to resolve Intent {...}", 1, AppLaunchRejected),
    (STARTING, b"Error: Activity class {private-component} does not exist.", 0, AppLaunchRejected),
    (STARTING, b"Exception occurred while executing 'start':\njava.lang.SecurityException: private details", 255, AppLaunchRejected),
    (STARTING, b"", 1, AppLaunchUnconfirmed),
    (STARTING, b"error: closed", 1, AppLaunchUnconfirmed),
    (b"", b"error: device offline", 1, AppLaunchUnconfirmed),
    (b"", b"", 0, AppLaunchUnconfirmed),
])
def test_phone_launcher_receipts_with_real_adb_exit_handling(monkeypatch, stdout, stderr, code, error):
    package = "com.gallery"
    query = (*QUERY, "-p", package)
    # PackageManager ranks this launcher alias first. Its '$' must survive the device shell.
    start = ("shell", "am", "start", "--user", "current", "-a", "android.intent.action.MAIN",
             "-c", "android.intent.category.LAUNCHER", "-n", "'com.gallery/.Icon$Alias'")
    calls = []

    def run(args, **options):
        assert args[:3] == ["/example/adb", "-s", "phone"]
        command = tuple(args[3:])
        calls.append(command)
        if command == query:
            return CompletedProcess(args, 0, b"com.other/.Main\ncom.gallery/.Icon$Alias\ncom.gallery/.Second", b"")
        if command == ("get-state",):
            return CompletedProcess(args, 0, b"device", b"")
        assert command == start
        return CompletedProcess(args, code, stdout, stderr)

    monkeypatch.setattr("mobile.adb.subprocess.run", run)
    device = MobileRuntime(ADB("/example/adb", "phone"))
    if error:
        with pytest.raises(error) as caught:
            device.start_launcher_activity(package)
        assert "private" not in caught.value.user_reason
        if b"SecurityException" in stderr:
            assert "不允许" in caught.value.user_reason
    else:
        device.start_launcher_activity(package)
    assert calls == [query, ("get-state",), start]


def test_missing_or_foreign_component_never_sends_an_intent():
    transport = CatalogTransport("")
    device = MobileRuntime(transport)
    with pytest.raises(ValueError):
        device.start_launcher_activity("com.gallery; input keyevent 3")
    query = (*QUERY, "-p", "com.gallery")
    transport.responses[query] = b"com.other/.Main\ncom.gallery/.Bad; ls"
    with pytest.raises(AppLaunchRejected) as exc:
        device.start_launcher_activity("com.gallery")
    assert "桌面入口" in exc.value.user_reason
    assert transport.commands == [query]


def test_timeout_after_launch_command_is_an_uncertain_receipt(monkeypatch):
    starts = []

    def run(args, **options):
        if "query-activities" in args:
            return CompletedProcess(args, 0, b"example.reader/.Launcher", b"")
        if "get-state" in args:
            return CompletedProcess(args, 0, b"device", b"")
        assert "start" in args
        starts.append(args)
        raise TimeoutExpired(args, options["timeout"])

    monkeypatch.setattr("mobile.adb.subprocess.run", run)
    with pytest.raises(AppLaunchUnconfirmed):
        MobileRuntime(ADB("/example/adb", "phone")).start_launcher_activity("example.reader")
    assert len(starts) == 1


@pytest.mark.parametrize(("stderr", "error"), [
    (b"error: device offline", DeviceOffline),
    (b"error: device 'phone' not found", DeviceOffline),
    (b"adb: error: device unauthorized.\nSee authorization dialog.", DeviceUnauthorized),
    (b"error: closed", DeviceError),
])
def test_get_state_distinguishes_proven_connection_failures(monkeypatch, stderr, error):
    adb = ADB(serial="phone")
    monkeypatch.setattr(adb, "command_result", lambda *args, **kwargs: CompletedProcess(args, 1, b"", stderr))
    with pytest.raises(DeviceError) as caught:
        adb.assert_connected()
    assert type(caught.value) is error


@pytest.mark.parametrize(("packages", "expected"), [
    ([], None), (["com.notes"], "com.notes"), (["com.notes", "com.notes"], "com.notes"),
    (["com.notes", "com.gallery"], None),
])
def test_sole_foreground_package_preserves_mismatch_evidence(packages, expected):
    transport = CatalogTransport("")
    transport.responses[FOREGROUND] = "\n".join(
        f"  {key}: ActivityRecord{{123 u0 {package}/.Main t42}}"
        for package, key in zip(packages, ("mResumedActivity", "topResumedActivity"))
    ).encode()
    device = MobileRuntime(transport)
    assert device.foreground_package() == expected
    if expected == "com.notes":
        device.assert_foreground("com.notes")
    else:
        with pytest.raises(ForegroundMismatch) as error:
            device.assert_foreground("com.notes")
        assert set(error.value.packages) == set(packages)


def test_label_catalog_uses_bound_host_adb_serial_and_timeout(monkeypatch):
    calls = []
    def run(args, **options):
        calls.append((args, options["env"]["ADB"], options["timeout"]))
        return SimpleNamespace(returncode=0, stdout=b"app catalog")
    monkeypatch.setattr("mobile.adb.subprocess.run", run)
    adb = ADB("/example/tools/adb", "phone-123", 3)
    assert adb.app_listing() == b"app catalog"
    assert calls == [(["scrcpy", "--list-apps", "--serial=phone-123"], "/example/tools/adb", 3)]
    adb.deadline = 0
    with pytest.raises(DeviceError, match="deadline"):
        adb.app_listing()
    assert len(calls) == 1
