# SitePulse

[![CI/CD](https://github.com/muhammed-elsemali/sitepulse/actions/workflows/ci-cd.yml/badge.svg)](https://github.com/muhammed-elsemali/sitepulse/actions/workflows/ci-cd.yml)

**SitePulse is a small website uptime monitor.** You give it a list of websites; it visits each one every few seconds and records whether the site is **up**, **slow** or **down**, and how long it took to answer.

The project shows the full path **from code to production**: the application is packaged with Docker, built and tested automatically with GitHub Actions, and observed with Prometheus, Grafana and Loki.

> ESOF401 Software Deployment and Maintenance – Final Project
> Muhammed El Semali – 20222022635 – Nişantaşı University

## Architecture

```mermaid
flowchart LR
    dev[Developer] -- git push --> gh[GitHub repository]
    gh -- triggers --> ci[GitHub Actions<br/>build → test → package]
    ci -- pushes image --> ghcr[GitHub Container Registry]

    subgraph compose[docker compose]
        app[SitePulse API<br/>:8000]
        shop[Demo shop<br/>:9000]
        prom[Prometheus<br/>:9090]
        graf[Grafana<br/>:3000]
        loki[Loki<br/>:3100]
        alloy[Alloy<br/>log collector]
    end

    app -- checks every 10s --> shop
    app -- checks --> web[Real websites]
    prom -- scrapes /metrics --> app
    alloy -- reads container logs --> app
    alloy -- pushes logs --> loki
    graf -- queries metrics --> prom
    graf -- queries logs --> loki
```

## Screenshots

![Landing page](docs/screenshots/landing-desktop.png)

![Status page on desktop](docs/screenshots/status-desktop.png)

When the monitor itself has no network, sites show as **Unknown** (grey), not down:

![Status page while the monitor is offline](docs/screenshots/status-offline.png)

## Tools used

| Phase | Tool | What it does here |
|---|---|---|
| Packaging | **Docker + Docker Compose** | `Dockerfile` builds the image, `docker-compose.yml` starts all 6 services |
| Deployment (CI/CD) | **GitHub Actions** | `build → test → package` pipeline, image pushed to `ghcr.io` |
| Monitoring | **Prometheus + Grafana** | metrics from `/metrics`, a dashboard and 4 alert rules |
| Logging (bonus) | **Grafana Loki + Alloy** | JSON logs collected from the containers, searchable by level in Grafana |

## API

| Method | Path | Description |
|---|---|---|
| `POST` | `/sites` | Add a website: `{"name": "Google", "url": "https://www.google.com"}`. Needs the admin token |
| `GET` | `/sites` | List all websites with status, response time and uptime % |
| `DELETE` | `/sites/{id}` | Stop monitoring a website. Needs the admin token |
| `GET` | `/health` | Health of SitePulse itself |
| `GET` | `/metrics` | Prometheus metrics |
| `GET` | `/` | Landing page (HTML) with a live preview of the monitored sites |
| `GET` | `/status` | Public status page (HTML): overall state, 90-day uptime bars and response time per site |
| `GET` | `/api/status` | Overall status, monitor state, and per site: uptime for 24h / 7d / 30d, 90 daily results (with coverage) and the last 60 checks. Computed at most once every `API_CACHE_SECONDS` |

Interactive API docs: <http://localhost:8000/docs> (turned off in production).

Adding and deleting sites needs the header `Authorization: Bearer <ADMIN_TOKEN>`:

```bash
curl -X POST http://localhost:8000/sites \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "Google", "url": "https://www.google.com"}'
```

## How the checker stays accurate

The checker never blames a site for a problem with our own network.

- **Retry.** When a check fails, the checker waits 2 seconds and tries once more.
  Only a second failure counts. Each site retries on its own, so the others are not delayed.
- **Error kind.** Every stored check has an `error_kind`:
  - `dns`: the name could not be resolved.
  - `connect`: no connection could be made.
  - `timeout`: there was no answer in time.
  - `http`: the site answered 4xx or 5xx.
  - empty: the check worked.
- **Canary.** A site that failed with `dns`, `connect` or `timeout` might be fine, and the
  problem might be on our side. So the checker visits `CANARY_URL` once per round; all
  sites share that one answer.
  - If the canary also fails, the check is stored as **unknown**, not down, and a
    `monitor_offline` warning is logged.
  - An `http` error is always **down**, because the site answered.
- **Unknown is not counted.** Uptime is `(up + slow) / (up + slow + down)`. An unknown
  check does not change uptime, the failure count, or the Prometheus `sitepulse_site_up` gauge.
  The overall status ignores unknown sites; if every site is unknown, the overall status is `unknown`.
- **Sleep detection.** Rounds run on a fixed clock. If much more time passed than planned
  (more than 3 × the interval, for example when a laptop wakes up), the checker logs
  `monitor_resumed`. It then waits `RESUME_GRACE_SECONDS` before the next round, so
  Wi-Fi and DNS can come back first.
- **Coverage.** Each day in `/api/status` has `coverage`: the share of rounds that gave a known
  result (for today, only the time that has passed). On the status page, a day bar is
  striped when less than half of the day was monitored. `monitor.status` is `offline`
  when the last round with a working network is older than 3 × the interval. The page
  then shows "The monitor is offline. Results may be old."

## Performance

`/api/status` stays fast however long the history is. Measured on a 90-day database
(1.55 million checks), it answers in about 3 ms (it took about 1 s before).

- **Daily rollup.** The table `daily_stats` has one row per site and UTC day, with the number
  of `up`, `slow`, `down` and `unknown` checks. Each new check updates it in the same
  transaction, so the two tables always agree. An older database gets the table on the
  first start, built once from the existing checks.
- **Uptime windows:**
  - `uptime_24h` is exact: it is computed from the raw checks of the last 24 hours.
  - `uptime_7d` and `uptime_30d` come from `daily_stats`. They cover the last 7 and 30
    **UTC days, today included**. So "7 days" means today so far plus the 6 days before it.
  - The 90 daily bars, their coverage and the totals loaded on startup also come
    from `daily_stats`, so they read at most 90 rows per site.
- **Covering index.** `checks(site_id, checked_at, status)` serves every query on `checks`
  without reading the table rows. Old checks and old `daily_stats` rows are deleted per site,
  through an index (no full table scan).
- **Response cache.** The `/api/status` answer is computed at most once every
  `API_CACHE_SECONDS` (default 5) and shared by every open page. When many requests arrive
  at once, one computes and the others wait for its result. Adding or deleting a site
  clears the cache.
- **One database connection per thread**, reused, instead of a new one for each query.
- **HTTP:** responses of 1000 bytes or more are gzip-compressed. Browsers may keep
  `/static/*` for an hour (`Cache-Control: public, max-age=3600`). They must revalidate
  `/` and `/status` (`no-cache`), and must not store `/api/status` (`no-store`).

## Security

- **Admin token.** `POST /sites` and `DELETE /sites/{id}` need
  `Authorization: Bearer <ADMIN_TOKEN>`. A wrong or missing token gets 401. If
  `ADMIN_TOKEN` is not set, both endpoints answer 403 "Write access is disabled".
  Failed attempts are logged as `auth_failed`, without the token.
- **Safe targets (no SSRF).** A new site must use http or https, on port 80 or 443. Its host
  name must resolve only to public addresses: localhost, private, link-local, reserved and
  multicast addresses (IPv4 and IPv6) are refused with 400. The checker also refuses to
  follow a redirect to such an address. `ALLOW_PRIVATE_TARGETS=true` turns these checks off;
  the local `docker-compose.yml` sets it, because `demo-shop` is an internal service.
  `DEFAULT_SITES` are trusted, but must be http or https. At most `MAX_SITES` sites (409 after that).
- **Security headers** on every response: a strict `Content-Security-Policy` (only our own
  files, no inline script or style), `X-Content-Type-Options`, `Referrer-Policy` and
  `Permissions-Policy`. `Strict-Transport-Security` only when `ENABLE_HSTS=true`.
- **Production** (`docker-compose.prod.yml`): only the app and Caddy (automatic HTTPS).
  The app port is not published, `/docs` is off, and proxy headers are trusted only from
  Caddy. See [docs/DEPLOY.md](docs/DEPLOY.md).

## How to run

**Requirements:** [Docker Desktop](https://www.docker.com/products/docker-desktop/) (8 GB RAM is enough) and Git.

```bash
# 1. Get the code
git clone https://github.com/muhammed-elsemali/sitepulse.git
cd sitepulse

# 2. Create your local settings, then set ADMIN_TOKEN (and the Grafana password) in .env
cp .env.example .env

# 3. Start everything
docker compose up -d --build

# 4. Check that all 6 containers are running
docker compose ps
```

Then open:

| Service | URL | Login |
|---|---|---|
| Landing page | <http://localhost:8000/> | – |
| SitePulse API | <http://localhost:8000/docs> | – |
| Status page | <http://localhost:8000/status> | – |
| Grafana dashboard | <http://localhost:3000> | `admin` / `admin` (or the values in `.env`) |
| Prometheus | <http://localhost:9090> (alerts: <http://localhost:9090/alerts>) | – |
| Demo shop | <http://localhost:9000> | – |

### Generate traffic (normal requests and errors)

```bash
./scripts/generate_traffic.sh
```

The script reads `ADMIN_TOKEN` from `.env`. It adds websites, sends normal requests, sends some bad requests (4xx), then makes the demo shop **slow** for one minute and **down** for one minute. Watch the Grafana dashboard: response time goes up, the site turns red, the `SiteDown` alert fires in Prometheus and error logs appear in the logs panel.

You can also break the demo shop by hand:

```bash
curl -X POST http://localhost:9000/chaos/slow   # answers take 3 seconds
curl -X POST http://localhost:9000/chaos/down   # answers are HTTP 503
curl -X POST http://localhost:9000/chaos/ok     # back to normal
```

### Stop

```bash
docker compose down        # stop
docker compose down -v     # stop and delete stored metrics, logs and check history
```

## Run the tests without Docker

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest -v
```

## Project structure

```
app/                      SitePulse API (FastAPI)
  main.py                 endpoints, request metrics and request logs
  checker.py              background job that checks every website
  storage.py              SQLite storage: saved sites, check history and daily rollup
  cache.py                short in-memory cache for the /api/status answer
  security.py             admin token check and safe-target (SSRF) check
  static/                 landing page and status page (plain HTML, CSS and JavaScript,
                          no build step); css/base.css holds the shared design tokens
  metrics.py              Prometheus metrics
  logging_setup.py        JSON log format
demo_site/main.py         demo shop that can be made slow or down
tests/                    automated tests (pytest), each test uses a temporary database
Dockerfile                container image
docker-compose.yml        starts the app and all tools (local)
docker-compose.prod.yml   production: the app behind Caddy with HTTPS
deploy/                   Caddyfile and .env.prod.example for production
.github/workflows/        CI/CD pipeline
monitoring/               Prometheus config, alert rules, Grafana dashboard
logging/                  Loki and Alloy configs
scripts/                  traffic generator
```

## Configuration

All settings are environment variables (see `docker-compose.yml`):

| Variable | Default | Meaning |
|---|---|---|
| `CHECK_INTERVAL_SECONDS` | `15` | Time between two rounds of checks |
| `CHECK_TIMEOUT_SECONDS` | `5` | A site that does not answer in this time (twice) fails the check |
| `SLOW_THRESHOLD_SECONDS` | `1.0` | A site slower than this is **slow** |
| `DEFAULT_SITES` | – | Sites to monitor on start: `name=url,name=url` |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `SITEPULSE_DB_PATH` | `data/sitepulse.db` | SQLite file with the sites and their check history (kept 90 days) |
| `CANARY_URL` | `https://www.google.com` | Checked when a site cannot be reached. If it fails too, the check is **unknown**, not down. Empty turns it off |
| `RESUME_GRACE_SECONDS` | `30` | Wait after the host wakes from sleep before the next round |
| `API_CACHE_SECONDS` | `5` | Reuse one computed `/api/status` answer for this many seconds. `0` turns the cache off |
| `ADMIN_TOKEN` | – | Needed to add or delete sites. Not set: write access is disabled |
| `ALLOW_PRIVATE_TARGETS` | `false` | `true` allows sites on private addresses and other ports (local development only) |
| `MAX_SITES` | `20` | Most sites that can be monitored |
| `ENABLE_DOCS` | `true` | `false` turns off `/docs`, `/redoc` and `/openapi.json` |
| `ENABLE_HSTS` | `false` | `true` sends `Strict-Transport-Security` (only behind HTTPS) |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Addresses whose `X-Forwarded-*` headers are trusted (the reverse proxy) |

No passwords or tokens are stored in this repository: `.env` and `deploy/.env.prod` are ignored by git. The pipeline uses the automatic `GITHUB_TOKEN` secret.

## License

MIT
