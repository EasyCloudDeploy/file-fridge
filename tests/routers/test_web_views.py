"""Regression tests for HTML web routes (Starlette 1.x TemplateResponse signature)."""

import pytest
from fastapi.testclient import TestClient

# Routes registered via TEMPLATE_ROUTES in app/routers/web/views.py
STATIC_WEB_ROUTES = [
    "/",
    "/files",
    "/paths",
    "/paths/new",
    "/stats",
    "/storage-locations",
    "/storage-locations/new",
    "/tags",
    "/migrations",
    "/notifiers",
    "/p2p",
    "/settings",
    "/login",
]


@pytest.mark.parametrize("path", STATIC_WEB_ROUTES)
def test_web_route_renders_html(client: TestClient, path: str):
    """Each static web route must return 200 HTML, not a TemplateResponse 500."""
    response = client.get(path)
    assert response.status_code == 200, response.text
    assert "text/html" in response.headers.get("content-type", "")
    assert "<!DOCTYPE html>" in response.text or "<html" in response.text.lower()


@pytest.mark.parametrize(
    ("path", "needle"),
    [
        ("/", "Dashboard"),
        ("/login", "login"),
        ("/files", "Files"),
        ("/settings", "Settings"),
    ],
)
def test_web_route_includes_expected_content(client: TestClient, path: str, needle: str):
    response = client.get(path)
    assert response.status_code == 200
    assert needle.lower() in response.text.lower()


def test_file_detail_route_renders(client: TestClient, file_inventory_factory):
    """Dynamic file detail page renders with inventory id in context."""
    file_inv = file_inventory_factory(path="/tmp/web_test/detail.txt", create_physical_file=True)
    response = client.get(f"/files/{file_inv.id}")
    assert response.status_code == 200
    assert "text/html" in response.headers.get("content-type", "")


def test_path_detail_route_renders(client: TestClient, monitored_path_factory):
    path = monitored_path_factory("web_test_path", "/tmp/web_test/path")
    response = client.get(f"/paths/{path.id}")
    assert response.status_code == 200
    assert "text/html" in response.headers.get("content-type", "")


def test_storage_location_detail_route_renders(client: TestClient, storage_location):
    response = client.get(f"/storage-locations/{storage_location.id}")
    assert response.status_code == 200
    assert "text/html" in response.headers.get("content-type", "")
