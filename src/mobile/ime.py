"""Observe the current Android input method's search editor without reading typed text."""
import re
from enum import Enum
from typing import Literal

from mobile.adb import ADB, DeviceError, DeviceOffline, DeviceUnauthorized
from mobile.apps import PACKAGE_RE


# InputMethodManagerService dumps history and client EditorInfo before the active
# InputMethodService. Reduce only the latter's AOSP dump to non-content fields on
# the device. Hints, surrounding text, selections and privateImeOptions stay there.
_FILTER = r"""
/^Warning: Current input method client doesn.t match the last focused window\.$/s/.*/focus-mismatch/p
/^No input method service\.$/s/.*/no-service/p
/^Input method service state for .+:$/,$ {
  /^Input method service state for .+:$/s/.*/service/p
  s/^  mDecorViewVisible=(true|false) mDecorViewWasVisible=(true|false) mWindowVisible=(true|false)( .*)?$/visible \1 \3/p
  s/^  mWindowVisible=(true|false) mWindowWasVisible=(true|false)( .*)?$/visible \1 \1/p
  /^  mInputBinding=InputBinding\{.*\}$/s/.*/bound/p
  /^  mInputBinding=null$/s/.*/unbound/p
  s/^  m(InputConnection|StartedInputConnection)=null$/\1 null/p
  s/^  mStartedInputConnection=[[:alnum:]_.$]+@([[:xdigit:]]{1,16})$/StartedInputConnection active \1/p
  s/^  m(InputConnection|StartedInputConnection)=[^[:space:]]+.*$/\1 active/p
  s/^  mInputStarted=(true|false) mInputViewStarted=(true|false)( .*)?$/started \1 \2/p
  /^  mInputEditorInfo:$/s/.*/editor/p
  /^  mInputEditorInfo: null$/s/.*/no-editor/p
  s/^    inputType=0x([0-9a-fA-F]{1,8}) imeOptions=0x([0-9a-fA-F]{1,8})( .*)?$/type \1 \2/p
  /^    actionLabel=null actionId=0$/s/.*/standard-action/p
  /^    actionLabel=null actionId=3$/s/.*/search-id/p
  /^    actionLabel=(搜索|搜尋|[Ss][Ee][Aa][Rr][Cc][Hh]) actionId=(0|3|[89]|[1-9][0-9]+)$/s/.*/search-label/p
  /^    actionLabel=.* actionId=-?[0-9]+$/s/.*/custom-action/p
  s/^    packageName=([a-zA-Z0-9_.]+) .*/owner \1/p
  s/^  mShowInputRequested=(true|false)( .*)?$/end-editor \1/p
  s/^  mIsInputViewShown=(true|false)( .*)?$/shown \1/p
}
"""
_COMMAND = "dumpsys input_method | sed -nE '" + _FILTER + "'"

SearchEditorState = Literal["search", "text", "blocked"]
EditorObservationState = SearchEditorState | Literal["multiline", "unrecognized", "keyboard_hidden", "search_keyboard_unconfirmed"]

# Android InputType text variations with an explicit purpose other than search.
_OTHER_TEXT_PURPOSES = {
    0x010, 0x020, 0x030, 0x0d0,  # URI, email address, email subject, web email.
    0x060, 0x070, 0x0c0,          # Person name, postal address, phonetic name.
}


class EditorBlock(Enum):
    NO_SERVICE = "输入法服务未就绪"
    INACTIVE = "键盘、编辑器或输入连接尚未就绪"
    UNBOUND = "输入法尚未绑定应用"
    NO_EDITOR = "系统尚未报告输入框"
    NO_CONNECTION = "系统输入连接尚未建立"
    NOT_STARTED = "编辑器尚未开始接收输入"
    KEYBOARD_TRANSITION = "软键盘的可见状态尚未稳定"
    UNIDENTIFIED_CONNECTION = "软键盘已隐藏，当前输入连接无法绑定"
    INCOMPLETE = "输入法报告含有未就绪标志，但缺少核对当前编辑器所需的完整信息"
    FOCUS = "输入法客户端与焦点窗口冲突"
    OWNER = "输入接收者属于其他应用"
    PASSWORD = "当前输入框用于输入密码"
    MESSAGE = "当前输入框用于撰写消息"
    NULL_FIELD = "系统尚未声明可接收文字的输入框"
    FIELD = "输入框类型不适用于普通搜索"
    ACTION = "键盘动作不适用于普通搜索"

    @property
    def waitable(self):
        return self in {self.NO_SERVICE, self.INACTIVE, self.UNBOUND, self.NO_EDITOR, self.NO_CONNECTION,
                        self.NOT_STARTED, self.KEYBOARD_TRANSITION, self.UNIDENTIFIED_CONNECTION}


EditorSnapshot = tuple[EditorObservationState | None, EditorBlock | None, bytes | None]


_SERVICE = re.compile(
    rb"service\nvisible (?P<decor>true|false) (?P<window>true|false)\n(?P<binding>bound|unbound)\n"
    rb"InputConnection (?P<input>active|null)\n"
    rb"StartedInputConnection (?P<started_input>active(?: (?P<connection>[a-fA-F0-9]{1,16}))?|null)\n"
    rb"started (?P<started>true|false) (?P<view>true|false)\n"
    rb"(?:no-editor|editor\ntype (?P<field>[0-9a-fA-F]{1,8}) (?P<options>[0-9a-fA-F]{1,8})\n"
    rb"(?P<action>standard-action|search-id|search-label|custom-action)\nowner (?P<owner>[\w.]+))\n"
    rb"end-editor (?P<requested>true|false)\nshown (?P<shown>true|false)"
)


def search_editor_snapshot(adb: ADB, package: str, *, bind_transition=False) -> EditorSnapshot:
    """Read the editor state and its optional started-connection identity from one dump."""
    if not PACKAGE_RE.fullmatch(package):
        return None, None, None
    adb.assert_connected()
    try:
        report = adb.command("exec-out", _COMMAND)
    except (DeviceOffline, DeviceUnauthorized):
        raise
    except DeviceError:
        adb.assert_connected()
        return None, None, None
    lines = report.splitlines()
    if b"focus-mismatch" in lines:
        return "blocked", EditorBlock.FOCUS, None
    if lines == [b"no-service"]:
        return "blocked", EditorBlock.NO_SERVICE, None
    if not lines or lines[0] != b"service" or lines.count(b"service") != 1:
        return None, None, None
    inactive = {b"unbound", b"no-editor", b"shown false", b"end-editor false",
                b"visible false false", b"visible false true", b"visible true false", b"started false false",
                b"started false true", b"started true false"}
    current = _SERVICE.fullmatch(b"\n".join(lines))
    if not current:
        # A partial report with a visible contradiction cannot support visual fallback.
        if inactive.intersection(lines) or {b"InputConnection null", b"StartedInputConnection null"} <= set(lines):
            return "blocked", EditorBlock.INCOMPLETE, None
        return None, None, None
    if current["owner"] is None:
        return "blocked", EditorBlock.NO_EDITOR, None
    input_type, options = (int(value, 16) for value in current.group("field", "options"))
    if current["owner"] != package.encode("ascii"):
        return "blocked", EditorBlock.OWNER, None
    field = input_type & 0xfff
    if field in {0x081, 0x091, 0x0e1, 0x012}:  # Text, visible, web or numeric password.
        return "blocked", EditorBlock.PASSWORD, None
    if field in {0x041, 0x051}:  # Short or long message regardless of multiline flags.
        return "blocked", EditorBlock.MESSAGE, None
    variation = input_type & 0xff0
    if input_type and (input_type & 0xf != 1 or variation in _OTHER_TEXT_PURPOSES):
        return "blocked", EditorBlock.FIELD, None
    action = options & 0xff
    metadata = current["action"]
    if metadata == b"standard-action":
        supported = action in {0, 1, 2, 3, 5, 6, 7}
    elif metadata == b"search-label":
        # A localized IME action may use an application-defined ID. Do not let
        # its label contradict an explicit send, go, next or other action.
        supported = action in {0, 1, 3}
        action = 3
    else:
        supported = metadata == b"search-id" and action == 3
    if not supported:
        return "blocked", EditorBlock.ACTION, None
    if input_type == 0:  # Android TYPE_NULL exposes no ordinary text editor.
        return "blocked", EditorBlock.NULL_FIELD, None
    if current["binding"] != b"bound":
        return "blocked", EditorBlock.UNBOUND, None
    if current["started_input"] == current["input"] == b"null":
        return "blocked", EditorBlock.NO_CONNECTION, None
    if current["started"] != b"true":
        return "blocked", EditorBlock.NOT_STARTED, None
    connection = current["connection"]
    if connection:
        connection = connection.lower()
    keyboard = current.group("decor", "window", "view", "requested", "shown")
    if all(flag == b"false" for flag in keyboard):
        if not connection:
            return "blocked", EditorBlock.UNIDENTIFIED_CONNECTION, None
        return "keyboard_hidden", None, connection
    # An IME can report the input view shown while all of its window/start flags
    # are off. A bound search editor can then be checked against the actual UI;
    # this report alone cannot identify a keyboard key to press.
    ordinary = variation in {0, 0x0b0}
    multiline = bool(input_type & 0x60000)
    search_action = action == 3 and not (options & 0x40000000)
    if (keyboard == (b"false", b"false", b"false", b"false", b"true") and connection
            and current["input"] == b"active" and ordinary and not multiline and search_action):
        return "search_keyboard_unconfirmed", None, connection
    if not all(flag == b"true" for flag in keyboard):
        identity = connection if bind_transition and current["input"] == b"active" else None
        return "blocked", EditorBlock.KEYBOARD_TRANSITION, identity
    if not ordinary:  # Normal and filter have known text semantics.
        return "unrecognized", None, connection
    if multiline:
        return "multiline", None, connection
    return ("search" if search_action else "text"), None, connection


def search_editor_observation(adb: ADB, package: str) -> tuple[EditorObservationState | None, EditorBlock | None]:
    state, detail, _ = search_editor_snapshot(adb, package)
    return state, detail


def search_editor_state(adb: ADB, package: str) -> SearchEditorState | None:
    state, _ = search_editor_observation(adb, package)
    return state if state in (None, "search", "text") else "blocked"


def search_editor_active(adb: ADB, package: str) -> bool | None:
    state = search_editor_state(adb, package)
    return None if state is None else state == "search"
