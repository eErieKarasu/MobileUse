"""Compatibility import for app_automation.composition."""
import sys
from app_automation import composition

sys.modules[__name__] = composition
