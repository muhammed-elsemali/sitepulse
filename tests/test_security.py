"""Tests for the security hardening: admin token, safe targets (SSRF),
the site limit, security headers and the production settings.
DNS is faked in conftest.py, so no test uses the real network."""

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main, security
from app.checker import Site, check_site, redirect_hook

TOKEN = os.environ["ADMIN_TOKEN"]
AUTH = {"Authorization": f"Bearer {TOKEN}"}
anonymous = TestClient(main.app)                  # sends no token
admin = TestClient(main.app, headers=AUTH)
ROOT = Path(__file__).resolve().parent.parent


def add(url: str, name: str = "site", client: TestClient = admin) -> httpx.Response:
    return client.post("/sites", json={"name": name, "url": url})


# ------------------------------------------------------------- admin token
def test_add_and_delete_with_the_token():
    created = add("https://example.com")
    assert created.status_code == 201
    assert admin.delete(f"/sites/{created.json()['id']}").status_code == 204


@pytest.mark.parametrize("headers", [
    {},                                                     # missing
    {"Authorization": "Bearer wrong-token"},                # wrong
    {"Authorization": f"Basic {TOKEN}"},                    # wrong scheme
    {"Authorization": f"Bearer {TOKEN}x"},                  # almost right
])
def test_post_without_the_right_token_is_401(headers):
    response = anonymous.post("/sites", json={"name": "x", "url": "https://example.com"},
                              headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert main.sites == {}                                 # nothing was added


def test_delete_without_the_token_is_401():
    site_id = add("https://example.com").json()["id"]
    assert anonymous.delete(f"/sites/{site_id}").status_code == 401
    assert site_id in main.sites                            # still there


def test_without_admin_token_writing_is_disabled(monkeypatch):
    monkeypatch.setattr(main, "ADMIN_TOKEN", "")
    for response in (add("https://example.com"), admin.delete("/sites/1")):
        assert response.status_code == 403
        assert response.json() == {"detail": "Write access is disabled"}


def test_failed_attempts_are_logged_without_the_token(caplog):
    with caplog.at_level(logging.WARNING, logger="sitepulse.api"):
        anonymous.post("/sites", json={"name": "x", "url": "https://example.com"},
                       headers={"Authorization": "Bearer my-secret-guess"})
    failed = [r for r in caplog.records if getattr(r, "event", None) == "auth_failed"]
    assert len(failed) == 1
    record = failed[0]
    assert record.levelno == logging.WARNING
    assert record.path == "/sites" and record.method == "POST"
    everything = record.getMessage() + json.dumps(record.__dict__, default=str)
    assert "my-secret-guess" not in everything and TOKEN not in everything


def test_read_endpoints_need_no_token():
    for path in ("/", "/status", "/sites", "/api/status", "/health", "/metrics"):
        assert anonymous.get(path).status_code == 200, path


def test_token_comparison():
    assert security.token_matches("abc", "abc")
    assert not security.token_matches("abd", "abc")
    assert not security.token_matches("", "abc")
    assert not security.token_matches(None, "abc")
    assert not security.token_matches("abc", "")
    assert not security.token_matches("ä", "abc")           # non-ASCII does not crash


# ------------------------------------------------------- safe targets (SSRF)
@pytest.mark.parametrize("url", [
    "http://localhost",
    "http://localhost:8000/admin",
    "http://127.0.0.1",
    "http://127.1.2.3/",
    "http://10.0.0.5",
    "http://172.16.4.4",
    "http://192.168.1.10",
    "http://169.254.169.254/latest/meta-data/",
    "http://[::1]/",
    "http://[fe80::1]/",
    "http://[fd00::1]/",
    "http://[::ffff:127.0.0.1]/",
    "http://0.0.0.0/",
    "http://224.0.0.1/",
    "http://100.64.0.1/",
    "http://intranet.example",            # a name that resolves to 10.1.2.3
    "http://metadata.example",            # a name that resolves to 169.254.169.254
    "http://half-private.example",        # one public and one private address
])
def test_internal_targets_are_rejected(url):
    response = add(url)
    assert response.status_code == 400, response.text
    assert main.sites == {}


@pytest.mark.parametrize("url, status", [
    ("https://example.com:8443", 400),
    ("http://example.com:22", 400),
    ("http://example.com:80/", 201),
    ("https://example.com:443/", 201),
    ("https://does-not-exist.invalid", 400),
    ("ftp://example.com", 422),
])
def test_ports_and_names(url, status):
    assert add(url).status_code == status


@pytest.mark.parametrize("url", [
    "https://example.com",
    "http://93.184.215.14/",
    "https://ipv6-only.example",
    "http://[2606:4700::6810:84e5]/",
])
def test_public_targets_are_accepted(url):
    assert add(url).status_code == 201


def test_rejection_message_says_why():
    response = add("http://intranet.example")
    assert response.json()["detail"] == \
        "The host intranet.example points to a private address (10.1.2.3)"


def test_private_targets_allowed_when_configured(monkeypatch):
    monkeypatch.setattr(main, "ALLOW_PRIVATE_TARGETS", True)
    assert add("http://demo-shop:9000/", "demo-shop").status_code == 201
    assert add("http://localhost:8000", "local").status_code == 201
    assert add("ftp://demo-shop", "ftp").status_code == 422           # still http(s) only


def test_default_sites_are_trusted_but_must_be_http(monkeypatch):
    monkeypatch.setattr(main, "DEFAULT_SITES",
                        "shop=http://demo-shop:9000/,files=ftp://files.example,mail=mailto:a@b")
    main.load_default_sites()
    assert [s.url for s in main.sites.values()] == ["http://demo-shop:9000/"]


def test_max_sites(monkeypatch):
    monkeypatch.setattr(main, "MAX_SITES", 2)
    assert add("https://a.example", "a").status_code == 201
    assert add("https://b.example", "b").status_code == 201
    response = add("https://c.example", "c")
    assert response.status_code == 409
    assert response.json() == {"detail": "The limit of 2 sites is reached"}


def run_check(handler, url="https://public.example/") -> Site:
    """One check through a fake web, with the redirect guard of production."""
    async def go():
        transport = httpx.MockTransport(handler)
        hooks = {"response": [redirect_hook(security.check_redirect)]}
        async with httpx.AsyncClient(transport=transport, event_hooks=hooks) as client:
            site = Site(id=1, name="s", url=url)
            return await check_site(client, site, timeout=1, slow_threshold=1, retry_delay=0)
    return asyncio.run(go())


def test_redirect_to_an_internal_address_is_not_followed():
    visited = []

    def handler(request):
        visited.append(str(request.url))
        if request.url.host == "public.example":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest"})
        return httpx.Response(200)

    site = run_check(handler)
    assert site.status == "down" and site.error_kind == "http"
    assert all("169.254" not in url for url in visited)     # never visited


def test_redirect_to_a_public_address_is_followed():
    def handler(request):
        if request.url.path == "/":
            return httpx.Response(301, headers={"Location": "/home"})
        return httpx.Response(200)

    assert run_check(handler).status == "up"


# -------------------------------------------------------- security headers
EXPECTED_CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)


@pytest.mark.parametrize("path", ["/", "/status", "/api/status", "/health", "/sites",
                                  "/metrics", "/static/css/base.css", "/static/nope.js"])
def test_security_headers_on_every_response(path):
    response = anonymous.get(path)
    assert response.headers["content-security-policy"] == EXPECTED_CSP
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert response.headers["permissions-policy"] == "camera=(), microphone=(), geolocation=()"
    assert "strict-transport-security" not in response.headers


def test_headers_also_on_errors():
    response = anonymous.post("/sites", json={})
    assert response.status_code == 401
    assert response.headers["content-security-policy"] == EXPECTED_CSP


def test_hsts_only_when_enabled(monkeypatch):
    monkeypatch.setattr(main, "ENABLE_HSTS", True)
    assert anonymous.get("/").headers["strict-transport-security"] == \
        "max-age=31536000; includeSubDomains"


def test_docs_pages_get_their_own_policy():
    response = anonymous.get("/docs")
    assert response.status_code == 200
    assert "cdn.jsdelivr.net" in response.headers["content-security-policy"]
    assert "cdn.jsdelivr.net" not in anonymous.get("/status").headers["content-security-policy"]


@pytest.mark.parametrize("page", ["index.html", "status.html"])
def test_pages_have_no_inline_script_or_style(page):
    html = (ROOT / "app" / "static" / page).read_text()
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html), "inline <script>"
    assert "<style" not in html
    assert not re.search(r"\sstyle=", html), "style attribute"
    assert not re.search(r"\son[a-z]+=", html), "inline event handler"


# ---------------------------------------------------- production settings
def test_docs_can_be_turned_off(tmp_path):
    """ENABLE_DOCS is read when the app starts, so this runs in a new process."""
    code = (
        "from fastapi.testclient import TestClient\n"
        "from app.main import app\n"
        "c = TestClient(app)\n"
        "print([c.get(p).status_code for p in ('/docs', '/redoc', '/openapi.json', '/status')])\n"
    )
    env = {**os.environ, "ENABLE_DOCS": "false", "CHECKER_ENABLED": "false",
           "SITEPULSE_DB_PATH": str(tmp_path / "docs.db")}
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "[404, 404, 404, 200]"   # after the logs


def test_docs_are_on_by_default():
    assert anonymous.get("/openapi.json").status_code == 200
