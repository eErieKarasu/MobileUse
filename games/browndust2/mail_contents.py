"""Compatibility import for app_automation.apps.browndust2.mail_contents."""
import sys
from app_automation.apps.browndust2 import mail_contents

sys.modules[__name__] = mail_contents
