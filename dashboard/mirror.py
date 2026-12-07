"""Compatibility import for the remote mirror session manager."""
import sys

from remote_mirror import sessions

sys.modules[__name__] = sessions
