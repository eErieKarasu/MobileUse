"""Legacy import for the AI phone service and its configurable runtime dependencies."""
import sys

from phone_agent import service

sys.modules[__name__] = service
