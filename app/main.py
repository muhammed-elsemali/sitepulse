"""SitePulse API.

Endpoints:
  POST   /sites        add a website to monitor            (admin token needed)
  GET    /sites        list all websites and their current status
  DELETE /sites/{id}   stop monitoring a website           (admin token needed)
  GET    /health       health of SitePulse itself
  GET    /metrics      Prometheus metrics
  GET    /api/status   current status, uptime, coverage and history of every site,
                       plus the state of the monitor itself
  GET    /             landing page (HTML)
  GET    /status       public status page (HTML)
  GET    /static/...   CSS and JavaScript of the pages

Performance:
  - /api/status is computed at most once every API_CACHE_SECONDS (default 5) and
    the same answer is served to everyone meanwhile. Adding or deleting a site
    clears it. Browsers must not cache it (Cache-Control: no-store).
  - Responses of 1000 bytes or more are gzip-compressed when the client accepts it.
  - /static/* may be cached by browsers for an hour; "/" and "/status" must be
    revalidated every time (Cache-Control: no-cache), so a new version shows at once.

Security:
  - POST and DELETE /sites need "Authorization: Bearer <ADMIN_TOKEN>". Without
    ADMIN_TOKEN, write access is disabled (403).
  - A new site must resolve to public addresses only, on port 80 or 443 (no SSRF),
    unless ALLOW_PRIVATE_TARGETS=true. Redirects to internal addresses are blocked too.
  - Every response has security headers (CSP and others); HSTS when ENABLE_HSTS=true.
"""

import asyncio
import logging
import os
import sqlite3
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field, field_validator
from starlette.datastructures import MutableHeaders

from . import metrics, security
from .cache import ResponseCache
from .checker import RESUME_FACTOR, MonitorState, Site, run_checker
from .logging_setup import setup_logging
from .storage import RETENTION_DAYS, Storage, utc_iso

# ---------------------------------------------------------------------------
# Settings (all come from environment variables, with safe defaults)
# ---------------------------------------------------------------------------
APP_VERSION = os.getenv("APP_VERSION", "1.0.0")
OWNER = os.getenv("APP_OWNER", "Muhammed El Semali - 20222022635")
CHECKER_ENABLED = os.getenv("CHECKER_ENABLED", "true").lower() == "true"
CHECK_INTERVAL = float(os.getenv("CHECK_INTERVAL_SECONDS", "15"))
CHECK_TIMEOUT = float(os.getenv("CHECK_TIMEOUT_SECONDS", "5"))
SLOW_THRESHOLD = float(os.getenv("SLOW_THRESHOLD_SECONDS", "1.0"))
DEFAULT_SITES = os.getenv("DEFAULT_SITES", "")   # "name=url,name=url"
DB_PATH = os.getenv("SITEPULSE_DB_PATH", "data/sitepulse.db")
# Checked when a site cannot be reached, to tell "the site is down" from
# "the monitor has no network". An empty value turns the canary off.
CANARY_URL = os.getenv("CANARY_URL", "https://www.google.com").strip()
# After the host wakes from sleep, wait this long before the next round
RESUME_GRACE = float(os.getenv("RESUME_GRACE_SECONDS", "30"))
# How long one computed /api/status answer is reused. 0 turns the cache off.
API_CACHE_SECONDS = float(os.getenv("API_CACHE_SECONDS", "5"))
RETENTION_INTERVAL = 3600   # delete old checks once per hour
# Security settings
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "").strip()        # empty: write access disabled
ALLOW_PRIVATE_TARGETS = os.getenv("ALLOW_PRIVATE_TARGETS", "false").lower() == "true"
MAX_SITES = int(os.getenv("MAX_SITES", "20"))
ENABLE_DOCS = os.getenv("ENABLE_DOCS", "true").lower() == "true"
ENABLE_HSTS = os.getenv("ENABLE_HSTS", "false").lower() == "true"
STATIC_CACHE_CONTROL = "public, max-age=3600"
PAGE_CACHE_CONTROL = "no-cache"
API_CACHE_CONTROL = "no-store"
STATIC_DIR = Path(__file__).resolve().parent / "static"

setup_logging(os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("sitepulse.api")

# The sites and their check history are saved in SQLite (app/storage.py).
# The current status of each site is also kept in memory, in `sites`,
# because the checker and the metrics work with these Site objects.
storage = Storage(DB_PATH)
sites: dict[int, Site] = {}
monitor = MonitorState()    # updated by the checker after every round
api_cache: ResponseCache[bytes] = ResponseCache(API_CACHE_SECONDS)   # the /api/status body


def remember_site(site: Site) -> None:
    sites[site.id] = site
    metrics.SITES_MONITORED.set(len(sites))


def add_site(name: str, url: str) -> Site:
    """Save a new site in the database and start monitoring it.
    Raises sqlite3.IntegrityError if the URL is already saved."""
    site_id, created_at = storage.add_site(name, url)
    site = Site(id=site_id, name=name, url=url, created_at=created_at)
    remember_site(site)
    return site


def load_saved_sites() -> None:
    """Load the saved sites, with their last known status, so a restart
    does not show every site as "pending" until the next check."""
    last = storage.last_states()
    for row in storage.list_sites():
        site = Site(id=row["id"], name=row["name"], url=row["url"],
                    created_at=row["created_at"])
        state = last.get(site.id)
        if state:
            site.status = state["status"]
            site.status_code = state["status_code"]
            site.response_ms = state["response_ms"]
            site.last_checked = state["checked_at"]
            site.error_kind = state["error_kind"]
            site.checks = state["checks"]
            site.failures = state["failures"]
        remember_site(site)
    # Until the first round ends, the newest saved check is the last round we know of
    monitor.last_round_at = storage.last_check_time()
    log.info(f"Loaded {len(sites)} saved sites", extra={"event": "sites_loaded"})


def load_default_sites() -> None:
    """Add the DEFAULT_SITES whose URL is not saved yet. They are set by the
    admin, so they are trusted (no address check), but must be http or https."""
    for item in filter(None, (p.strip() for p in DEFAULT_SITES.split(","))):
        name, _, url = item.partition("=")
        name, url = name.strip(), url.strip()
        if not (name and url) or any(s.url == url for s in sites.values()):
            continue
        try:
            security.check_url_form(url)
        except security.UnsafeTarget:
            log.warning("Default site skipped: only http and https URLs are allowed",
                        extra={"event": "site_rejected", "site": name, "url": url})
            continue
        add_site(name, url)
        log.info("Default site added", extra={"event": "site_added", "site": name, "url": url})


async def save_check(site: Site) -> None:
    """Called by the checker after every check. The write runs in a thread
    so it never blocks the event loop."""
    await asyncio.to_thread(
        storage.record_check,
        site.id, site.last_checked, site.status, site.status_code, site.response_ms,
        site.error_kind,
    )


async def delete_old_checks_hourly() -> None:
    while True:
        try:
            deleted = await asyncio.to_thread(storage.delete_old_checks, RETENTION_DAYS)
            if deleted:
                log.info(f"Deleted {deleted} checks older than {RETENTION_DAYS} days",
                         extra={"event": "retention"})
        except Exception:
            log.exception("Could not delete old checks", extra={"event": "storage_error"})
        await asyncio.sleep(RETENTION_INTERVAL)


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info(
        "SitePulse is starting",
        extra={"event": "startup", "owner": OWNER, "version": APP_VERSION},
    )
    if not ADMIN_TOKEN:
        log.warning("ADMIN_TOKEN is not set: adding and deleting sites is disabled",
                    extra={"event": "config_warning"})
    elif len(ADMIN_TOKEN) < 16:
        log.warning("ADMIN_TOKEN is short: use at least 32 random characters",
                    extra={"event": "config_warning"})
    load_saved_sites()
    load_default_sites()
    tasks = [asyncio.create_task(delete_old_checks_hourly())]
    if CHECKER_ENABLED:
        tasks.append(asyncio.create_task(
            run_checker(sites, CHECK_INTERVAL, CHECK_TIMEOUT, SLOW_THRESHOLD, save_check,
                        canary_url=CANARY_URL or None, resume_grace=RESUME_GRACE,
                        monitor=monitor,
                        redirect_guard=None if ALLOW_PRIVATE_TARGETS else security.check_redirect)
        ))
    yield
    for task in tasks:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    storage.close()             # close the database connection of every thread
    log.info("SitePulse stopped", extra={"event": "shutdown"})


class CachedStaticFiles(StaticFiles):
    """Static files that browsers may keep for an hour."""

    def file_response(self, *args, **kwargs) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = STATIC_CACHE_CONTROL
        return response


# ---------------------------------------------------------------------------
# Security headers
# ---------------------------------------------------------------------------
# Our pages load only their own files: no inline script or style, no other site.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)
# /docs and /redoc are pages generated by FastAPI: they load Swagger UI and ReDoc
# from a CDN and start them with an inline script. Only these two pages get this
# wider policy. In production they are turned off (ENABLE_DOCS=false).
DOCS_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; img-src 'self' data: https://fastapi.tiangolo.com https://cdn.redoc.ly; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; worker-src 'self' blob:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)
DOCS_PATHS = ("/docs", "/docs/oauth2-redirect", "/redoc")


def security_headers(path: str) -> dict[str, str]:
    headers = {
        "Content-Security-Policy": DOCS_CONTENT_SECURITY_POLICY if path in DOCS_PATHS
        else CONTENT_SECURITY_POLICY,
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    }
    if ENABLE_HSTS:   # only behind HTTPS, so browsers never get stuck on a broken http site
        headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return headers


class SecurityHeadersMiddleware:
    """Adds the security headers to every HTTP response (a plain ASGI middleware,
    so it also covers static files, errors and streamed responses)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        extra: Mapping[str, str] = security_headers(scope["path"])

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in extra.items():
                    headers.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)


app = FastAPI(
    title="SitePulse", version=APP_VERSION, lifespan=lifespan,
    # ENABLE_DOCS=false turns off /docs, /redoc and /openapi.json (production)
    docs_url="/docs" if ENABLE_DOCS else None,
    redoc_url="/redoc" if ENABLE_DOCS else None,
    openapi_url="/openapi.json" if ENABLE_DOCS else None,
)
app.mount("/static", CachedStaticFiles(directory=STATIC_DIR), name="static")
# Part of Starlette, so no new dependency. Prometheus also accepts gzip for /metrics.
app.add_middleware(GZipMiddleware, minimum_size=1000)


# ---------------------------------------------------------------------------
# Middleware: measure and log every request
# ---------------------------------------------------------------------------
@app.middleware("http")
async def observe_requests(request: Request, call_next):
    start = time.perf_counter()
    try:
        response = await call_next(request)
        status = response.status_code
    except Exception:
        status = 500
        log.exception("Unhandled error", extra={"event": "request_failed"})
        response = Response("Internal Server Error", status_code=500)
    elapsed = time.perf_counter() - start

    # Use the route template (/sites/{site_id}) so metrics don't explode per id
    route = request.scope.get("route")
    path = getattr(route, "path", "unmatched")

    if path != "/metrics":
        metrics.HTTP_REQUESTS.labels(request.method, path, str(status)).inc()
        metrics.HTTP_LATENCY.labels(request.method, path).observe(elapsed)

        fields = {
            "event": "http_request",
            "method": request.method,
            "path": request.url.path,
            "status_code": status,
            "duration_ms": round(elapsed * 1000, 1),
        }
        if status >= 500:
            log.error("Request failed", extra=fields)
        elif status >= 400:
            log.warning("Client error", extra=fields)
        elif path != "/health":
            log.info("Request handled", extra=fields)
    return response


app.add_middleware(SecurityHeadersMiddleware)   # added last, so it wraps everything


# ---------------------------------------------------------------------------
# Admin token for the write endpoints
# ---------------------------------------------------------------------------
bearer = HTTPBearer(auto_error=False, description="The ADMIN_TOKEN of this server")


def require_admin(
    request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> None:
    """POST and DELETE /sites need "Authorization: Bearer <ADMIN_TOKEN>".
    Every failed attempt is logged, never with the token itself."""
    fields = {"event": "auth_failed", "method": request.method, "path": request.url.path,
              "client": request.client.host if request.client else None}
    if not ADMIN_TOKEN:
        log.warning("Write attempt while write access is disabled", extra=fields)
        raise HTTPException(403, "Write access is disabled")
    if credentials is None or not security.token_matches(credentials.credentials, ADMIN_TOKEN):
        reason = "missing token" if credentials is None else "wrong token"
        log.warning(f"Authentication failed: {reason}", extra=fields)
        raise HTTPException(401, "Invalid or missing admin token",
                            headers={"WWW-Authenticate": "Bearer"})


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
class SiteIn(BaseModel):
    name: str = Field(min_length=1, max_length=50, examples=["Google"])
    url: str = Field(examples=["https://www.google.com"])

    @field_validator("url")
    @classmethod
    def must_be_http(cls, value: str) -> str:
        value = value.strip()
        if not value.startswith(("http://", "https://")):
            raise ValueError("url must start with http:// or https://")
        return value


@app.post("/sites", status_code=201, dependencies=[Depends(require_admin)])
def create_site(body: SiteIn):
    if any(s.url == body.url for s in sites.values()):
        raise HTTPException(409, "This URL is already being monitored")
    if len(sites) >= MAX_SITES:
        raise HTTPException(409, f"The limit of {MAX_SITES} sites is reached")
    try:
        # Resolves the host name: runs in a worker thread, like every sync endpoint
        security.check_target(body.url, allow_private=ALLOW_PRIVATE_TARGETS)
    except security.UnsafeTarget as exc:
        log.warning("Site rejected", extra={"event": "site_rejected", "url": body.url,
                                            "error": str(exc)})
        raise HTTPException(400, str(exc)) from None
    try:
        site = add_site(body.name, body.url)
    except sqlite3.IntegrityError:
        raise HTTPException(409, "This URL is already being monitored") from None
    api_cache.clear()
    log.info("Site added", extra={"event": "site_added", "site": site.name, "url": site.url})
    return to_json(site)


@app.get("/sites")
def list_sites():
    return [to_json(s) for s in sites.values()]


@app.delete("/sites/{site_id}", status_code=204, dependencies=[Depends(require_admin)])
def delete_site(site_id: int):
    site = sites.pop(site_id, None)
    if site is None:
        raise HTTPException(404, f"Site {site_id} not found")
    storage.delete_site(site_id)   # its checks are deleted too (ON DELETE CASCADE)
    metrics.forget_site(site.name)
    metrics.SITES_MONITORED.set(len(sites))
    api_cache.clear()
    log.info("Site removed", extra={"event": "site_removed", "site": site.name})
    return Response(status_code=204)


@app.get("/health")
def health():
    return {
        "status": "ok",
        "version": APP_VERSION,
        "sites_monitored": len(sites),
        "checker_enabled": CHECKER_ENABLED,
    }


@app.get("/metrics")
def prometheus_metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/api/status")
def api_status():
    """Served from the cache (see build_status). The browser must not cache it:
    the page polls it, and our own cache is short enough."""
    body = api_cache.get(build_status)
    return Response(body, media_type="application/json",
                    headers={"Cache-Control": API_CACHE_CONTROL})


def build_status() -> bytes:
    """The /api/status answer, already encoded as JSON, so cached answers are not
    encoded again for each request."""
    now = datetime.now(timezone.utc)
    current = sorted(sites.values(), key=lambda s: s.id)
    result = []
    for site in current:
        result.append({
            "id": site.id,
            "name": site.name,
            "url": site.url,
            "status": site.status,
            "response_ms": site.response_ms,
            "last_checked": site.last_checked,
            **storage.uptime_windows(site.id, now),
            "daily": storage.daily_uptime(site.id, now, CHECK_INTERVAL),
            "recent": storage.recent_checks(site.id),
        })
    return JSONResponse({
        "overall": overall_status(current),
        "generated_at": utc_iso(now),
        "check_interval_seconds": int(CHECK_INTERVAL) if CHECK_INTERVAL.is_integer()
        else CHECK_INTERVAL,
        "monitor": monitor_status(now),
        "sites": result,
    }).body


@app.get("/", include_in_schema=False)
def landing_page():
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html",
                        headers={"Cache-Control": PAGE_CACHE_CONTROL})


@app.get("/status", include_in_schema=False)
def status_page():
    return FileResponse(STATIC_DIR / "status.html", media_type="text/html",
                        headers={"Cache-Control": PAGE_CACHE_CONTROL})


def monitor_status(now: datetime) -> dict:
    """The monitor is "online" if its last round with a working network ended
    less than 3 x interval ago, otherwise "offline" (asleep, stopped or no network)."""
    last = monitor.last_round_at
    online = last is not None and (
        now - datetime.fromisoformat(last) < timedelta(seconds=RESUME_FACTOR * CHECK_INTERVAL)
    )
    return {"last_round_at": last, "status": "online" if online else "offline"}


def overall_status(current: list[Site]) -> str:
    """Sites with status "unknown" are ignored. If every site is unknown,
    the overall status is "unknown" too."""
    if current and all(s.status == "unknown" for s in current):
        return "unknown"
    statuses = {s.status for s in current}
    if "down" in statuses:
        return "outage"
    if "slow" in statuses:
        return "degraded"
    return "operational"


def to_json(site: Site) -> dict:
    return {
        "id": site.id,
        "name": site.name,
        "url": site.url,
        "status": site.status,
        "status_code": site.status_code,
        "response_ms": site.response_ms,
        "uptime_percent": site.uptime_percent,
        "last_checked": site.last_checked,
        "checks": site.checks,
    }
