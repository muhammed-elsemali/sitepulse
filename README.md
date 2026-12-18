# SitePulse

Website uptime monitor that checks your sites every 10 seconds and never blames a site for its own network problems.

[![CI/CD](https://github.com/muhammed-elsemali/sitepulse/actions/workflows/ci-cd.yml/badge.svg)](https://github.com/muhammed-elsemali/sitepulse/actions/workflows/ci-cd.yml)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/downloads/release/python-3120/)
[![License: MIT](https://img.shields.io/github/license/muhammed-elsemali/sitepulse)](LICENSE)

![The status page: all sites are up, one site goes down, then it comes back](docs/media/status-demo.gif)

## Why SitePulse

- **No false alarms.** When the monitor itself has no network, a check is stored as
  *unknown*, not *down*, and it does not lower anyone's uptime.
- **Fast at any size.** The status API answers in about 4 ms with 90 days of history
  (1.55 million checks). Before the optimizations, it took almost one second.
- **Production ready.** It includes HTTPS through Caddy, an admin token, SSRF protection,
  strict security headers, a CI/CD pipeline and 148 automated tests.
- **Small and readable.** The backend is plain Python (FastAPI and SQLite). The frontend is
  plain HTML, CSS and JavaScript, with no build step.

## Features

- Checks every site every 10 seconds, at the same time, and sorts each answer into
  **up**, **slow** (slower than 1 s) or **down**.
- **Public status page** (`/status`) with:
  - the overall state;
  - uptime for 24 hours, 7 days and 30 days;
  - one bar per day for 90 days, striped when the day was barely monitored;
  - a response-time chart.
- **Landing page** (`/`) with a live preview of the monitored sites.
- **90 days of history** in SQLite, with a daily rollup table so reads stay fast.
- **Prometheus metrics** at `/metrics`, a ready **Grafana** dashboard and 4 alert rules
  (`SiteDown`, `SiteSlow`, `SitePulseDown`, `HighApiErrorRate`).
- **Structured JSON logs**, collected by Alloy into **Loki** and searchable in Grafana.
- **Docker Compose** starts everything with one command. A separate production compose
  file runs the app behind Caddy with automatic HTTPS.
- **GitHub Actions** pipeline: lint, test, build the image, smoke test it, scan it for
  vulnerabilities and push it to the GitHub Container Registry.

![The landing page: the hero, then scrolling to the features](docs/media/landing-demo.gif)

<details>
<summary>More screenshots</summary>

| Status page, desktop | Status page, mobile |
|---|---|
| ![Status page on desktop](docs/media/status-desktop.png) | ![Status page on mobile](docs/media/status-mobile.png) |

| Landing page, desktop | Landing page, mobile |
|---|---|
| ![Landing page on desktop](docs/media/landing-desktop.png) | ![Landing page on mobile](docs/media/landing-mobile.png) |

When the monitor itself has no network, the sites show as **Unknown** (grey), not down:

![Status page while the monitor is offline](docs/media/status-offline.png)

</details>

## Architecture

```mermaid
flowchart LR
    browser["Browser"] -->|HTTPS| caddy["Caddy<br/>reverse proxy, HTTPS<br/>(production)"]
    caddy --> app["FastAPI app<br/>API, pages, /metrics"]
    app --> db[("SQLite<br/>sites, checks,<br/>daily rollup")]

    subgraph checker["Checker loop (inside the app)"]
        loop["Every 10 s:<br/>check all sites"]
    end
    app --- loop
    loop -->|HTTP GET| sites["Monitored websites"]
    loop -->|only when a site fails| canary["Canary URL"]
    loop -->|save each result| db

    prom["Prometheus"] -->|scrapes /metrics| app
    grafana["Grafana"] -->|metrics| prom
    grafana -->|logs| loki["Loki"]
    alloy["Alloy"] -->|reads| logs["Container logs"]
    alloy -->|pushes| loki
```

Locally, `docker-compose.yml` runs the app, a demo shop to break on purpose, Prometheus,
Grafana, Loki and Alloy. In production, `docker-compose.prod.yml` runs only the app and Caddy.

## How a check works

```mermaid
flowchart LR
    start["Round starts<br/>(fixed clock,<br/>every 10 s)"] --> get["GET the site"]
    get -->|answer below 400| ok["up<br/>(slow if over 1 s)"]
    get -->|fails| retry["Wait 2 s,<br/>try once more"]
    retry -->|answer below 400| ok
    retry -->|HTTP 4xx or 5xx| down["down"]
    retry -->|DNS, connect<br/>or timeout error| canary{"Does the<br/>canary URL<br/>answer?"}
    canary -->|yes: our network works| down
    canary -->|no: our network is down| unknown["unknown<br/>(not counted in uptime)"]
```

1. **Retry.** A failed check is tried once more after 2 seconds. Each site retries on its
   own, so the other sites are not delayed.
2. **Error kind.** Every failure is stored as `dns`, `connect`, `timeout` or `http`.
3. **Canary.** A network error might be our own problem. So the checker asks one known URL,
   at most once per round. If that fails too, the result is **unknown**.
4. **Sleep detection.** If much more time passed than planned (for example, a laptop woke
   up), the checker logs `monitor_resumed` and waits 30 seconds for Wi-Fi and DNS to come back.
5. **Coverage.** Each day records how much of it was really monitored, so a night with the
   laptop asleep does not look like a perfect day.

## Engineering highlights

The numbers below come from the
[investigation and performance audit](docs/audit-2026-12-17.md). It measured a 90-day
database with 1.55 million checks, the size it reaches with 2 sites at a 10-second interval.

| | Before | After |
|---|---:|---:|
| `/api/status` p95, one request at a time | 992 ms | **4 ms** |
| Load test: 200 requests, 20 at a time | 6.2 requests/s | **1 170 requests/s** |
| Startup: loading the last state of every site | 400 ms | **0.2 ms** |
| Lighthouse Performance, `/status` (mobile) | 82 | **100** |
| Lighthouse Performance, `/` (mobile) | 100 | **100** |
| Cumulative Layout Shift, `/status` | 0.365 | **0** |
| Data sent for `/status` | 64 KiB | **16 KiB** |

How:
- A daily rollup table and a covering index.
- A 5-second response cache, in which one request computes and the others wait for it.
- One SQLite connection per thread.
- gzip compression and cache headers.
- A skeleton that has the same size as the real content.

The audit also found that 80 % of the "down" results for one site came in the first
minute after the laptop woke from sleep. That finding led to the canary and to the
*unknown* status.

Accessibility, Best Practices and SEO score 100 on both pages. **148 automated tests**
run on every push.

## Quick start

You need [Docker Desktop](https://www.docker.com/products/docker-desktop/) and Git.

```bash
git clone https://github.com/muhammed-elsemali/sitepulse.git
cd sitepulse
cp .env.example .env
docker compose up -d --build
```

Then open:

| What | URL | Login |
|---|---|---|
| Landing page | <http://localhost:8000/> | – |
| Status page | <http://localhost:8000/status> | – |
| API docs | <http://localhost:8000/docs> | – |
| Grafana | <http://localhost:3000> | `admin` / `admin` (or the values in `.env`) |
| Prometheus | <http://localhost:9090> | – |

To add or delete sites, set `ADMIN_TOKEN` in `.env` (for example, the output of
`openssl rand -hex 32`), then run `docker compose up -d` again.

**Try it:** break the demo shop and watch the status page turn red:

```bash
curl -X POST http://localhost:9000/chaos/down   # the demo shop answers HTTP 503
curl -X POST http://localhost:9000/chaos/slow   # answers take 3 seconds
curl -X POST http://localhost:9000/chaos/ok     # back to normal
```

`./scripts/generate_traffic.sh` sends normal and bad requests and breaks the demo shop
for a while, so the dashboards and alerts have data.

`docker compose down` stops everything. `docker compose down -v` also deletes the stored
data.

## API

| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/` | – | Landing page (HTML) |
| `GET` | `/status` | – | Public status page (HTML) |
| `GET` | `/api/status` | – | Overall state, monitor state, and per site: uptime for 24 h / 7 d / 30 d, 90 daily results with coverage, and the last 60 checks |
| `GET` | `/sites` | – | All sites with their current status |
| `POST` | `/sites` | Admin token | Add a site: `{"name": "Example", "url": "https://example.com"}` |
| `DELETE` | `/sites/{id}` | Admin token | Stop monitoring a site |
| `GET` | `/health` | – | Health of SitePulse itself |
| `GET` | `/metrics` | – | Prometheus metrics |
| `GET` | `/docs` | – | Interactive API docs (off in production) |

The admin token is sent as a header:

```bash
curl -X POST http://localhost:8000/sites \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "Example", "url": "https://example.com"}'
```

## Configuration

All settings are environment variables. `docker-compose.yml` sets the local values.

| Variable | Default | Meaning |
|---|---|---|
| `CHECK_INTERVAL_SECONDS` | `15` (`10` in compose) | Time between two rounds of checks |
| `CHECK_TIMEOUT_SECONDS` | `5` | A site that does not answer in this time (twice) fails the check |
| `SLOW_THRESHOLD_SECONDS` | `1.0` | A site slower than this is **slow** |
| `DEFAULT_SITES` | – | Sites to monitor on start: `name=url,name=url` |
| `CANARY_URL` | `https://www.google.com` | Asked when a site cannot be reached. If it fails too, the check is **unknown**. Empty turns it off |
| `RESUME_GRACE_SECONDS` | `30` | Wait after the host wakes from sleep before the next round |
| `CHECKER_ENABLED` | `true` | `false` turns the background checker off (used by the tests) |
| `SITEPULSE_DB_PATH` | `data/sitepulse.db` | SQLite file with the sites and 90 days of checks |
| `API_CACHE_SECONDS` | `5` | Reuse one computed `/api/status` answer for this long. `0` turns the cache off |
| `ADMIN_TOKEN` | – | Needed to add or delete sites. Not set: write access is disabled |
| `ALLOW_PRIVATE_TARGETS` | `false` | `true` allows private addresses and other ports (local development only) |
| `MAX_SITES` | `20` | Most sites that can be monitored |
| `ENABLE_DOCS` | `true` | `false` turns off `/docs`, `/redoc` and `/openapi.json` |
| `ENABLE_HSTS` | `false` | `true` sends `Strict-Transport-Security` (only behind HTTPS) |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Addresses whose `X-Forwarded-*` headers are trusted (the reverse proxy) |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `APP_VERSION` | `1.0.0` | Version shown by `/health` and the pages (set by the image build) |
| `APP_OWNER` | the author | Name written in the startup log |

Docker Compose also reads `GRAFANA_ADMIN_USER` and `GRAFANA_ADMIN_PASSWORD` from `.env`.
Production also needs `DOMAIN` (see [docs/DEPLOY.md](docs/DEPLOY.md)).

## Security

- **Admin token.** Adding and deleting sites needs `Authorization: Bearer <ADMIN_TOKEN>`.
  The token is compared in constant time, and failed attempts are logged without it.
  Without `ADMIN_TOKEN`, write access is off.
- **SSRF protection.** A new site must use http or https, on port 80 or 443. Its name must
  resolve only to public addresses: localhost, private, link-local, reserved and
  multicast addresses (IPv4 and IPv6) are refused.
- **Redirect guard.** The checker does not follow a redirect to an internal address.
- **Security headers.** A strict Content Security Policy (no inline scripts or styles),
  `X-Content-Type-Options`, `Referrer-Policy`, `Permissions-Policy`, and HSTS in production.
- **Production setup.** Only Caddy is open to the internet, with HTTPS. The API docs are
  off, and proxy headers are trusted only from Caddy. The container runs as a normal user,
  not root.

How to deploy on a server: [docs/DEPLOY.md](docs/DEPLOY.md).

## Project structure

```
app/                     the FastAPI application
  main.py                endpoints, settings, middleware
  checker.py             the check loop: retry, canary, sleep detection
  storage.py             SQLite: sites, checks and the daily rollup
  security.py            admin token and SSRF checks
  static/                landing page and status page (HTML, CSS, JavaScript)
tests/                   pytest tests
demo_site/               a demo shop that can be made slow or down
monitoring/              Prometheus config, alert rules, Grafana dashboard
logging/                 Loki and Alloy configs
deploy/                  Caddyfile and production settings example
docs/                    audit, deployment guide, screenshots and GIFs
docker-compose.yml       local stack (app and all tools)
docker-compose.prod.yml  production stack (app and Caddy)
```

## Testing

There are **148 tests**. They use temporary databases, a fake DNS and fake web servers,
so they never touch the real network or your data.

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
ruff check .
pytest -v
```

No Python 3.12 on your computer? Run them in a container:

```bash
docker run --rm -v "$PWD":/src -w /src python:3.12-slim sh -c "pip install -q -r requirements-dev.txt && ruff check . && pytest -q -p no:cacheprovider"
```

The [GitHub Actions pipeline](.github/workflows/ci-cd.yml) runs on every push and pull request:

1. **build:** `ruff` (lint) and a compile check.
2. **test:** `pytest`. The report is kept as an artifact.
3. **package** (on `main` and version tags only):
   - builds the Docker image;
   - starts it and calls `/health` (smoke test);
   - scans it with Grype;
   - pushes it to the GitHub Container Registry.

The changes of each version are in the [changelog](CHANGELOG.md).

## Background

SitePulse was first built as the final project for the ESOF401 Software Deployment and
Maintenance course at Nişantaşı University. It was then extended with the accuracy,
performance and security work described above.

## Author

**Muhammed El Semali**: [GitHub](https://github.com/muhammed-elsemali)

## License

[MIT](LICENSE)
