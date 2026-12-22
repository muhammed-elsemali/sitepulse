"""Tests for the public status page and its static files."""

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_status_page_is_html():
    response = client.get("/status")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "/static/js/status.js" in response.text
    assert "/static/css/status.css" in response.text


def test_status_css_is_served():
    response = client.get("/static/css/status.css")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/css")


def test_status_js_is_served():
    response = client.get("/static/js/status.js")
    assert response.status_code == 200
    assert "javascript" in response.headers["content-type"]


def test_status_js_never_uses_innerhtml():
    # Values from the API must be written with textContent only.
    assert "innerHTML" not in client.get("/static/js/status.js").text


def test_unknown_static_file_is_404():
    assert client.get("/static/does-not-exist.js").status_code == 404
