"""Compatibility import for app_automation.config."""
import sys
from app_automation import config

sys.modules[__name__] = config
