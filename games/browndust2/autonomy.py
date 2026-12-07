"""Compatibility import for app_automation.apps.browndust2.autonomy."""
import sys
from app_automation.apps.browndust2 import autonomy

sys.modules[__name__] = autonomy
