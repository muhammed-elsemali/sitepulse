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
| `POST` | `/sites` | Add a website: `{"name": "Google", "url": "https://www.google.com"}` |
| `GET` | `/sites` | List all websites with status, response time and uptime % |
| `DELETE` | `/sites/{id}` | Stop monitoring a website |
| `GET` | `/health` | Health of SitePulse itself |
| `GET` | `/metrics` | Prometheus metrics |
| `GET` | `/` | Landing page (HTML) with a live preview of the monitored sites |
| `GET` | `/status` | Public status page (HTML): overall state, 90-day uptime bars and response time per site |
| `GET` | `/api/status` | Overall status, and per site: uptime for 24h / 7d / 30d, 90 daily results and the last 60 checks |

Interactive API docs: <http://localhost:8000/docs>

## How to run

**Requirements:** [Docker Desktop](https://www.docker.com/products/docker-desktop/) (8 GB RAM is enough) and Git.

```bash
# 1. Get the code
git clone https://github.com/muhammed-elsemali/sitepulse.git
cd sitepulse

# 2. (Optional) set your own Grafana password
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

The script adds websites, sends normal requests, sends some bad requests (4xx), then makes the demo shop **slow** for one minute and **down** for one minute. Watch the Grafana dashboard: response time goes up, the site turns red, the `SiteDown` alert fires in Prometheus and error logs appear in the logs panel.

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
  storage.py              SQLite storage: saved sites and check history
  static/                 landing page and status page (plain HTML, CSS and JavaScript,
                          no build step); css/base.css holds the shared design tokens
  metrics.py              Prometheus metrics
  logging_setup.py        JSON log format
demo_site/main.py         demo shop that can be made slow or down
tests/                    automated tests (pytest), each test uses a temporary database
Dockerfile                container image
docker-compose.yml        starts the app and all tools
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
| `CHECK_TIMEOUT_SECONDS` | `5` | A site that does not answer in this time is **down** |
| `SLOW_THRESHOLD_SECONDS` | `1.0` | A site slower than this is **slow** |
| `DEFAULT_SITES` | – | Sites to monitor on start: `name=url,name=url` |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `SITEPULSE_DB_PATH` | `data/sitepulse.db` | SQLite file with the sites and their check history (kept 90 days) |

No passwords or tokens are stored in this repository. The pipeline uses the automatic `GITHUB_TOKEN` secret.

## License

MIT
