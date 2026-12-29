#!/usr/bin/env python3
"""Deprecated alias: capture tests moved to test_browser_capture.py
(Patchright default engine, CloakBrowser optional). Kept so existing
commands/bookmarks still run the suite.
Run: python3 tests/test_cloak_capture.py"""
import os
import runpy

runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "test_browser_capture.py"),
               run_name="__main__")
