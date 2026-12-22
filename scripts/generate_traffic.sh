#!/usr/bin/env bash
# Generates normal traffic and a few errors so the dashboards, logs and alerts have data.
# Usage:  ./scripts/generate_traffic.sh
set -u
API=${API:-http://localhost:8000}
SHOP=${SHOP:-http://localhost:9000}
# Adding and deleting sites needs the admin token: from the environment, or from ./.env
ADMIN_TOKEN=${ADMIN_TOKEN:-$(grep -s '^ADMIN_TOKEN=' .env | cut -d= -f2-)}
AUTH="Authorization: Bearer ${ADMIN_TOKEN}"

echo "1) Adding websites to monitor"
curl -s -X POST "$API/sites" -H "$AUTH" -H "Content-Type: application/json" -d '{"name":"github","url":"https://github.com"}'; echo
curl -s -X POST "$API/sites" -H "$AUTH" -H "Content-Type: application/json" -d '{"name":"broken-site","url":"http://does-not-exist.invalid"}'; echo

echo "2) Normal requests"
for i in $(seq 1 30); do
  curl -s -o /dev/null "$API/sites"
  curl -s -o /dev/null "$API/health"
done

echo "3) Some client errors (4xx), sent several times"
for i in $(seq 1 5); do
  curl -s -o /dev/null -X POST "$API/sites" -H "$AUTH" -H "Content-Type: application/json" -d '{"name":"bad","url":"not-a-url"}'   # 422
  curl -s -o /dev/null -X POST "$API/sites" -H "$AUTH" -H "Content-Type: application/json" -d '{"name":"github","url":"https://github.com"}'  # 409
  curl -s -o /dev/null -X DELETE "$API/sites/999" -H "$AUTH"   # 404
  sleep 3
done

echo "4) Demo shop becomes SLOW for 60 seconds"
curl -s -X POST "$SHOP/chaos/slow"; echo
sleep 60

echo "5) Demo shop goes DOWN for 60 seconds"
curl -s -X POST "$SHOP/chaos/down"; echo
sleep 60

echo "6) Demo shop is back to normal"
curl -s -X POST "$SHOP/chaos/ok"; echo
echo "Done. Open Grafana: http://localhost:3000"
