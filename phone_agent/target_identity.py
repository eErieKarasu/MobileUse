"""Compare two Android observations of a focused editor without reading or writing text."""
from dataclasses import dataclass, field
from enum import StrEnum

from mobile.ui_tree import UiNode


class TargetIdentity(StrEnum):
    MATCH = "match"
    SAME_LOGICAL_TARGET = "same_logical_target"
    AMBIGUOUS = "ambiguous"
    CHANGED = "changed"


@dataclass(frozen=True)
class TargetFingerprint:
    editor: UiNode | None = field(repr=False)
    window: bytes | None = field(repr=False)
    connection: bytes | None = field(repr=False)
    rotation: int | None
    editor_count: int | None
    search_confirmed: bool


@dataclass(frozen=True)
class IdentityCheck:
    status: TargetIdentity
    issue: str | None = None


def compatible_editors(first: UiNode | None, current: UiNode | None) -> bool:
    """Ignore layout changes while rejecting an observed change of input recipient."""
    return bool(first and current and (first.package, first.class_name) == (current.package, current.class_name)
                and not (first.resource_id and current.resource_id and first.resource_id != current.resource_id))


def compare_targets(before: TargetFingerprint, after: TargetFingerprint, *, after_paste: bool) -> IdentityCheck:
    """Guard against a different recipient. Tree paths and pixel bounds only label diagnostics."""
    a, b = before.editor, after.editor
    if not b:
        return IdentityCheck(TargetIdentity.AMBIGUOUS, "editor_unavailable")
    if not (b.enabled and b.focused and b.editable is not False and b.password is False):
        return IdentityCheck(TargetIdentity.CHANGED, "input_focus_lost")
    for old, new, reason in ((before.window, after.window, "window_changed"),
                             (before.connection, after.connection, "connection_changed"),
                             (before.rotation, after.rotation, "rotation_changed")):
        if old is not None and new is not None and old != new:
            return IdentityCheck(TargetIdentity.CHANGED, reason)
    if not compatible_editors(a, b):
        return IdentityCheck(TargetIdentity.CHANGED, "receiver_changed")
    if after.editor_count and after.editor_count > 1 and (
            before.editor_count != after.editor_count or not (before.search_confirmed and after.search_confirmed)):
        return IdentityCheck(TargetIdentity.AMBIGUOUS, "ambiguous_editor")
    # Suggestions replace the search-page heading after typing. Read the focused
    # field there; the submit button is bound separately at the moment of the click.
    if not after_paste and before.search_confirmed and not after.search_confirmed:
        return IdentityCheck(TargetIdentity.AMBIGUOUS, "search_evidence_changed")
    status = TargetIdentity.MATCH if a.identity == b.identity else TargetIdentity.SAME_LOGICAL_TARGET
    return IdentityCheck(status)
