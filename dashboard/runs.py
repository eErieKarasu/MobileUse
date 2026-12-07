"""Compatibility import for app_automation.runs."""
import sys
from app_automation import runs

sys.modules[__name__] = runs
