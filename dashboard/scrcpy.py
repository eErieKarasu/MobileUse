"""Compatibility import for the remote mirror's scrcpy transport."""
import sys

from remote_mirror import scrcpy

sys.modules[__name__] = scrcpy
