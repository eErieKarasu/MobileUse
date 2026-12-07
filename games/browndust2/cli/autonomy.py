"""Compatibility import for app_automation.apps.browndust2.cli.autonomy."""
import sys
from app_automation.apps.browndust2.cli import autonomy

sys.modules[__name__] = autonomy
