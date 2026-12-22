"""SQLite storage: the saved sites, the history of every check and a daily rollup.

Connections: each thread keeps one open connection (threading.local) with the
same PRAGMAs, instead of opening a new one on every call. SQLite connections
must not be used by two threads at once, and FastAPI endpoints and
asyncio.to_thread run in worker threads, so one connection per thread is safe.
close() closes them all on shutdown; a later call simply opens a new one.

All timestamps are UTC ISO strings like "2026-12-17T10:00:00+00:00".
They all have the same format, so comparing them as text sorts them by time,
and the first 10 characters are the UTC day.

Check status values: "up", "slow", "down" and "unknown". "unknown" means the
monitor itself had no network, so we do not know the site's state: those
checks are kept, but they never count in uptime.

daily_stats holds one row per site and UTC day with the number of checks of
each status. record_check updates it in the same transaction as the check, so
the two tables always agree. The status page reads its 90 daily bars, the 7 and
30 day uptime and the startup totals from it, so their cost does not grow with
the number of checks.
"""

import logging
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

log = logging.getLogger("sitepulse.storage")

RETENTION_DAYS = 90
SECONDS_PER_DAY = 86_400
STATUSES = ("up", "slow", "down", "unknown")
# A "slow" answer still counts as available
IS_OK = "status IN ('up', 'slow')"
# Checks with a known result. "unknown" checks are left out of uptime:
# uptime = (up + slow) / (up + slow + down)
IS_KNOWN = "status IN ('up', 'slow', 'down')"

# Delete per site, so the (site_id, checked_at, status) index is used instead of a full scan
DELETE_OLD_CHECKS_SQL = "DELETE FROM checks WHERE site_id = ? AND checked_at < ?"
DELETE_OLD_DAYS_SQL = "DELETE FROM daily_stats WHERE site_id = ? AND day < ?"

# Add one check to its day. Each argument is 1 for the check's status, 0 for the others.
ROLLUP_UPSERT_SQL = """
INSERT INTO daily_stats (site_id, day, up, slow, down, unknown) VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT (site_id, day) DO UPDATE SET
    up      = up      + excluded.up,
    slow    = slow    + excluded.slow,
    down    = down    + excluded.down,
    unknown = unknown + excluded.unknown
"""

# Build the whole rollup from the raw checks, in one GROUP BY (used once, by the migration)
ROLLUP_BUILD_SQL = """
INSERT INTO daily_stats (site_id, day, up, slow, down, unknown)
SELECT site_id, substr(checked_at, 1, 10),
       SUM(status = 'up'), SUM(status = 'slow'), SUM(status = 'down'), SUM(status = 'unknown')
FROM checks
GROUP BY site_id, substr(checked_at, 1, 10)
"""

OLD_INDEX = "idx_checks_site_time"   # (site_id, checked_at): replaced by the covering index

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

-- Covering index: every query on checks filters by site and time, and the
-- uptime query also needs the status, so SQLite never has to read the table rows.
CREATE INDEX IF NOT EXISTS idx_checks_site_time_status ON checks (site_id, checked_at, status);

CREATE TABLE IF NOT EXISTS daily_stats (
    site_id  INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
    day      TEXT NOT NULL,                 -- 'YYYY-MM-DD', UTC
    up       INTEGER NOT NULL DEFAULT 0,
    slow     INTEGER NOT NULL DEFAULT 0,
    down     INTEGER NOT NULL DEFAULT 0,
    unknown  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (site_id, day)
) WITHOUT ROWID;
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
        self._local = threading.local()      # this thread's connection
        self._lock = threading.Lock()
        self._open: list[sqlite3.Connection] = []
        self._generation = 0                 # raised by close(), so threads reconnect
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")   # stays on for this file
            conn.executescript(SCHEMA)
            self._migrate(conn)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Bring an older database up to date. Each step only runs when needed,
        so it is safe on every startup and never changes existing check rows."""
        columns = {row[1] for row in conn.execute("PRAGMA table_info(checks)")}
        if "error_kind" not in columns:
            conn.execute("ALTER TABLE checks ADD COLUMN error_kind TEXT")   # old rows: NULL
            log.info("Database migrated: added checks.error_kind",
                     extra={"event": "db_migration"})

        has_rollup = conn.execute("SELECT EXISTS (SELECT 1 FROM daily_stats)").fetchone()[0]
        has_checks = conn.execute("SELECT EXISTS (SELECT 1 FROM checks)").fetchone()[0]
        if has_checks and not has_rollup:
            days = conn.execute(ROLLUP_BUILD_SQL).rowcount
            log.info(f"Database migrated: built daily_stats from the checks ({days} days)",
                     extra={"event": "db_migration"})

        # The covering index starts with the same two columns, so the old index is
        # not needed by any query any more (see the EXPLAIN QUERY PLAN tests).
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
                        (OLD_INDEX,)).fetchone():
            conn.execute(f"DROP INDEX {OLD_INDEX}")
            log.info(f"Database migrated: replaced index {OLD_INDEX} "
                     "with idx_checks_site_time_status", extra={"event": "db_migration"})

    def _connection(self) -> sqlite3.Connection:
        """This thread's connection, opened on first use."""
        local = self._local
        if getattr(local, "generation", None) != self._generation:
            # check_same_thread=False only so close() may close it from the
            # shutdown thread; otherwise it is used by this thread alone.
            conn = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")       # needed on every connection
            with self._lock:
                self._open.append(conn)
                local.conn, local.generation = conn, self._generation
        return local.conn

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """One transaction on this thread's connection: commit, or roll back on error."""
        conn = self._connection()
        with conn:
            yield conn

    def close(self) -> None:
        """Close every connection (on shutdown). The object still works after
        this: the next call opens a new connection."""
        with self._lock:
            conns, self._open = self._open, []
            self._generation += 1
        for conn in conns:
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
        """Delete a site and (through ON DELETE CASCADE) its checks and daily stats."""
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
        """Save one check result and add it to its day in daily_stats, in the
        same transaction. Returns False if the site was deleted while it was
        being checked (then nothing is saved)."""
        if status not in STATUSES:
            raise ValueError(f"unknown check status {status!r}")
        counts = [int(status == s) for s in STATUSES]
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO checks"
                    " (site_id, checked_at, status, status_code, response_ms, error_kind)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (site_id, checked_at, status, status_code, response_ms, error_kind),
                )
                conn.execute(ROLLUP_UPSERT_SQL, (site_id, checked_at[:10], *counts))
            return True
        except sqlite3.IntegrityError:
            return False

    def last_states(self) -> dict[int, dict]:
        """For each site with checks: its latest check (status, status_code,
        response_ms, checked_at, error_kind) plus its number of known checks and
        failures ("unknown" checks are not counted, like in uptime).
        The totals come from daily_stats (at most ~90 rows per site); only the
        latest check is read from the checks table, through the index.
        Used on startup so a restart does not show every site as "pending"."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT sites.id AS site_id,
                       COALESCE(totals.checks, 0) AS checks,
                       COALESCE(totals.failures, 0) AS failures,
                       latest.status, latest.status_code, latest.response_ms,
                       latest.checked_at, latest.error_kind
                FROM sites
                JOIN checks AS latest ON latest.id = (
                    SELECT id FROM checks
                    WHERE site_id = sites.id
                    ORDER BY checked_at DESC, id DESC LIMIT 1
                )
                LEFT JOIN (
                    SELECT site_id, SUM(up + slow + down) AS checks, SUM(down) AS failures
                    FROM daily_stats GROUP BY site_id
                ) AS totals ON totals.site_id = sites.id
                """
            ).fetchall()
        return {row["site_id"]: dict(row) for row in rows}

    def last_check_time(self) -> str | None:
        """Time of the newest check of any site (None for an empty database).
        One index lookup per site, not a scan of all checks."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT MAX((SELECT MAX(checked_at) FROM checks WHERE site_id = sites.id))"
                " FROM sites"
            ).fetchone()[0]

    def delete_old_checks(self, days: int = RETENTION_DAYS) -> int:
        """Delete checks older than `days`, and daily_stats rows of days that
        ended before that, one site at a time so each DELETE uses an index.
        Returns how many checks were deleted."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        cutoff_time, cutoff_day = utc_iso(cutoff), cutoff.date().isoformat()
        deleted = 0
        with self._connect() as conn:
            for (site_id,) in conn.execute("SELECT id FROM sites").fetchall():
                deleted += conn.execute(DELETE_OLD_CHECKS_SQL, (site_id, cutoff_time)).rowcount
                conn.execute(DELETE_OLD_DAYS_SQL, (site_id, cutoff_day))
        return deleted

    # ------------------------------------------------------------- statistics
    def uptime_windows(self, site_id: int, now: datetime) -> dict[str, float | None]:
        """Uptime of one site:

        uptime_24h  exact, from the raw checks of the last 24 hours (a rolling window).
        uptime_7d   from daily_stats: the last 7 UTC days, today included.
        uptime_30d  from daily_stats: the last 30 UTC days, today included.

        So the 7 and 30 day values cover whole UTC days: "7d" is today so far plus
        the 6 days before it. This keeps the cost at a few rows per site."""
        now = now.astimezone(timezone.utc)
        today = now.date()
        with self._connect() as conn:
            known_24h, ok_24h = conn.execute(
                f"SELECT SUM({IS_KNOWN}), SUM({IS_OK}) FROM checks"
                " WHERE site_id = ? AND checked_at >= ?",
                (site_id, utc_iso(now - timedelta(hours=24))),
            ).fetchone()
            known_7d, ok_7d, known_30d, ok_30d = conn.execute(
                """
                SELECT SUM(CASE WHEN day >= :d7 THEN up + slow + down END),
                       SUM(CASE WHEN day >= :d7 THEN up + slow END),
                       SUM(up + slow + down),
                       SUM(up + slow)
                FROM daily_stats
                WHERE site_id = :site AND day >= :d30
                """,
                {"site": site_id, "d7": (today - timedelta(days=6)).isoformat(),
                 "d30": (today - timedelta(days=29)).isoformat()},
            ).fetchone()
        return {   # SUM() of no rows is NULL
            "uptime_24h": uptime_percent(ok_24h or 0, known_24h or 0),
            "uptime_7d": uptime_percent(ok_7d or 0, known_7d or 0),
            "uptime_30d": uptime_percent(ok_30d or 0, known_30d or 0),
        }

    def daily_uptime(
        self, site_id: int, now: datetime, interval: float, days: int = RETENTION_DAYS
    ) -> list[dict]:
        """One entry per UTC day for the last `days` days (oldest first),
        read only from daily_stats (at most `days` rows).

        uptime:   (up + slow) / (up + slow + down), None when there is no known check.
        checks:   every stored check of that day, "unknown" ones included.
        coverage: known checks / expected rounds (seconds of the day / interval;
                  for today only the seconds that have passed), at most 1."""
        now = now.astimezone(timezone.utc)
        today = now.date()
        first_day = today - timedelta(days=days - 1)
        seconds_today = (now - datetime.combine(today, time(), timezone.utc)).total_seconds()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT day, up, slow, down, unknown FROM daily_stats"
                " WHERE site_id = ? AND day >= ?",
                (site_id, first_day.isoformat()),
            ).fetchall()
        by_day = {row["day"]: row for row in rows}
        result = []
        for offset in range(days):
            day = (first_day + timedelta(days=offset)).isoformat()
            row = by_day.get(day)
            ok = row["up"] + row["slow"] if row else 0
            known = ok + row["down"] if row else 0
            seconds = seconds_today if offset == days - 1 else SECONDS_PER_DAY
            expected = max(seconds / interval, 1)
            result.append({
                "date": day,
                "uptime": uptime_percent(ok, known) if row else None,
                "checks": known + row["unknown"] if row else 0,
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
