# Changelog

All notable changes to SitePulse are listed here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.0.0] - Unreleased

Everything on the `dev` branch since 1.0.0.

### Added

- **SQLite storage.** The sites and every check result are saved, and kept for 90 days.
  Sites and their last status survive a restart.
- **`GET /api/status`.** It returns:
  - the overall state and the monitor state;
  - per site: uptime for 24 hours, 7 days and 30 days, 90 daily results with coverage,
    and the last 60 checks.
- **Public status page** (`/status`): overall banner, uptime numbers, 90 daily bars with
  tooltips, and a response-time chart.
- **Animated landing page** (`/`) with a live preview of the monitored sites. It is
  plain HTML, CSS and JavaScript, with no build step and no external fonts.
- **Shared design tokens** in `css/base.css`.
- **`unknown` check status**, with an `error_kind` for every failure: `dns`, `connect`,
  `timeout` or `http`.
- **Canary URL** (`CANARY_URL`). It tells "the site is down" from "the monitor has no network".
- **Sleep detection.** After a long pause, the checker logs `monitor_resumed` and waits
  `RESUME_GRACE_SECONDS`.
- **Daily coverage, and a monitor online/offline state** in `/api/status`. The status
  page shows "The monitor is offline" and stripes the days with little monitoring.
- **Admin token** (`ADMIN_TOKEN`) for adding and deleting sites.
- **Production setup:**
  - `docker-compose.prod.yml`, with the app behind Caddy and automatic HTTPS;
  - `deploy/Caddyfile` and `deploy/.env.prod.example`;
  - `docs/DEPLOY.md`.
- **New settings:**
  - `API_CACHE_SECONDS`
  - `ALLOW_PRIVATE_TARGETS`
  - `MAX_SITES`
  - `ENABLE_DOCS`
  - `ENABLE_HSTS`
  - `FORWARDED_ALLOW_IPS`
- **Investigation and performance audit** (`docs/audit-2026-12-17.md`).
- **Demo GIFs** and this changelog.
- **Tests:** from 7 to 148.

### Changed

- **CI:** build and test run on `dev` too. Packaging still runs only on `main` and
  version tags.
- **CI:** all GitHub Actions are updated to versions that run on Node 24.
- **Fixed clock:** check rounds now start every 10 seconds exactly (before: 10.7 s on average).
- **One retry:** a failed check is tried once more after 2 seconds before it counts.
- **Uptime windows:** `uptime_7d` and `uptime_30d` now count whole UTC days, today
  included. `uptime_24h` is still an exact rolling window.
- **Overall status:** it ignores `unknown` sites. If every site is unknown, it is `unknown`.
- **Screenshots** moved to `docs/media/`.
- **README** rewritten.

### Fixed

- **False downs:** the checker no longer marks a site down when its own host has no network,
  for example after a laptop wakes from sleep. Before, this caused 80 % of the downs in
  the audit.
- **Status page on phones:** the 90 day bars no longer overflow.
- **Layout shift on `/status`:** CLS went from 0.365 to 0. The overall banner and the
  loading cards now have the same height as the real content.
- **Response time of an `unknown` check:** it is shown as "—" instead of a misleading time.

### Security

- `POST /sites` and `DELETE /sites/{id}` need `Authorization: Bearer <ADMIN_TOKEN>`:
  - the token is compared in constant time;
  - a missing or wrong token gets 401;
  - with no token configured, both endpoints answer 403;
  - failed attempts are logged as `auth_failed`, without the token.
- **SSRF protection:** a new site must resolve only to public addresses (IPv4 and IPv6),
  on port 80 or 443.
- **Redirect guard:** the checker does not follow redirects to internal addresses.
- **Security headers:**
  - a strict Content Security Policy, with no inline scripts or styles left in the pages;
  - `X-Content-Type-Options`, `Referrer-Policy` and `Permissions-Policy`;
  - HSTS when `ENABLE_HSTS=true`.
- **Proxy headers** are trusted only from the reverse proxy.
- **In production:** the API docs are off and `/metrics` is not public.

### Performance

Measured on a 90-day database with 1.55 million checks.

- **Daily rollup table** (`daily_stats`), updated in the same transaction as each check.
  The table is built once from the old checks on the first start.
- **Covering index** `checks(site_id, checked_at, status)`. It replaces the old index.
- **Retention deletes** go site by site, through the index (no full table scan).
- **`/api/status` p95:** 992 ms → 4 ms.
- **Response cache:** 5 seconds, and only one computation runs at a time. Load test:
  6.2 → 1 170 requests/s.
- **Startup:** loading the last state went from 400 ms to 0.2 ms.
- **One SQLite connection per thread**, reused.
- **gzip compression.** Static files can be cached for an hour.
- **Lighthouse Performance on `/status`:** 82 → 100.

## [1.0.0] - 2026-12-16

The version submitted as the final project of the ESOF401 Software Deployment and
Maintenance course.

### Added

- **FastAPI app** to add, list and delete websites, with a background checker that marks
  each site up, slow or down. The data is kept in memory.
- **`/health` and `/metrics`** (Prometheus).
- **Dockerfile** that runs as a non-root user, with a health check.
- **`docker-compose.yml`** with the app, a demo shop that can be made slow or down,
  Prometheus, Grafana, Loki and Alloy.
- **Grafana dashboard and 4 Prometheus alert rules.**
- **JSON logs**, collected into Loki.
- **GitHub Actions pipeline:** build, test, package, image scan, and push to the GitHub
  Container Registry.
- **A traffic generator script.**

[2.0.0]: https://github.com/muhammed-elsemali/sitepulse/compare/v1.0.0...dev
[1.0.0]: https://github.com/muhammed-elsemali/sitepulse/releases/tag/v1.0.0
