"""Compatibility import for app_automation.apps.browndust2.cli.semantic."""
import sys
from app_automation.apps.browndust2.cli import semantic

sys.modules[__name__] = semantic
