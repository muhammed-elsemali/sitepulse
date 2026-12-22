"""Prometheus metrics exposed on /metrics."""

from prometheus_client import Counter, Gauge, Histogram

# --- Metrics about the SitePulse API itself ---------------------------------

HTTP_REQUESTS = Counter(
    "sitepulse_http_requests_total",
    "Number of HTTP requests handled by the SitePulse API",
    ["method", "path", "status"],
)

HTTP_LATENCY = Histogram(
    "sitepulse_http_request_duration_seconds",
    "Time spent answering an HTTP request",
    ["method", "path"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5),
)

# --- Metrics about the websites we monitor -----------------------------------

SITE_UP = Gauge(
    "sitepulse_site_up",
    "1 if the last known check of the site succeeded, 0 if it failed (unknown checks do not change it)",
    ["site"],
)

SITE_RESPONSE_SECONDS = Gauge(
    "sitepulse_site_response_seconds",
    "Response time of the last check of the site",
    ["site"],
)

SITE_CHECKS = Counter(
    "sitepulse_site_checks_total",
    "Number of checks per site and result (up, slow, down, unknown)",
    ["site", "result"],
)

SITES_MONITORED = Gauge(
    "sitepulse_sites_monitored",
    "Number of websites currently being monitored",
)


def forget_site(name: str) -> None:
    """Remove the per-site series when a site is deleted."""
    for gauge in (SITE_UP, SITE_RESPONSE_SECONDS):
        try:
            gauge.remove(name)
        except KeyError:
            pass
