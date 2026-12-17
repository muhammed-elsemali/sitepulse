# ---- SitePulse container image ----
# Small official Python base image
FROM python:3.12-slim

# Python settings: no .pyc files, logs are printed immediately
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# 1) Install dependencies first (this layer is cached between builds)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 2) Copy the application code
COPY app/ app/
COPY demo_site/ demo_site/

# 3) Run as a normal user, not root (security best practice).
#    The SQLite database lives in /app/data, so this user must own that folder.
#    A new named volume mounted there copies this owner, so it stays writable.
RUN useradd --create-home appuser \
 && mkdir -p /app/data \
 && chown appuser:appuser /app/data
USER appuser

# Version of the image, passed by the CI pipeline
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}

# Proxy headers (X-Forwarded-For, X-Forwarded-Proto) are trusted only from these
# addresses: set FORWARDED_ALLOW_IPS to the reverse proxy's address in production.
# The default trusts nobody but the container itself.
ENV FORWARDED_ALLOW_IPS=127.0.0.1

EXPOSE 8000

# Docker checks /health every 15s and marks the container healthy/unhealthy
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')" || exit 1

# "exec" keeps uvicorn as process 1, so it gets the stop signal from Docker
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips \"$FORWARDED_ALLOW_IPS\""]
