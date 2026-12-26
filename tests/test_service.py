import asyncio
import json
import os
import time
from unittest.mock import patch
import pytest
import httpx
from tests.test_db import tmp_db
from geo_resolver import GeoResolver, RemoteGeoResolver
from geo_resolver.remote import ServiceError
from geo_resolver.errors import NoMatch
from geo_resolver.api.main import app
from fastapi.testclient import TestClient


def test_controls(monkeypatch):
    from geo_resolver.api.routes import _recent

    _recent.clear()
    monkeypatch.setenv("GEO_SERVICE_KEY", "test")
    with TestClient(app) as c:
        assert c.get("/api/ready").status_code == 401
        c.headers["Authorization"] = "Bearer test"
        with patch(
            "geo_resolver.api.routes.get_resolver", side_effect=FileNotFoundError
        ):
            assert c.get("/api/ready").status_code == 503
        monkeypatch.setenv("GEO_DEADLINE_SECONDS", "0.01")
        with patch(
            "geo_resolver.api.routes.run", side_effect=lambda *_: time.sleep(0.05)
        ):
            assert c.post("/api/resolve", json={"query": "x"}).status_code == 504
        monkeypatch.setenv("GEO_REQUESTS_PER_MINUTE", "1")
        assert c.get("/api/health").status_code == 200
        assert c.get("/api/health").status_code == 429
    _recent.clear()


def test_service_key_requires_https(monkeypatch):
    monkeypatch.delenv("GEO_SERVICE_KEY", raising=False)
    with RemoteGeoResolver("http://localhost") as client:
        assert "authorization" not in client.client.headers
    with pytest.raises(ValueError, match="HTTPS"):
        RemoteGeoResolver("http://example.org", service_key="test")
    monkeypatch.setenv("GEO_SERVICE_KEY", "test")
    with pytest.raises(ValueError, match="HTTPS"):
        RemoteGeoResolver("http://example.org")
    with RemoteGeoResolver("https://example.org") as client:
        assert client.client.headers["authorization"] == "Bearer test"


def test_remote(tmp_db, monkeypatch):
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit_event = None
    monkeypatch.setenv("GEO_RESOLVER_DATA_DIR", str(tmp_db / "empty"))
    with (
        GeoResolver(tmp_db, mode="direct") as local,
        patch("geo_resolver.api.routes.get_resolver", return_value=local),
        TestClient(app) as c,
    ):

        def handler(req):
            if b"quota" in req.content:
                return httpx.Response(429)
            if b"timeout" in req.content:
                raise httpx.ReadTimeout("timeout")
            resp = c.post(req.url.path, json=json.loads(req.content))
            return httpx.Response(resp.status_code, content=resp.content)

        with RemoteGeoResolver(
            "https://example.org", transport=httpx.MockTransport(handler)
        ) as r:
            t = time.perf_counter()
            assert r.resolve("California").source_ids == ["d1"]
            print("fixture seconds", time.perf_counter() - t)
            steps = []
            assert (
                r.resolve("California", on_step=steps.append).source_ids == ["d1"]
                and steps
            )
            assert r.reverse_geocode(32, -124)["id"] == "d1"
            with pytest.raises(NoMatch):
                r.resolve("missing")
            with pytest.raises(TimeoutError):
                r.resolve("timeout")
            with pytest.raises(ServiceError) as e:
                r.resolve("quota")
            assert e.value.code == 429


def test_mcp(tmp_db):
    pytest.importorskip("mcp")
    import duckdb, sys
    from shapely.geometry import Point
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    with duckdb.connect(str(tmp_db / "divisions.duckdb")) as con:
        con.execute(
            "INSERT INTO division_areas VALUES ('d3',?)",
            [Point(0, 0).buffer(1, quad_segs=500).wkb],
        )
        con.execute("""
            INSERT INTO divisions
            SELECT 's' || i, 'Springfield', NULL, 'locality', 'US',
                   CASE WHEN i = 6 THEN 'US-CA' ELSE 'US-GA' END, 100, 10-i
            FROM range(1, 7) AS t(i)
        """)
        con.execute("""
            INSERT INTO division_areas
            SELECT 's' || i, geom_wkb FROM range(1, 7) AS t(i), division_areas
            WHERE division_id = 'd5'
        """)
        con.execute("""
            INSERT INTO divisions VALUES
            ('tt', 'Trinidad and Tobago', NULL, 'country', 'TT', NULL, NULL, NULL)
        """)
        con.execute("INSERT INTO division_areas SELECT 'tt', geom_wkb FROM division_areas WHERE division_id='d2'")

    async def check():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "geo_resolver.cli", "mcp", "--data-dir", str(tmp_db)],
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            assert len((await client.list_tools()).tools) >= 4

            async def call(name, **args):
                result = await client.call_tool(name, args)
                assert not result.isError, result.content
                return result.structuredContent

            assert (await call("resolve", query="California"))["type"] == "Feature"
            ambiguous = await call("resolve", query="Georgia")
            assert ambiguous["code"] == "ambiguous"
            state = next(c for c in ambiguous["candidates"] if c["id"] == "d2")
            chosen = await call(
                "resolve", query="Georgia", selection=[state["source"], state["id"]]
            )
            assert chosen["properties"]["source_ids"] == ["d2"]
            query = "Springfield"
            filtered = await call("candidates", query=query, context="California")
            candidate, = filtered["candidates"]
            selection = [candidate["source"], candidate["id"]]
            assert selection == ["division", "s6"]
            miss = await call("resolve", query=query, selection=selection)
            assert miss["code"] == "no_match"
            for mode in ("direct", "auto"):
                chosen = await call(
                    "resolve", query=query, mode=mode, context="California", selection=selection
                )
                assert chosen["properties"]["source_ids"] == ["s6"]
            invalid = await call("resolve", query=query, mode="llm", context="California")
            assert invalid["code"] == "invalid_request"
            scoped = dict(query="Northern Trinidad and Tobago", context="TT")
            listed = await call("candidates", **scoped)
            candidate, = listed["candidates"]
            selection = [candidate["source"], candidate["id"]]
            direct = await call("resolve", mode="direct", selection=selection, **scoped)
            auto = await call("resolve", mode="auto", selection=selection, **scoped)
            assert auto["properties"]["source_ids"] == ["tt"]
            assert auto["properties"]["provenance"]["op"] == "directional_subset"
            assert auto["geometry"] == direct["geometry"]
            data = await call("resolve", query="Georgia", strict=False)
            assert (await call("geometry", handle=data["handle"]))["chunk"]

    asyncio.run(check())


def test_stream_disconnect(monkeypatch):
    from geo_resolver.api import routes
    import threading

    stop = threading.Event()
    released = threading.Event()

    def fake(req, step):
        step({"progress": 1})
        assert stop.wait(2)
        try:
            step({"progress": 2})
        except TimeoutError:
            released.set()
            raise

    monkeypatch.setattr(routes, "run", fake)
    capacity = threading.BoundedSemaphore(1)
    monkeypatch.setattr(routes, "_resolve_semaphore", capacity)

    async def check():
        response = await routes.resolve_stream(routes.ResolveRequest(query="test"))
        assert (await anext(response.body_iterator))["event"] == "step"
        await response.body_iterator.aclose()
        stop.set()
        assert await asyncio.to_thread(capacity.acquire, True, 2)
        assert released.is_set()

    asyncio.run(check())


def test_spatial_http(tmp_db):
    with (
        GeoResolver(tmp_db, mode="direct") as r,
        patch("geo_resolver.api.routes.get_resolver", return_value=r),
        TestClient(app) as c,
    ):
        assert c.get("/v1/api/ready").status_code == 200
        assert c.post(
            "/v1/api/batch", json={"queries": ["California", "California", None]}
        ).json()[1]["duplicate"]
        params = {"source_id": "d5", "category": "park"}
        data = c.post(
            "/v1/api/collection", json={"method": "within", "params": params}
        ).json()
        assert data == json.loads(json.dumps(r.collection("within", **params).geojson))
        assert (
            c.post(
                "/v1/api/corridor",
                json={
                    "distance_km": 1,
                    "alias": "I-95",
                    "start": [0, 0],
                    "end": [1, 1],
                },
            ).json()["detail"]
            == "unsupported_route"
        )
