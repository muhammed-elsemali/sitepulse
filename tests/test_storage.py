"""Tests for the SQLite storage and the /api/status endpoint."""

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app import main
from app.storage import Storage, utc_iso

client = TestClient(main.app)


def add(name="Example", url="https://example.com") -> int:
    response = client.post("/sites", json={"name": name, "url": url})
    assert response.status_code == 201
    return response.json()["id"]


def record(storage: Storage, site_id: int, statuses: list[str], start: datetime | None = None):
    """Save one check per status, one minute apart, ending at `start`."""
    start = start or datetime.now(timezone.utc)
    for i, status in enumerate(reversed(statuses)):
        checked_at = utc_iso(start - timedelta(minutes=i))
        code = 503 if status == "down" else 200
        storage.record_check(site_id, checked_at, status, code, 100.0 + i)


def count_checks(storage: Storage, site_id: int) -> int:
    with sqlite3.connect(storage.path) as conn:
        return conn.execute("SELECT COUNT(*) FROM checks WHERE site_id = ?", (site_id,)).fetchone()[0]


# ---------------------------------------------------------------- storage
def test_site_is_still_there_after_reloading(storage):
    site_id = add()

    main.sites.clear()                                    # like a restart
    main.load_saved_sites()

    saved = client.get("/sites").json()
    assert [(s["id"], s["url"]) for s in saved] == [(site_id, "https://example.com")]
    assert [row["url"] for row in Storage(storage.path).list_sites()] == ["https://example.com"]


def test_default_sites_are_not_added_twice(storage, monkeypatch):
    monkeypatch.setattr(main, "DEFAULT_SITES", "example=https://example.com,shop=http://shop:9000/")
    main.load_default_sites()
    main.sites.clear()
    main.load_saved_sites()
    main.load_default_sites()                             # second start
    assert sorted(s.url for s in main.sites.values()) == ["http://shop:9000/", "https://example.com"]
    assert len(storage.list_sites()) == 2


def test_deleting_a_site_deletes_its_checks(storage):
    site_id = add()
    record(storage, site_id, ["up", "up", "down"])
    assert count_checks(storage, site_id) == 3

    assert client.delete(f"/sites/{site_id}").status_code == 204
    assert count_checks(storage, site_id) == 0
    assert storage.list_sites() == []


def test_checker_saves_each_check(storage):
    site_id = add()
    site = main.sites[site_id]
    site.status, site.status_code, site.response_ms = "slow", 200, 1500.0
    site.last_checked = utc_iso()

    asyncio.run(main.save_check(site))

    assert storage.recent_checks(site_id) == [
        {"checked_at": site.last_checked, "status": "slow", "response_ms": 1500.0}
    ]


def test_check_for_deleted_site_is_ignored(storage):
    assert storage.record_check(999, utc_iso(), "up", 200, 10.0) is False


def test_old_checks_are_deleted(storage):
    site_id = add()
    now = datetime.now(timezone.utc)
    storage.record_check(site_id, utc_iso(now - timedelta(days=91)), "up", 200, 10.0)
    storage.record_check(site_id, utc_iso(now - timedelta(days=1)), "up", 200, 10.0)

    assert storage.delete_old_checks(90) == 1
    assert count_checks(storage, site_id) == 1


# ------------------------------------------------------------- /api/status
def test_uptime_calculation(storage):
    site_id = add()
    record(storage, site_id, ["up", "up", "up", "slow", "down"])

    windows = storage.uptime_windows(site_id, datetime.now(timezone.utc))
    assert windows == {"uptime_24h": 80.0, "uptime_7d": 80.0, "uptime_30d": 80.0}


def test_uptime_is_null_without_checks(storage):
    site_id = add()
    windows = storage.uptime_windows(site_id, datetime.now(timezone.utc))
    assert windows == {"uptime_24h": None, "uptime_7d": None, "uptime_30d": None}


def test_uptime_windows_use_the_right_period(storage):
    site_id = add()
    now = datetime.now(timezone.utc)
    record(storage, site_id, ["up"], start=now)                          # today
    record(storage, site_id, ["down"], start=now - timedelta(days=3))    # inside 7d
    record(storage, site_id, ["down"], start=now - timedelta(days=20))   # inside 30d

    windows = storage.uptime_windows(site_id, now)
    assert windows == {"uptime_24h": 100.0, "uptime_7d": 50.0, "uptime_30d": 33.33}


def test_daily_has_90_days_oldest_first(storage):
    site_id = add()
    now = datetime.now(timezone.utc)
    noon = now.replace(hour=12, minute=0, second=0, microsecond=0)   # far from midnight
    record(storage, site_id, ["up", "slow", "down", "up"], start=noon)
    record(storage, site_id, ["down"], start=noon - timedelta(days=5))

    daily = storage.daily_uptime(site_id, now.date())

    assert len(daily) == 90
    assert daily[0]["date"] == (now.date() - timedelta(days=89)).isoformat()
    assert daily[-1]["date"] == now.date().isoformat()
    dates = [d["date"] for d in daily]
    assert dates == sorted(dates)
    assert daily[-6] == {"date": (now.date() - timedelta(days=5)).isoformat(),
                         "uptime": 0.0, "checks": 1}
    assert daily[-1] == {"date": now.date().isoformat(), "uptime": 75.0, "checks": 4}
    assert daily[-2] == {"date": (now.date() - timedelta(days=1)).isoformat(),
                         "uptime": None, "checks": 0}


def test_api_status_shape(storage):
    site_id = add()
    record(storage, site_id, ["up"] * 70)
    main.sites[site_id].status = "up"

    response = client.get("/api/status")
    assert response.status_code == 200
    body = response.json()

    assert set(body) == {"overall", "generated_at", "check_interval_seconds", "sites"}
    assert body["overall"] == "operational"
    datetime.fromisoformat(body["generated_at"])          # a valid timestamp

    site = body["sites"][0]
    assert set(site) == {
        "id", "name", "url", "status", "response_ms", "last_checked",
        "uptime_24h", "uptime_7d", "uptime_30d", "daily", "recent",
    }
    assert site["id"] == site_id and site["uptime_24h"] == 100.0
    assert len(site["daily"]) == 90
    assert set(site["daily"][0]) == {"date", "uptime", "checks"}
    assert len(site["recent"]) == 60                      # only the last 60
    assert set(site["recent"][0]) == {"checked_at", "status", "response_ms"}
    times = [c["checked_at"] for c in site["recent"]]
    assert times == sorted(times)                         # oldest first


def test_api_status_overall():
    first, second = add("A", "https://a.example"), add("B", "https://b.example")

    def overall(a, b):
        main.sites[first].status, main.sites[second].status = a, b
        return client.get("/api/status").json()["overall"]

    assert overall("up", "pending") == "operational"
    assert overall("up", "slow") == "degraded"
    assert overall("slow", "down") == "outage"


def test_api_status_with_no_sites():
    body = client.get("/api/status").json()
    assert body["overall"] == "operational" and body["sites"] == []


# ------------------------------------------------------- restore on startup
def test_last_status_is_restored_after_reload(storage):
    first, second = add("A", "https://a.example"), add("B", "https://b.example")
    record(storage, first, ["up", "down", "up", "slow"])      # last one is "slow"
    # second site has no checks yet

    main.sites.clear()                                       # like a restart
    main.load_saved_sites()

    restored = main.sites[first]
    latest = storage.recent_checks(first)[-1]
    assert restored.status == "slow"
    assert restored.status_code == 200
    assert restored.response_ms == latest["response_ms"]
    assert restored.last_checked == latest["checked_at"]
    assert (restored.checks, restored.failures) == (4, 1)
    assert restored.uptime_percent == 75.0
    assert main.sites[second].status == "pending"

    assert client.get("/api/status").json()["overall"] == "degraded"
    assert client.get("/sites").json()[0]["status"] == "slow"
