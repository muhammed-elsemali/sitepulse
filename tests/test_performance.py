"""Tests for the performance work: daily rollup, indexes, connections,
the /api/status cache, gzip and Cache-Control headers."""

import os
import random
import sqlite3
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import main
from app.cache import ResponseCache
from app.storage import Storage, utc_iso

# Sends the admin token that tests/conftest.py sets
client = TestClient(main.app, headers={"Authorization": "Bearer " + os.environ["ADMIN_TOKEN"]})

STATUS_COLUMNS = ("up", "slow", "down", "unknown")


def add(name="Example", url="https://example.com") -> int:
    response = client.post("/sites", json={"name": name, "url": url})
    assert response.status_code == 201
    return response.json()["id"]


def rollup(path) -> dict[tuple[int, str], tuple[int, int, int, int]]:
    with sqlite3.connect(path) as conn:
        rows = conn.execute("SELECT site_id, day, up, slow, down, unknown FROM daily_stats")
        return {(r[0], r[1]): tuple(r[2:]) for r in rows}


def raw_counts(path) -> dict[tuple[int, str], tuple[int, int, int, int]]:
    """The same numbers, counted in Python from the raw checks."""
    with sqlite3.connect(path) as conn:
        rows = conn.execute("SELECT site_id, checked_at, status FROM checks").fetchall()
    counts: dict[tuple[int, str], Counter] = {}
    for site_id, checked_at, status in rows:
        counts.setdefault((site_id, checked_at[:10]), Counter())[status] += 1
    return {key: tuple(c[s] for s in STATUS_COLUMNS) for key, c in counts.items()}


# --------------------------------------------------------------- daily rollup
def test_record_check_updates_daily_stats(storage):
    site_id = add()
    day = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
    for minute, status in enumerate(["up", "up", "slow", "down", "unknown", "unknown", "unknown"]):
        storage.record_check(site_id, utc_iso(day + timedelta(minutes=minute)), status, None, 1.0)
    storage.record_check(site_id, utc_iso(day + timedelta(days=1)), "down", 503, 1.0, "http")

    assert rollup(storage.path) == {
        (site_id, "2026-12-15"): (2, 1, 1, 3),
        (site_id, "2026-12-16"): (0, 0, 1, 0),
    }
    assert rollup(storage.path) == raw_counts(storage.path)


def test_check_and_rollup_are_saved_together_or_not_at_all(storage):
    assert storage.record_check(999, utc_iso(), "up", 200, 1.0) is False   # no such site
    assert rollup(storage.path) == {}
    with pytest.raises(ValueError):
        storage.record_check(add(), utc_iso(), "pending", None, None)
    assert raw_counts(storage.path) == {} and rollup(storage.path) == {}


def test_deleting_a_site_deletes_its_daily_stats(storage):
    site_id = add()
    storage.record_check(site_id, utc_iso(), "up", 200, 1.0)
    assert client.delete(f"/sites/{site_id}").status_code == 204
    assert rollup(storage.path) == {}


def test_retention_also_deletes_old_daily_stats(storage):
    site_id = add()
    now = datetime.now(timezone.utc)
    storage.record_check(site_id, utc_iso(now - timedelta(days=95)), "up", 200, 1.0)
    storage.record_check(site_id, utc_iso(now - timedelta(days=1)), "up", 200, 1.0)

    assert storage.delete_old_checks(90) == 1
    assert list(rollup(storage.path)) == [(site_id, (now - timedelta(days=1)).date().isoformat())]


OLD_SCHEMA = """
CREATE TABLE sites (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                    url TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL);
CREATE TABLE checks (id INTEGER PRIMARY KEY,
                     site_id INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
                     checked_at TEXT NOT NULL, status TEXT NOT NULL,
                     status_code INTEGER, response_ms REAL, error_kind TEXT);
CREATE INDEX idx_checks_site_time ON checks (site_id, checked_at);
INSERT INTO sites VALUES (1, 'a', 'https://a.example', '2026-09-01T00:00:00+00:00');
INSERT INTO sites VALUES (2, 'b', 'https://b.example', '2026-09-01T00:00:00+00:00');
"""


def make_old_database(path, now: datetime) -> None:
    """A database from before daily_stats: 40 days of random checks for 2 sites."""
    rng = random.Random(8)
    rows = []
    for n in range(6000):
        site_id = 1 + n % 2
        checked_at = utc_iso(now - timedelta(minutes=10 * (n // 2)))
        status = rng.choices(STATUS_COLUMNS, weights=[90, 4, 4, 2])[0]
        rows.append((site_id, checked_at, status))
    with sqlite3.connect(path) as conn:
        conn.executescript(OLD_SCHEMA)
        conn.executemany(
            "INSERT INTO checks (site_id, checked_at, status) VALUES (?, ?, ?)", rows)


def index_names(path) -> set[str]:
    with sqlite3.connect(path) as conn:
        return {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'checks'")}


def test_rollup_migration_matches_the_raw_checks(tmp_path):
    path = tmp_path / "old.db"
    now = datetime.now(timezone.utc)
    make_old_database(path, now)
    assert "idx_checks_site_time" in index_names(path)

    store = Storage(str(path))                 # first start: builds daily_stats
    built = rollup(path)
    assert built == raw_counts(path)
    assert len(built) == 2 * len({k[1] for k in built})   # every day of both sites

    Storage(str(path)).close()                 # a second start does not add it again
    assert rollup(path) == built

    # Same numbers as counting the raw checks directly
    with sqlite3.connect(path) as conn:
        totals = dict(conn.execute(
            "SELECT site_id, SUM(status IN ('up','slow','down')) FROM checks GROUP BY site_id"))
        failures = dict(conn.execute(
            "SELECT site_id, SUM(status = 'down') FROM checks GROUP BY site_id"))
    states = store.last_states()
    assert {k: v["checks"] for k, v in states.items()} == totals
    assert {k: v["failures"] for k, v in states.items()} == failures

    day = store.daily_uptime(1, now, interval=600)[-3]
    up, slow, down, unknown = built[(1, day["date"])]
    assert day["checks"] == up + slow + down + unknown
    assert day["uptime"] == round(100 * (up + slow) / (up + slow + down), 2)

    # The covering index replaced the old one
    assert index_names(path) == {"idx_checks_site_time_status"}

    # New checks keep counting on top of the migrated numbers
    store.record_check(1, utc_iso(now), "down", None, 1.0, "dns")
    assert rollup(path)[(1, now.date().isoformat())][2] == built[(1, now.date().isoformat())][2] + 1
    store.close()


def test_uptime_7d_and_30d_count_whole_utc_days(storage):
    """24h is a rolling window from the raw checks; 7d and 30d are the last
    7 and 30 UTC days (today included) from daily_stats."""
    site_id = add()
    now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    storage.record_check(site_id, utc_iso(now), "up", 200, 1.0)
    # 6 days 23 hours ago: inside a rolling 7 x 24 h, but on the 8th UTC day back
    storage.record_check(site_id, utc_iso(now - timedelta(days=6, hours=23)), "down", 503, 1.0)
    # 6 days ago: on the 7th UTC day back, so it counts in 7d
    storage.record_check(site_id, utc_iso(now - timedelta(days=6)), "slow", 200, 1.0)
    # 25 hours ago: not in 24h, but in 7d and 30d
    storage.record_check(site_id, utc_iso(now - timedelta(hours=25)), "down", 503, 1.0)

    assert storage.uptime_windows(site_id, now) == {
        "uptime_24h": 100.0,   # only the check of today
        "uptime_7d": 66.67,    # up, slow, down (25 h ago)
        "uptime_30d": 50.0,    # all four
    }


# -------------------------------------------------------- indexes and plans
def test_no_storage_query_scans_the_checks_table(storage):
    """Run every read and the retention delete, and check the plan of each SQL
    statement they send: the checks table is always searched through the
    covering index, never scanned."""
    site_id = add()
    now = datetime.now(timezone.utc)
    storage.record_check(site_id, utc_iso(now), "up", 200, 1.0)

    statements: list[str] = []
    conn = storage._connection()               # this thread's connection
    conn.set_trace_callback(statements.append)
    storage.uptime_windows(site_id, now)
    storage.daily_uptime(site_id, now, 10)
    storage.recent_checks(site_id)
    storage.last_states()
    storage.last_check_time()
    storage.delete_old_checks()
    conn.set_trace_callback(None)

    queries = [s for s in statements if s.lstrip().upper().startswith(("SELECT", "DELETE"))]
    assert len(queries) >= 7
    for sql in queries:
        plan = " | ".join(r[-1] for r in conn.execute("EXPLAIN QUERY PLAN " + sql))
        assert "SCAN checks" not in plan, (sql, plan)
        assert "idx_checks_site_time " not in plan + " "    # the old index is gone
        if "FROM checks" in sql:
            assert "idx_checks_site_time_status" in plan, (sql, plan)


# --------------------------------------------------------------- connections
def test_one_connection_per_thread(storage):
    first = storage._connection()
    assert storage._connection() is first                  # reused in this thread
    assert first.execute("PRAGMA foreign_keys").fetchone()[0] == 1

    other = []
    thread = threading.Thread(target=lambda: other.append(storage._connection()))
    thread.start()
    thread.join()
    assert other[0] is not first
    assert other[0].execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_close_closes_every_connection_and_storage_still_works(storage):
    site_id = add()
    first = storage._connection()
    storage.close()
    with pytest.raises(sqlite3.ProgrammingError):
        first.execute("SELECT 1")                          # really closed
    assert storage.record_check(site_id, utc_iso(), "up", 200, 1.0) is True   # reopens
    assert storage._connection() is not first


# ------------------------------------------------------------- response cache
def test_cache_reuses_the_value_until_it_expires():
    now = [100.0]
    cache = ResponseCache(5, clock=lambda: now[0])
    values = iter(range(10))
    assert cache.get(lambda: next(values)) == 0
    now[0] += 4.9
    assert cache.get(lambda: next(values)) == 0
    now[0] += 0.2
    assert cache.get(lambda: next(values)) == 1
    cache.clear()
    assert cache.get(lambda: next(values)) == 2
    assert cache.computed == 3


def test_cache_with_zero_seconds_is_off():
    cache = ResponseCache(0)
    values = iter(range(10))
    assert [cache.get(lambda: next(values)) for _ in range(3)] == [0, 1, 2]


def test_only_one_request_computes_and_the_others_wait_for_it():
    cache = ResponseCache(5)
    calls = []

    def slow_compute():
        calls.append(1)
        time.sleep(0.2)
        return b"result"

    start = threading.Barrier(20)
    results = []

    def request():
        start.wait()
        results.append(cache.get(slow_compute))

    threads = [threading.Thread(target=request) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1
    assert results == [b"result"] * 20


def without_time(body: dict) -> dict:
    return {k: v for k, v in body.items() if k != "generated_at"}


def test_api_status_is_the_same_with_and_without_cache(storage, monkeypatch):
    site_id = add()
    for minute in range(30):
        storage.record_check(site_id, utc_iso(datetime.now(timezone.utc)
                                              - timedelta(minutes=minute)), "up", 200, 50.0)

    uncached = client.get("/api/status").json()
    monkeypatch.setattr(main.api_cache, "seconds", 60)
    computed = main.api_cache.computed
    first = client.get("/api/status")
    second = client.get("/api/status")

    assert main.api_cache.computed == computed + 1        # computed once, served twice
    assert first.content == second.content
    assert without_time(first.json()) == without_time(uncached)


def test_api_status_cache_is_cleared_when_sites_change(storage, monkeypatch):
    monkeypatch.setattr(main.api_cache, "seconds", 60)
    add("A", "https://a.example")
    assert [s["name"] for s in client.get("/api/status").json()["sites"]] == ["A"]

    second = add("B", "https://b.example")
    assert [s["name"] for s in client.get("/api/status").json()["sites"]] == ["A", "B"]

    assert client.delete(f"/sites/{second}").status_code == 204
    assert [s["name"] for s in client.get("/api/status").json()["sites"]] == ["A"]


# ------------------------------------------------ compression and cache headers
def test_landing_page_is_gzipped_when_the_client_accepts_it():
    response = client.get("/", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    assert response.headers["content-encoding"] == "gzip"
    assert "<!doctype html>" in response.text.lower()      # httpx unzipped it


def test_small_responses_are_not_gzipped():
    response = client.get("/health", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in response.headers


def test_metrics_still_work_with_gzip():
    """Prometheus asks for gzip; the metrics must still arrive complete."""
    response = client.get("/metrics", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    assert response.headers["content-encoding"] == "gzip"
    assert response.headers["content-type"].startswith("text/plain")
    assert "sitepulse_http_requests_total" in response.text


@pytest.mark.parametrize("path, expected", [
    ("/static/css/base.css", "public, max-age=3600"),
    ("/static/js/status.js", "public, max-age=3600"),
    ("/", "no-cache"),
    ("/status", "no-cache"),
    ("/api/status", "no-store"),
])
def test_cache_control_headers(path, expected):
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == expected


def test_missing_static_file_is_still_404():
    response = client.get("/static/nope.css")
    assert response.status_code == 404
    assert "public" not in response.headers.get("cache-control", "")
