"""Automated tests. They run in the CI pipeline with: pytest"""

import asyncio
import os

os.environ["CHECKER_ENABLED"] = "false"   # no background checks during tests

import httpx
from fastapi.testclient import TestClient

from app.checker import Site, check_site
from app.main import app

# Sends the admin token that tests/conftest.py sets
client = TestClient(app, headers={"Authorization": "Bearer " + os.environ["ADMIN_TOKEN"]})


def test_health_returns_ok():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_add_list_and_delete_site():
    created = client.post("/sites", json={"name": "Example", "url": "https://example.com"})
    assert created.status_code == 201
    site_id = created.json()["id"]

    names = [s["name"] for s in client.get("/sites").json()]
    assert "Example" in names

    assert client.delete(f"/sites/{site_id}").status_code == 204
    assert client.delete(f"/sites/{site_id}").status_code == 404


def test_rejects_invalid_url():
    response = client.post("/sites", json={"name": "Bad", "url": "not-a-url"})
    assert response.status_code == 422


def test_rejects_duplicate_url():
    client.post("/sites", json={"name": "A", "url": "https://dup.example"})
    response = client.post("/sites", json={"name": "B", "url": "https://dup.example"})
    assert response.status_code == 409


def test_metrics_endpoint():
    response = client.get("/metrics")
    assert response.status_code == 200
    assert "sitepulse_http_requests_total" in response.text


def _run_check(handler) -> Site:
    """Run one check against a fake website (no real network)."""
    async def go():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as fake:
            site = Site(id=1, name="fake", url="https://fake.test")
            return await check_site(fake, site, timeout=1, slow_threshold=1, retry_delay=0)
    return asyncio.run(go())


def test_check_marks_site_up():
    site = _run_check(lambda request: httpx.Response(200))
    assert site.status == "up"
    assert site.uptime_percent == 100.0


def test_check_marks_site_down():
    site = _run_check(lambda request: httpx.Response(503))
    assert site.status == "down"
    assert site.failures == 1
