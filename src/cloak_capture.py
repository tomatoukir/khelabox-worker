#!/usr/bin/env python3
"""Back-compat shim: capture moved to browser_capture.py (Patchright
default engine, CloakBrowser optional via BROWSER_ENGINE=cloak).
Existing imports of cloak_capture keep working."""
from browser_capture import (  # noqa: F401
    MAX_SCREENSHOT_BYTES,
    browser_enabled,
    browser_engine,
    capture_product,
    cloak_enabled,
    is_1688_host,
    patchright_enabled,
)
