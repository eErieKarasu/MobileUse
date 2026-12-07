"""Identifiers used to deduplicate commands from the workspace."""
from uuid import UUID


def valid_request_id(value):
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        token = UUID(value)
    except ValueError:
        return False
    return token.version == 4 and str(token) == value
