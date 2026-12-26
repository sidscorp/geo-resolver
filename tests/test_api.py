import json
from unittest.mock import patch, MagicMock

import pytest
from shapely.geometry import box

from geo_resolver.models import ResolverResult
from tests.test_db import tmp_db


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from geo_resolver.api.main import app

    return TestClient(app)


@pytest.fixture
def mock_resolver():
    resolver = MagicMock()
    geom = box(0, 0, 1, 1)
    resolver.resolve.return_value = ResolverResult(
        query="test query",
        geometry=geom,
        steps=[{"tool": "search_places", "message": "Searching..."}],
    )
    return resolver


def test_health(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_resolve(client, mock_resolver):
    with patch("geo_resolver.api.routes.get_resolver", return_value=mock_resolver):
        resp = client.post("/api/resolve", json={"query": "test query"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["query"] == "test query"
    assert data["geojson"]["type"] == "Feature"
    assert data["area_km2"] > 0
    assert isinstance(data["bounds"], list)
    assert len(data["bounds"]) == 4


def test_resolve_empty_query(client):
    resp = client.post("/api/resolve", json={"query": ""})
    assert resp.status_code == 422


def test_resolve_500_hides_exception_details(client):
    bad_resolver = MagicMock()
    bad_resolver.resolve.side_effect = RuntimeError("secret database credentials xyz")

    with patch("geo_resolver.api.routes.get_resolver", return_value=bad_resolver):
        resp = client.post("/api/resolve", json={"query": "test query"})
    assert resp.status_code == 500
    assert "secret" not in resp.text
    assert "Internal server error" in resp.json()["detail"]


def test_resolve_stream(client, mock_resolver):
    with patch("geo_resolver.api.routes.get_resolver", return_value=mock_resolver):
        resp = client.post("/api/resolve/stream", json={"query": "test query"})
    assert resp.status_code == 200
    # SSE response should contain event data
    text = resp.text
    assert "event:" in text or "data:" in text


def test_simplification_replays_delivered_boundary():
    from shapely.geometry import Point, shape
    from geo_resolver.api.routes import payload
    from geo_resolver.models import ResolverResult, replay

    original = Point(0, 0).buffer(1)
    source = dict(op="source", source="division", id="d1")
    result = ResolverResult("fixture", original, provenance=source)
    data = payload(result, 0.1)
    delivered = shape(data["geojson"]["geometry"])
    props = data["geojson"]["properties"]
    assert props["source_ids"] == ["d1"]
    assert not delivered.equals(original)
    assert replay(props["provenance"], lambda *_: original).equals_exact(delivered, 0)
    assert payload(result, 0)["geojson"]["properties"]["provenance"] == source


def test_aggregate_only(monkeypatch, tmp_path):
    import threading
    from geo_resolver.api import usage_tracker as tracker

    monkeypatch.setattr(tracker, "_local", threading.local())
    monkeypatch.setattr(tracker, "_DB_PATH", str(tmp_path / "usage.db"))
    monkeypatch.delenv("GEO_RESOLVER_RECORD_QUERIES", raising=False)
    tracker.log_request("private location", error="private location")
    assert tracker._get_conn().execute(
        "SELECT query,error FROM requests"
    ).fetchone() == ("", "failed")
    monkeypatch.setenv("GEO_RESOLVER_RECORD_QUERIES", "1")
    tracker.log_request("private location")
    stats = tracker.get_stats()
    assert stats["total_requests"] == 2 and "private location" not in str(stats)


def test_interleaved(client, tmp_db):
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit_event = None
    from concurrent.futures import ThreadPoolExecutor
    from geo_resolver import GeoResolver

    with (
        GeoResolver(data_dir=str(tmp_db), mode="direct") as real,
        patch("geo_resolver.api.routes.get_resolver", return_value=real),
    ):

        def request(i):
            path = "/api/resolve" + ("/stream" if i % 2 else "")
            for bad in [{"query": " "}, {"query": "x", "mode": "invalid"}]:
                assert client.post(path, json=bad).status_code == 422
            miss = client.post(path, json={"query": "Missing"})
            assert "no_match" in miss.text and miss.status_code == (
                200 if i % 2 else 404
            )
            query = ["California", "Lake Merritt", "Exploratorium"][i % 3]
            response = client.post(path, json={"query": query})
            data = (
                json.loads(response.text.split("event: result")[1].split("data: ")[1])
                if i % 2
                else response.json()
            )
            assert query in str(data["steps"])
            assert data["bounds"][0] == pytest.approx(
                [-124, -122.5, -122.4][i % 3], abs=0.01
            )

        with client, ThreadPoolExecutor(3) as pool:
            list(pool.map(request, range(6)))
