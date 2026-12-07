"""Compatibility import for app_automation.apps.browndust2.rules."""
import sys
from app_automation.apps.browndust2 import rules

sys.modules[__name__] = rules
