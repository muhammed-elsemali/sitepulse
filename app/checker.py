"""The background checker: visits every site and records the result."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx

from . import metrics

log = logging.getLogger("sitepulse.checker")


@dataclass
class Site:
    id: int
    name: str
    url: str
    status: str = "pending"          # pending | up | slow | down
    status_code: int | None = None
    response_ms: float | None = None
    last_checked: str | None = None
    checks: int = 0
    failures: int = 0
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )

    @property
    def uptime_percent(self) -> float | None:
        if self.checks == 0:
            return None
        return round(100 * (self.checks - self.failures) / self.checks, 2)


async def check_site(
    client: httpx.AsyncClient, site: Site, timeout: float, slow_threshold: float
) -> Site:
    """Visit one site once and update its status, metrics and logs."""
    start = time.perf_counter()
    status_code = None
    error = None
    try:
        response = await client.get(site.url, timeout=timeout, follow_redirects=True)
        status_code = response.status_code
    except httpx.TimeoutException:
        error = f"timeout after {timeout}s"
    except httpx.HTTPError as exc:
        error = f"{type(exc).__name__}: {exc}"
    elapsed = time.perf_counter() - start

    if error is None and status_code is not None and status_code < 400:
        result = "slow" if elapsed > slow_threshold else "up"
    else:
        result = "down"

    # Update the stored site
    site.status = result
    site.status_code = status_code
    site.response_ms = round(elapsed * 1000, 1)
    site.last_checked = datetime.now(timezone.utc).isoformat(timespec="seconds")
    site.checks += 1
    if result == "down":
        site.failures += 1

    # Update metrics
    metrics.SITE_UP.labels(site.name).set(0 if result == "down" else 1)
    metrics.SITE_RESPONSE_SECONDS.labels(site.name).set(elapsed)
    metrics.SITE_CHECKS.labels(site.name, result).inc()

    # Write a log line with the right level
    fields = {
        "event": "site_check",
        "site": site.name,
        "url": site.url,
        "status_code": status_code,
        "duration_ms": site.response_ms,
    }
    if result == "up":
        log.info("Site is up", extra=fields)
    elif result == "slow":
        log.warning("Site is slow", extra=fields)
    else:
        log.error("Site is down", extra={**fields, "error": error or f"HTTP {status_code}"})
    return site


async def run_checker(
    sites: dict[int, Site],
    interval: float,
    timeout: float,
    slow_threshold: float,
    on_check: Callable[[Site], Awaitable[None]] | None = None,
) -> None:
    """Loop forever: check all sites, then wait `interval` seconds.

    `on_check` (optional) is called after every check, e.g. to save the result.
    If it fails, the error is logged and the loop keeps running.
    """

    async def check_and_record(client: httpx.AsyncClient, site: Site) -> None:
        await check_site(client, site, timeout, slow_threshold)
        if on_check is None:
            return
        try:
            await on_check(site)
        except Exception:
            log.exception(
                "Could not save check result", extra={"event": "storage_error", "site": site.name}
            )

    log.info("Checker started", extra={"event": "checker_started"})
    async with httpx.AsyncClient(headers={"User-Agent": "SitePulse/1.0"}) as client:
        while True:
            current = list(sites.values())
            if current:
                await asyncio.gather(*(check_and_record(client, s) for s in current))
            await asyncio.sleep(interval)
