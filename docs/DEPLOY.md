# Deploying SitePulse

This guide puts SitePulse on a public server, behind HTTPS.

The production setup (`docker-compose.prod.yml`) has only two containers:

- **sitepulse**: the app. Its port is not open to the internet.
- **caddy**: a web server in front of the app. It gets a free HTTPS certificate
  (from Let's Encrypt), renews it, and sends every request on to the app.

Prometheus, Grafana and Loki are not part of it. They stay in the local
`docker-compose.yml`.

## 1. What the server needs

- A Linux server (for example Ubuntu 24.04) with 1 CPU and 1 GB of RAM.
- Docker Engine with the Compose plugin: <https://docs.docker.com/engine/install/>.
- Git.
- A domain name, for example `status.example.com`. Its DNS `A` record (and `AAAA`
  for IPv6) must point to the server's public address.
- Ports **80** and **443** open in the firewall. Caddy needs port 80 to get the
  certificate and to redirect HTTP to HTTPS.

Check Docker:

```bash
docker compose version
```

## 2. Get the code and set the .env file

```bash
git clone https://github.com/muhammed-elsemali/sitepulse.git
cd sitepulse
cp deploy/.env.prod.example deploy/.env.prod
```

Make a long random admin token:

```bash
openssl rand -hex 32
```

Open `deploy/.env.prod` and set:

| Variable | What to put |
|---|---|
| `DOMAIN` | Your domain, for example `status.example.com` |
| `ADMIN_TOKEN` | The random value from `openssl rand -hex 32` |
| `DEFAULT_SITES` | The sites to monitor from the start: `name=url,name=url` |
| `CANARY_URL` | A URL that always works, for example `https://www.google.com` |

Keep `deploy/.env.prod` secret. Git ignores it, so it is never committed.
Anyone with the token can add and delete sites.

## 3. Start

All commands below run in the `sitepulse` folder. To keep them short, make an alias
first:

```bash
alias dc="docker compose --env-file deploy/.env.prod -f docker-compose.prod.yml"
```

Start:

```bash
dc up -d --build
```

Check that both containers run and that the app is `healthy`:

```bash
dc ps
```

Then open `https://<your domain>/` and `https://<your domain>/status`.
The first start can take a minute, while Caddy gets the certificate. If the page
does not load, look at Caddy's log:

```bash
dc logs caddy
```

What production changes:

- `/docs`, `/redoc` and `/openapi.json` are turned off.
- `/metrics` is not served to the internet (Caddy answers 404).
- Browsers are told to use HTTPS only (`Strict-Transport-Security`).
- Sites on private or local addresses cannot be added.

## 4. Add and delete sites

Put the token in a variable first. It then stays out of your shell history:

```bash
read -rs ADMIN_TOKEN && export ADMIN_TOKEN
```

Add a site:

```bash
curl -X POST https://status.example.com/sites \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "example", "url": "https://example.com"}'
```

The answer contains the new site's `id`. List all sites:

```bash
curl https://status.example.com/sites
```

Delete a site, for example the one with id 4:

```bash
curl -X DELETE https://status.example.com/sites/4 \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

Possible errors:

| Code | Meaning |
|---|---|
| 401 | The token is missing or wrong |
| 400 | The URL is not allowed: it points to a private or local address, uses another port than 80 or 443, or its name does not resolve |
| 409 | The URL is already monitored, or the limit of `MAX_SITES` (20) sites is reached |
| 422 | The body is not valid, for example the URL does not start with `http://` or `https://` |

## 5. Update to a new version

```bash
git pull
dc up -d --build
```

The database is kept in the `sitepulse-data` volume, so no data is lost. If a
new version changes the database, it updates it by itself on start (see the
"Database migrated" lines in `dc logs sitepulse`). Take a backup first (next step).

## 6. Back up the database

The database is one SQLite file in the `sitepulse-prod_sitepulse-data` volume. This copies
it safely while the app runs. It uses SQLite's backup function with a read-only connection:

```bash
mkdir -p backups
dc exec -T sitepulse python -c "
import sqlite3
src = sqlite3.connect('file:/app/data/sitepulse.db?mode=ro', uri=True)
dst = sqlite3.connect('/tmp/backup.db'); src.backup(dst); dst.close(); src.close()"
dc cp sitepulse:/tmp/backup.db "backups/sitepulse-$(date +%F).db"
dc exec -T sitepulse rm /tmp/backup.db
```

Keep a copy of the backup on another machine too.

To restore a backup, stop the app, copy the file into the volume, and start again:

```bash
dc stop sitepulse
dc run --rm --no-deps -v "$PWD/backups:/backups:ro" sitepulse sh -c \
  "cp /backups/sitepulse-2026-12-17.db /app/data/sitepulse.db && rm -f /app/data/sitepulse.db-wal /app/data/sitepulse.db-shm"
dc start sitepulse
```

The `caddy-data` volume holds the certificates. Do not delete it: Let's Encrypt limits
how many new certificates you can get per week.

## 7. Useful commands

```bash
dc logs -f sitepulse        # app logs (JSON); failed logins have "event": "auth_failed"
dc restart sitepulse        # restart the app
dc down                     # stop everything (the volumes and the data stay)
```

## Test it on your own computer first

Set `DOMAIN=localhost` in `deploy/.env.prod`, and start as in step 3. Caddy then uses its
own local certificate. The browser shows a warning for it, which is normal. With `curl`,
add `-k`:

```bash
curl -k https://localhost/status
```

Ports 80 and 443 must be free on your computer.
