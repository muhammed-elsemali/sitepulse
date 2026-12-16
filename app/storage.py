"""SQLite storage: the saved sites and the history of every check.

Each method opens its own short connection. SQLite connections should not
be shared between threads, and FastAPI endpoints and asyncio.to_thread both
run in worker threads, so one connection per call keeps things simple and safe.

All timestamps are UTC ISO strings like "2026-12-17T10:00:00+00:00".
They all have the same format, so comparing them as text sorts them by time.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

RETENTION_DAYS = 90
# A "slow" answer still counts as available
IS_OK = "status IN ('up', 'slow')"

SCHEMA = """
CREATE TABLE IF NOT EXISTS sites (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,   -- ids are never reused
    name        TEXT NOT NULL,
    url         TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checks (
    id           INTEGER PRIMARY KEY,
    site_id      INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
    checked_at   TEXT NOT NULL,
    status       TEXT NOT NULL,
    status_code  INTEGER,
    response_ms  REAL
);

CREATE INDEX IF NOT EXISTS idx_checks_site_time ON checks (site_id, checked_at);
"""


def utc_iso(moment: datetime | None = None) -> str:
    """A UTC timestamp in the one format used everywhere in the database."""
    moment = moment or datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def uptime_percent(ok: int, total: int) -> float | None:
    """(up + slow) / total * 100, or None when there were no checks."""
    if not total:
        return None
    return round(100 * ok / total, 2)


class Storage:
    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")   # stays on for this file
            conn.executescript(SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")       # needed on every connection
        try:
            with conn:                                 # commit, or roll back on error
                yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------ sites
    def add_site(self, name: str, url: str) -> tuple[int, str]:
        """Save a site. Returns (id, created_at). Raises sqlite3.IntegrityError
        if the URL is already saved."""
        created_at = utc_iso()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO sites (name, url, created_at) VALUES (?, ?, ?)",
                (name, url, created_at),
            )
            return cur.lastrowid, created_at

    def list_sites(self) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT id, name, url, created_at FROM sites ORDER BY id"
            ).fetchall()

    def delete_site(self, site_id: int) -> bool:
        """Delete a site and (through ON DELETE CASCADE) all its checks."""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM sites WHERE id = ?", (site_id,))
            return cur.rowcount > 0

    # ----------------------------------------------------------------- checks
    def record_check(
        self,
        site_id: int,
        checked_at: str,
        status: str,
        status_code: int | None,
        response_ms: float | None,
    ) -> bool:
        """Save one check result. Returns False if the site was deleted
        while it was being checked."""
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO checks (site_id, checked_at, status, status_code, response_ms)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (site_id, checked_at, status, status_code, response_ms),
                )
            return True
        except sqlite3.IntegrityError:
            return False

    def last_states(self) -> dict[int, dict]:
        """For each site with checks: its latest check (status, status_code,
        response_ms, checked_at) plus its total check and failure counts.
        Used on startup so a restart does not show every site as "pending"."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT totals.site_id, totals.checks, totals.failures,
                       latest.status, latest.status_code, latest.response_ms, latest.checked_at
                FROM (
                    SELECT site_id, COUNT(*) AS checks, SUM(status = 'down') AS failures
                    FROM checks GROUP BY site_id
                ) AS totals
                JOIN checks AS latest ON latest.id = (
                    SELECT id FROM checks
                    WHERE site_id = totals.site_id
                    ORDER BY checked_at DESC, id DESC LIMIT 1
                )
                """
            ).fetchall()
        return {row["site_id"]: dict(row) for row in rows}

    def delete_old_checks(self, days: int = RETENTION_DAYS) -> int:
        """Delete checks older than `days`. Returns how many were deleted."""
        cutoff = utc_iso(datetime.now(timezone.utc) - timedelta(days=days))
        with self._connect() as conn:
            return conn.execute("DELETE FROM checks WHERE checked_at < ?", (cutoff,)).rowcount

    # ------------------------------------------------------------- statistics
    def uptime_windows(self, site_id: int, now: datetime) -> dict[str, float | None]:
        """Uptime over the last 24 hours, 7 days and 30 days, in one query."""
        windows = {"uptime_24h": timedelta(hours=24),
                   "uptime_7d": timedelta(days=7),
                   "uptime_30d": timedelta(days=30)}
        cutoffs = {key: utc_iso(now - span) for key, span in windows.items()}
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT
                  SUM(checked_at >= :c24h),              SUM(checked_at >= :c24h AND {IS_OK}),
                  SUM(checked_at >= :c7d),               SUM(checked_at >= :c7d  AND {IS_OK}),
                  COUNT(*),                              SUM({IS_OK})
                FROM checks
                WHERE site_id = :site AND checked_at >= :c30d
                """,
                {"site": site_id, "c24h": cutoffs["uptime_24h"],
                 "c7d": cutoffs["uptime_7d"], "c30d": cutoffs["uptime_30d"]},
            ).fetchone()
        values = [v or 0 for v in row]   # SUM() of no rows is NULL
        return {
            "uptime_24h": uptime_percent(values[1], values[0]),
            "uptime_7d": uptime_percent(values[3], values[2]),
            "uptime_30d": uptime_percent(values[5], values[4]),
        }

    def daily_uptime(self, site_id: int, today: date, days: int = RETENTION_DAYS) -> list[dict]:
        """One entry per day for the last `days` days (oldest first).
        The database groups the rows by day; Python only fills in empty days."""
        first_day = today - timedelta(days=days - 1)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT substr(checked_at, 1, 10) AS day,
                       COUNT(*)                  AS total,
                       SUM({IS_OK})            AS ok
                FROM checks
                WHERE site_id = ? AND checked_at >= ?
                GROUP BY day
                """,
                (site_id, first_day.isoformat()),
            ).fetchall()
        by_day = {row["day"]: row for row in rows}
        result = []
        for offset in range(days):
            day = (first_day + timedelta(days=offset)).isoformat()
            row = by_day.get(day)
            total = row["total"] if row else 0
            result.append({
                "date": day,
                "uptime": uptime_percent(row["ok"], total) if row else None,
                "checks": total,
            })
        return result

    def recent_checks(self, site_id: int, limit: int = 60) -> list[dict]:
        """The last `limit` checks, oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT checked_at, status, response_ms FROM checks"
                " WHERE site_id = ? ORDER BY checked_at DESC, id DESC LIMIT ?",
                (site_id, limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]
