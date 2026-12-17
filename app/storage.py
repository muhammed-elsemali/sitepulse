"""SQLite storage: the saved sites and the history of every check.

Each method opens its own short connection. SQLite connections should not
be shared between threads, and FastAPI endpoints and asyncio.to_thread both
run in worker threads, so one connection per call keeps things simple and safe.

All timestamps are UTC ISO strings like "2026-12-17T10:00:00+00:00".
They all have the same format, so comparing them as text sorts them by time.

Check status values: "up", "slow", "down" and "unknown". "unknown" means the
monitor itself had no network, so we do not know the site's state: those
checks are kept, but they never count in uptime.
"""

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

log = logging.getLogger("sitepulse.storage")

RETENTION_DAYS = 90
SECONDS_PER_DAY = 86_400
# A "slow" answer still counts as available
IS_OK = "status IN ('up', 'slow')"
# Checks with a known result. "unknown" checks are left out of uptime:
# uptime = (up + slow) / (up + slow + down)
IS_KNOWN = "status IN ('up', 'slow', 'down')"

# Delete per site, so the (site_id, checked_at) index is used instead of a full scan
DELETE_OLD_CHECKS_SQL = "DELETE FROM checks WHERE site_id = ? AND checked_at < ?"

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
    response_ms  REAL,
    error_kind   TEXT      -- dns | connect | timeout | http, NULL when the check succeeded
);

CREATE INDEX IF NOT EXISTS idx_checks_site_time ON checks (site_id, checked_at);
"""


def utc_iso(moment: datetime | None = None) -> str:
    """A UTC timestamp in the one format used everywhere in the database."""
    moment = moment or datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def uptime_percent(ok: int, total: int) -> float | None:
    """(up + slow) / (up + slow + down) * 100, or None when there were no such checks."""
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
            self._migrate(conn)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Bring an older database up to date. Each step only runs when needed,
        so it is safe on every startup and never touches existing rows."""
        columns = {row[1] for row in conn.execute("PRAGMA table_info(checks)")}
        if "error_kind" not in columns:
            conn.execute("ALTER TABLE checks ADD COLUMN error_kind TEXT")   # old rows: NULL
            log.info("Database migrated: added checks.error_kind",
                     extra={"event": "db_migration"})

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
        error_kind: str | None = None,
    ) -> bool:
        """Save one check result. Returns False if the site was deleted
        while it was being checked."""
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO checks"
                    " (site_id, checked_at, status, status_code, response_ms, error_kind)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (site_id, checked_at, status, status_code, response_ms, error_kind),
                )
            return True
        except sqlite3.IntegrityError:
            return False

    def last_states(self) -> dict[int, dict]:
        """For each site with checks: its latest check (status, status_code,
        response_ms, checked_at) plus its counts of known checks and failures
        ("unknown" checks are not counted, like in uptime).
        Used on startup so a restart does not show every site as "pending"."""
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT totals.site_id, totals.checks, totals.failures,
                       latest.status, latest.status_code, latest.response_ms, latest.checked_at,
                       latest.error_kind
                FROM (
                    SELECT site_id, SUM({IS_KNOWN}) AS checks, SUM(status = 'down') AS failures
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

    def last_check_time(self) -> str | None:
        """Time of the newest check of any site (None for an empty database)."""
        with self._connect() as conn:
            return conn.execute("SELECT MAX(checked_at) FROM checks").fetchone()[0]

    def delete_old_checks(self, days: int = RETENTION_DAYS) -> int:
        """Delete checks older than `days`, one site at a time so each DELETE
        uses the (site_id, checked_at) index. Returns how many were deleted."""
        cutoff = utc_iso(datetime.now(timezone.utc) - timedelta(days=days))
        deleted = 0
        with self._connect() as conn:
            for (site_id,) in conn.execute("SELECT id FROM sites").fetchall():
                deleted += conn.execute(DELETE_OLD_CHECKS_SQL, (site_id, cutoff)).rowcount
        return deleted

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
                  SUM(checked_at >= :c24h AND {IS_KNOWN}), SUM(checked_at >= :c24h AND {IS_OK}),
                  SUM(checked_at >= :c7d  AND {IS_KNOWN}), SUM(checked_at >= :c7d  AND {IS_OK}),
                  SUM({IS_KNOWN}),                         SUM({IS_OK})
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

    def daily_uptime(
        self, site_id: int, now: datetime, interval: float, days: int = RETENTION_DAYS
    ) -> list[dict]:
        """One entry per UTC day for the last `days` days (oldest first).

        uptime:   (up + slow) / (up + slow + down), None when there is no known check.
        checks:   every stored check of that day, "unknown" ones included.
        coverage: known checks / expected rounds (seconds of the day / interval;
                  for today only the seconds that have passed), at most 1.
        The database groups the rows by day; Python only fills in empty days."""
        now = now.astimezone(timezone.utc)
        today = now.date()
        first_day = today - timedelta(days=days - 1)
        seconds_today = (now - datetime.combine(today, time(), timezone.utc)).total_seconds()
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT substr(checked_at, 1, 10) AS day,
                       COUNT(*)                  AS total,
                       SUM({IS_KNOWN})           AS known,
                       SUM({IS_OK})              AS ok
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
            known = row["known"] if row else 0
            seconds = seconds_today if offset == days - 1 else SECONDS_PER_DAY
            expected = max(seconds / interval, 1)
            result.append({
                "date": day,
                "uptime": uptime_percent(row["ok"], known) if row else None,
                "checks": row["total"] if row else 0,
                "coverage": round(min(known / expected, 1.0), 3),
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
