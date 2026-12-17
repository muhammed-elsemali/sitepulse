"""Tests for the landing page, the shared CSS and the favicon."""

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_landing_page_is_html():
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    html = response.text
    assert "Know the second your site goes down." in html
    assert 'property="og:title"' in html and 'property="og:description"' in html
    assert 'name="description"' in html and 'name="theme-color"' in html


@pytest.mark.parametrize("path, content_type", [
    ("/static/css/base.css", "text/css"),
    ("/static/css/landing.css", "text/css"),
    ("/static/js/landing.js", "javascript"),
    ("/static/favicon.svg", "image/svg+xml"),
])
def test_landing_assets_are_served(path, content_type):
    response = client.get(path)
    assert response.status_code == 200
    assert content_type in response.headers["content-type"]


@pytest.mark.parametrize("page", ["/", "/status"])
def test_pages_load_base_css_first_and_the_favicon(page):
    html = client.get(page).text
    assert html.index("/static/css/base.css") < html.index("/static/css/", html.index("base.css") + 1)
    assert 'href="/static/favicon.svg"' in html


def test_landing_js_never_uses_innerhtml():
    assert "innerHTML" not in client.get("/static/js/landing.js").text


def test_landing_page_is_not_in_the_api_schema():
    paths = client.get("/openapi.json").json()["paths"]
    assert "/" not in paths and "/status" not in paths
