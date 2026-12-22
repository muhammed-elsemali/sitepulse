"""The background checker: visits every site and records the result.

How one check works (it never blames a site for our own network problems):
  1. Visit the site. If it fails, wait 2 seconds and try once more.
  2. If it still fails because the site answered 4xx/5xx, the site is "down".
  3. If it failed before any answer (dns, connect, timeout), check the canary
     URL (at most once per round, shared by all sites). If the canary also
     fails, the monitor has no network: the result is "unknown", not "down".

How the loop works:
  - Rounds run on a fixed clock (start + interval), so slow checks do not
    stretch the interval.
  - If much more time passed than planned (the host was asleep), wait a grace
    period before the next round, so the network can come back first.
"""

import asyncio
import logging
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx

from . import metrics

log = logging.getLogger("sitepulse.checker")

RETRY_DELAY = 2.0                # seconds between the first try and the retry
RESUME_FACTOR = 3                # a pause longer than 3 x interval means the host slept
# Errors where we never got an answer from the site: maybe it is our network
NETWORK_ERRORS = {"dns", "connect", "timeout"}

Sleep = Callable[[float], Awaitable[None]]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Site:
    id: int
    name: str
    url: str
    status: str = "pending"          # pending | up | slow | down | unknown
    status_code: int | None = None
    response_ms: float | None = None
    last_checked: str | None = None
    error_kind: str | None = None    # dns | connect | timeout | http, None if it worked
    checks: int = 0                  # checks with a known result ("unknown" not counted)
    failures: int = 0
    created_at: str = field(default_factory=utc_now_iso)

    @property
    def uptime_percent(self) -> float | None:
        if self.checks == 0:
            return None
        return round(100 * (self.checks - self.failures) / self.checks, 2)


@dataclass
class MonitorState:
    """Shared with the API: when did the last round with a working network end?"""
    last_round_at: str | None = None


@dataclass
class Attempt:
    """The result of one HTTP request."""
    status_code: int | None
    elapsed: float                   # seconds
    error: str | None = None         # text for the logs
    error_kind: str | None = None    # None means success


def classify_error(exc: BaseException) -> str:
    """Map an httpx error to "dns", "connect" or "timeout".

    A DNS failure is an httpx.ConnectError whose cause chain contains a
    socket.gaierror (httpx.ConnectError <- httpcore.ConnectError <- gaierror).
    """
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    cause: BaseException | None = exc
    for _ in range(10):              # the chain is short; the limit avoids any loop
        if cause is None:
            break
        if isinstance(cause, socket.gaierror):
            return "dns"
        cause = cause.__cause__ or cause.__context__
    return "connect"


class BlockedRedirect(httpx.HTTPError):
    """A site redirected the checker to an address it may not visit."""


def redirect_hook(guard: Callable[[str], None]):
    """An httpx response hook that runs `guard(url)` on every redirect target
    before the client follows it. If the guard raises, the check fails with
    BlockedRedirect, so a public site cannot send the checker to an internal
    address (SSRF through a redirect)."""
    async def hook(response: httpx.Response) -> None:
        if response.has_redirect_location:
            target = str(response.request.url.join(response.headers["location"]))
            try:
                await asyncio.to_thread(guard, target)   # it may resolve a host name
            except ValueError as exc:
                raise BlockedRedirect(str(exc)) from None
    return hook


async def attempt(client: httpx.AsyncClient, url: str, timeout: float) -> Attempt:
    """Visit a URL once. Never raises for network problems."""
    start = time.perf_counter()
    try:
        response = await client.get(url, timeout=timeout, follow_redirects=True)
    except httpx.TimeoutException:
        return Attempt(None, time.perf_counter() - start, f"timeout after {timeout}s", "timeout")
    except httpx.TransportError as exc:
        return Attempt(None, time.perf_counter() - start,
                       f"{type(exc).__name__}: {exc}", classify_error(exc))
    except httpx.HTTPError as exc:   # e.g. too many redirects: the site answered badly
        return Attempt(None, time.perf_counter() - start, f"{type(exc).__name__}: {exc}", "http")
    elapsed = time.perf_counter() - start
    if response.status_code >= 400:
        return Attempt(response.status_code, elapsed, f"HTTP {response.status_code}", "http")
    return Attempt(response.status_code, elapsed)


class Canary:
    """Answers "does the monitor itself have network?" at most once per round.

    All sites of one round share the same answer: the first site that needs it
    starts the request, the others wait for the same result.
    """

    def __init__(self, client: httpx.AsyncClient, url: str | None, timeout: float):
        self.client, self.url, self.timeout = client, url, timeout
        self.calls = 0
        self._task: asyncio.Future[bool] | None = None

    @property
    def failed(self) -> bool:
        """True if the canary was checked this round and could not be reached."""
        return self._task is not None and self._task.done() and not self._task.result()

    async def reachable(self) -> bool:
        if not self.url:                  # canary disabled: trust the site results
            return True
        if self._task is None:
            self._task = asyncio.ensure_future(self._check())
        return await self._task

    async def _check(self) -> bool:
        self.calls += 1
        result = await attempt(self.client, self.url, self.timeout)
        # Any HTTP answer, even 4xx/5xx, proves that our network works
        online = result.error_kind not in NETWORK_ERRORS
        if not online:
            log.warning("Monitor has no network", extra={
                "event": "monitor_offline", "canary": self.url,
                "error": result.error, "error_kind": result.error_kind,
            })
        return online


async def check_site(
    client: httpx.AsyncClient,
    site: Site,
    timeout: float,
    slow_threshold: float,
    canary: Canary | None = None,
    retry_delay: float = RETRY_DELAY,
    sleep: Sleep = asyncio.sleep,
) -> Site:
    """Check one site (with one retry and the canary rule) and update its
    status, metrics and logs."""
    result = await attempt(client, site.url, timeout)
    if result.error_kind is not None:
        log.info("Check failed, trying again", extra={
            "event": "check_retry", "site": site.name,
            "error": result.error, "error_kind": result.error_kind,
        })
        await sleep(retry_delay)
        result = await attempt(client, site.url, timeout)

    if result.error_kind is None:
        status = "slow" if result.elapsed > slow_threshold else "up"
    elif (result.error_kind in NETWORK_ERRORS and canary is not None
          and not await canary.reachable()):
        status = "unknown"                 # it is us, not the site
    else:
        status = "down"

    # Update the stored site
    site.status = status
    site.status_code = result.status_code
    site.response_ms = round(result.elapsed * 1000, 1)
    site.last_checked = utc_now_iso()
    site.error_kind = result.error_kind
    if status != "unknown":                # unknown never counts in uptime
        site.checks += 1
        if status == "down":
            site.failures += 1

    # Update metrics. "unknown" keeps the last known SITE_UP value.
    metrics.SITE_CHECKS.labels(site.name, status).inc()
    if status != "unknown":
        metrics.SITE_UP.labels(site.name).set(0 if status == "down" else 1)
        metrics.SITE_RESPONSE_SECONDS.labels(site.name).set(result.elapsed)

    # Write a log line with the right level
    fields = {
        "event": "site_check",
        "site": site.name,
        "url": site.url,
        "status_code": result.status_code,
        "duration_ms": site.response_ms,
    }
    errors = {"error": result.error, "error_kind": result.error_kind}
    if status == "up":
        log.info("Site is up", extra=fields)
    elif status == "slow":
        log.warning("Site is slow", extra=fields)
    elif status == "unknown":
        log.warning("Site status unknown, the monitor has no network", extra={**fields, **errors})
    else:
        log.error("Site is down", extra={**fields, **errors})
    return site


async def run_checker(
    sites: dict[int, Site],
    interval: float,
    timeout: float,
    slow_threshold: float,
    on_check: Callable[[Site], Awaitable[None]] | None = None,
    *,
    canary_url: str | None = None,
    resume_grace: float = 30.0,
    retry_delay: float = RETRY_DELAY,
    monitor: MonitorState | None = None,
    client: httpx.AsyncClient | None = None,
    redirect_guard: Callable[[str], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
    sleep: Sleep = asyncio.sleep,
    max_rounds: int | None = None,
) -> None:
    """Loop forever (or `max_rounds` times, for tests): check all sites, then
    sleep until the next round on a fixed clock.

    `on_check` (optional) is called after every check, e.g. to save the result.
    If it fails, the error is logged and the loop keeps running.
    `redirect_guard` (optional) checks every redirect target before it is followed.
    `clock`, `wall_clock`, `sleep` and `client` can be replaced in tests.
    """
    monitor = monitor if monitor is not None else MonitorState()

    async def check_and_record(http: httpx.AsyncClient, site: Site, canary: Canary) -> None:
        await check_site(http, site, timeout, slow_threshold, canary, retry_delay, sleep)
        if on_check is None:
            return
        try:
            await on_check(site)
        except Exception:
            log.exception(
                "Could not save check result", extra={"event": "storage_error", "site": site.name}
            )

    async def loop(http: httpx.AsyncClient) -> None:
        rounds = 0
        next_run = clock()
        last_start: float | None = None
        while True:
            start = clock()
            if last_start is not None:
                log.debug(f"Round interval {start - last_start:.2f}s", extra={
                    "event": "round_interval", "seconds": round(start - last_start, 2)})
            last_start = start

            canary = Canary(http, canary_url, timeout)
            current = list(sites.values())
            if current:   # each site retries on its own, without blocking the others
                await asyncio.gather(*(check_and_record(http, s, canary) for s in current))
            if not canary.failed:          # a round without network does not count
                monitor.last_round_at = utc_now_iso()
            rounds += 1
            if max_rounds is not None and rounds >= max_rounds:
                return

            # Fixed clock: sleep only for the time that is left in this interval
            next_run += interval
            delay = next_run - clock()
            if delay < 0:                  # the round took too long: start again from now
                next_run, delay = clock(), 0.0
            before_mono, before_wall = clock(), wall_clock()
            await sleep(delay)
            # The monotonic clock may stop while the host sleeps; the wall clock
            # does not. Use whichever saw the longer pause.
            paused = max(clock() - before_mono, wall_clock() - before_wall)
            if paused > RESUME_FACTOR * interval:
                log.warning(f"Monitor resumed after {round(paused)} seconds", extra={
                    "event": "monitor_resumed", "seconds": round(paused),
                    "grace_seconds": resume_grace,
                })
                await sleep(resume_grace)  # let Wi-Fi and DNS come back first
                next_run = clock()

    log.info("Checker started", extra={"event": "checker_started", "canary": canary_url})
    if client is not None:
        await loop(client)
        return
    hooks = {"response": [redirect_hook(redirect_guard)]} if redirect_guard else {}
    async with httpx.AsyncClient(headers={"User-Agent": "SitePulse/1.0"}, event_hooks=hooks) as http:
        await loop(http)
