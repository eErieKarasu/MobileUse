"""Compatibility import for app_automation.apps.browndust2.batch_stages."""
import sys
from app_automation.apps.browndust2 import batch_stages

sys.modules[__name__] = batch_stages
