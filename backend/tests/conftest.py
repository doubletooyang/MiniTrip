"""Pytest bootstrap: isolate test DB, receipts, cookies, and bricks config BEFORE any `app.*` import.

Without this, any test file sorting alphabetically before `test_api_and_mcp.py` imports `app.config`
first and binds `settings.database_path` / `settings.bricks_config_path` to the user's live data!
"""

from __future__ import annotations

import os
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
os.environ.setdefault("DATABASE_PATH", str(_TESTS_DIR / ".test_minitrip_v6.db"))
os.environ.setdefault("RECEIPTS_DIR", str(_TESTS_DIR / ".test_receipts"))
os.environ.setdefault("BRICKS_CONFIG_PATH", str(_TESTS_DIR / ".test_bricks.json"))
os.environ.setdefault("OTA_COOKIES_PATH", str(_TESTS_DIR / ".test_ota_cookies.json"))
os.environ.setdefault("SCHEDULER_ENABLED", "false")
os.environ.setdefault("BACKEND_HOST", "127.0.0.1")
os.environ.setdefault("ACCESS_TOKEN", "")
os.environ.setdefault("MCP_AUTH_TOKEN", "")
