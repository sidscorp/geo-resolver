from tests.test_db import tmp_db
from geo_resolver import GeoResolver
from geo_resolver.models import ResolverResult
from shapely import from_wkb, from_wkt
from shapely.geometry import box, MultiPolygon
import duckdb, threading, pytest, subprocess, sys
from unittest.mock import patch


def test_formats(tmp_db):
    geom = MultiPolygon([box(0, 0, 3, 3).difference(box(1, 1, 2, 2)), box(4, 4, 5, 5)])
    r = ResolverResult("q", geom)
    assert from_wkb(r.wkb).equals(geom) and from_wkt(r.wkt).equals(geom)
    with duckdb.connect() as con:
        con.execute("LOAD spatial")
        for rel in ("intersects", "covers"):
            sql, params = r.predicate("pt", relation=rel)
            assert con.execute(
                "SELECT "
                + sql
                + " FROM (SELECT ST_Point(x,x) pt FROM (VALUES (0),(1.5),(4.5)) t(x))",
                params,
            ).fetchall() == [(True,), (False,), (True,)]
        with pytest.raises(ValueError):
            r.predicate("a;b")
        assert "%s,4326" in r.predicate("pt", "postgis")[0]
    raw = subprocess.check_output(
        [
            sys.executable,
            "-m",
            "geo_resolver.cli",
            "resolve",
            "California",
            "--data-dir",
            str(tmp_db),
            "--mode",
            "direct",
            "--format",
            "wkb",
        ]
    )
    assert from_wkb(raw).wkb == raw


def test_batch(tmp_db):
    with (
        GeoResolver(tmp_db, mode="direct") as r,
        patch.object(r, "resolve", wraps=r.resolve) as fn,
    ):
        rows = r.resolve_batch(["California", "missing", None, "California"], workers=2)
        assert [o.status for o in rows] == ["ok", "no_match", "invalid_request", "ok"]
        assert fn.call_count == 2 and rows[-1].duplicate
        cancel = threading.Event()
        cancel.set()
        assert r.resolve_batch(["California"], cancel=cancel)[0].status == "cancelled"
        with pytest.raises(ValueError):
            r.resolve_batch(["a", "b"], limit=1)


def test_tables(tmp_db):
    pl = pytest.importorskip("polars")
    gpd = pytest.importorskip("geopandas")
    with GeoResolver(tmp_db, mode="direct") as r:
        data = {"q": ["California", "missing", None, "California"]}
        p = r.enrich(pl.DataFrame(data), "q", metadata=True)
        g = r.enrich(gpd.GeoDataFrame(data, index=[8, 6, 4, 2]), "q")
        assert g.index.tolist() == [8, 6, 4, 2] and g.crs.to_epsg() == 4326
        assert p["geo_status"].to_list() == list(g.geo_status)
        assert from_wkb(p["geo_geometry"][0]).equals(g.geometry.iloc[0])
