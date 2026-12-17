"""Shared test setup: every test gets its own empty SQLite database.

This file is loaded by pytest before the test files, so the environment
variables below are set before `app.main` is imported. The real database
(data/sitepulse.db) is never opened by the tests.
"""

import os
import tempfile
from pathlib import Path

import pytest

os.environ["CHECKER_ENABLED"] = "false"   # no background checks during tests
# Used only while app.main is imported; each test then gets a tmp_path database.
os.environ["SITEPULSE_DB_PATH"] = str(
    Path(tempfile.mkdtemp(prefix="sitepulse-tests-")) / "import.db"
)

from app import main  # noqa: E402
from app.storage import Storage  # noqa: E402


@pytest.fixture(autouse=True)
def storage(tmp_path, monkeypatch) -> Storage:
    """A fresh database in tmp_path, no sites in memory and the /api/status
    cache turned off (the cache tests turn it on themselves)."""
    store = Storage(str(tmp_path / "sitepulse.db"))
    monkeypatch.setattr(main, "storage", store)
    monkeypatch.setattr(main.api_cache, "seconds", 0)
    main.api_cache.clear()
    main.sites.clear()
    yield store
    main.sites.clear()
    main.api_cache.clear()
    store.close()
