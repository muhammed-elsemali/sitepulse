"""Shared test setup: every test gets its own empty SQLite database.

This file is loaded by pytest before the test files, so the environment
variables below are set before `app.main` is imported. The real database
(data/sitepulse.db) is never opened by the tests.
"""

import ipaddress
import os
import socket
import tempfile
from pathlib import Path

import pytest

os.environ["CHECKER_ENABLED"] = "false"   # no background checks during tests
os.environ["ADMIN_TOKEN"] = "test-admin-token"     # the test clients send it
os.environ.pop("ALLOW_PRIVATE_TARGETS", None)       # the strict default
# Used only while app.main is imported; each test then gets a tmp_path database.
os.environ["SITEPULSE_DB_PATH"] = str(
    Path(tempfile.mkdtemp(prefix="sitepulse-tests-")) / "import.db"
)

from app import main, security  # noqa: E402
from app.storage import Storage  # noqa: E402

# Fake DNS, so no test uses the real network. Unknown names get a public address.
PUBLIC_ADDRESS = "93.184.215.14"
FAKE_DNS = {
    "localhost": ["127.0.0.1", "::1"],
    "intranet.example": ["10.1.2.3"],
    "metadata.example": ["169.254.169.254"],
    "half-private.example": [PUBLIC_ADDRESS, "192.168.0.7"],
    "ipv6-only.example": ["2606:4700::6810:84e5"],
    "demo-shop": ["172.18.0.3"],
}


def fake_resolve(host: str, port: int) -> list[str]:
    try:
        return [str(ipaddress.ip_address(host))]        # an IP address stays itself
    except ValueError:
        pass
    if host.endswith(".invalid"):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
    return FAKE_DNS.get(host, [PUBLIC_ADDRESS])


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    monkeypatch.setattr(security, "resolve_addresses", fake_resolve)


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
