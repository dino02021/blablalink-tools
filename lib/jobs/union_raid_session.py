"""Compatibility names for the raid stages using the shared Chromium runtime."""

from .session_runtime import reuse_browser_for_operation as reuse_raid_browser
from .session_runtime import run_with_operation_browser as run_raid_request
