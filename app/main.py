"""SitePulse API.

Endpoints:
  POST   /sites        add a website to monitor
  GET    /sites        list all websites and their current status
  DELETE /sites/{id}   stop monitoring a website
  GET    /health       health of SitePulse itself
  GET    /metrics      Prometheus metrics
"""

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, HTTPException, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field, field_validator

from . import metrics
from .checker import Site, run_checker
from .logging_setup import setup_logging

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

setup_logging(os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("sitepulse.api")

# In-memory storage: simple on purpose (the project is about deployment).
sites: dict[int, Site] = {}
_next_id = 1


def add_site(name: str, url: str) -> Site:
    global _next_id
    site = Site(id=_next_id, name=name, url=url)
    sites[site.id] = site
    _next_id += 1
    metrics.SITES_MONITORED.set(len(sites))
    return site


def load_default_sites() -> None:
    for item in filter(None, (p.strip() for p in DEFAULT_SITES.split(","))):
        name, _, url = item.partition("=")
        if name and url:
            add_site(name.strip(), url.strip())
            log.info("Default site added", extra={"event": "site_added", "site": name, "url": url})


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info(
        "SitePulse is starting",
        extra={"event": "startup", "owner": OWNER, "version": APP_VERSION},
    )
    load_default_sites()
    task = None
    if CHECKER_ENABLED:
        task = asyncio.create_task(
            run_checker(sites, CHECK_INTERVAL, CHECK_TIMEOUT, SLOW_THRESHOLD)
        )
    yield
    if task:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    log.info("SitePulse stopped", extra={"event": "shutdown"})


app = FastAPI(title="SitePulse", version=APP_VERSION, lifespan=lifespan)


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


@app.post("/sites", status_code=201)
def create_site(body: SiteIn):
    if any(s.url == body.url for s in sites.values()):
        raise HTTPException(409, "This URL is already being monitored")
    site = add_site(body.name, body.url)
    log.info("Site added", extra={"event": "site_added", "site": site.name, "url": site.url})
    return to_json(site)


@app.get("/sites")
def list_sites():
    return [to_json(s) for s in sites.values()]


@app.delete("/sites/{site_id}", status_code=204)
def delete_site(site_id: int):
    site = sites.pop(site_id, None)
    if site is None:
        raise HTTPException(404, f"Site {site_id} not found")
    metrics.forget_site(site.name)
    metrics.SITES_MONITORED.set(len(sites))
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
