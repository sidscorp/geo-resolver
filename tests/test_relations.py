import json
import pytest, duckdb
from shapely.geometry import box, Point, LineString, Polygon, MultiPolygon, shape
from tests.test_db import tmp_db
from geo_resolver import GeoResolver, ResolverResult
from geo_resolver.data.build import build_roads
from geo_resolver.errors import Ambiguous
from geo_resolver.routes import Unsupported
from geo_resolver.models import replay, FeatureSet
from geo_resolver.tools import ToolExecutor


def ids(data):
    return [f["id"] for f in data.features]


def test_relations(tmp_db):
    with duckdb.connect(str(tmp_db / "divisions.duckdb")) as c:
        c.execute("ALTER TABLE divisions ADD parent_division_id VARCHAR")
        for i in range(9):
            c.execute(
                "INSERT INTO divisions VALUES (?, 'County',NULL,'county','US',NULL,NULL,NULL,'d1')",
                [str(i)],
            )
            c.execute(
                "INSERT INTO division_areas VALUES (?,?)",
                [str(i), box(i, 0, i + 1, 1).wkb],
            )
        c.execute(
            "INSERT INTO divisions VALUES ('mx','Mexico',NULL,'country','MX',NULL,NULL,NULL,NULL)"
        )
        c.execute(
            "INSERT INTO division_areas VALUES ('mx',?)", [box(-124, 31, -114, 32).wkb]
        )
    with duckdb.connect(str(tmp_db / "features.duckdb")) as c:
        c.execute(
            "INSERT INTO land_use_features VALUES ('cross','cross',NULL,'park','park',?,'Polygon',NULL)",
            [box(-122.6, 37.75, -122.48, 37.8).wkb],
        )
    with GeoResolver(tmp_db, mode="direct") as r:
        assert ids(
            r.collection("bordering", source_id="mx", subtype="region", country="US")
        ) == ["d1"]
        first = r.db.list_children("d1", limit=3)
        second = r.db.list_children("d1", offset=3)
        assert first.truncated and ids(first) + ids(second) == list("012345678")
        assert ids(r.db.within("d5", "park")) == ["lu1"]
        assert ids(r.db.within("d5", "park", relation="intersects")) == ["cross", "lu1"]
        assert ids(r.db.nearest(37.8, -122.4, 1, category="museum")) == ["p1"]
        data = json.loads(
            ToolExecutor(r.db).execute("list_children", {"parent_id": "d1"})
        )
        assert len(data["features"]) == 9
        gpd = pytest.importorskip("geopandas")
        pytest.importorskip("pyarrow")
        for item in (first, FeatureSet([])):
            path = tmp_db / "data.parquet"
            item.to_parquet(path)
            frame = gpd.read_parquet(path)
            assert len(frame) == len(item.features) and frame.crs
            for g, f in zip(frame.geometry, item.features):
                assert g.equals(shape(f["geometry"]))


def test_road(tmp_db):
    with GeoResolver(tmp_db, mode="direct") as r:
        args = dict(distance_km=1, start=[0, 0], end=[2, 0], alias="I-95")
        with pytest.raises(Unsupported):
            r.corridor(**args)
        with duckdb.connect() as c:
            c.execute("LOAD spatial")
            c.execute(
                "CREATE TABLE segments(id VARCHAR, geometry GEOMETRY,names JSON,routes JSON,subclass_rules JSON)"
            )
            for i, line in enumerate(
                [[(0, 0), (1, 1)], [(1, 1), (2, 0)], [(0, 0), (2, 0)], [(3, 3), (4, 4)]]
            ):
                c.execute(
                    "INSERT INTO segments VALUES (?,ST_GeomFromWKB(?),?,?,?)",
                    [
                        str(i),
                        LineString(line).wkb,
                        '{"primary":"Highway"}',
                        '[{"ref":"I-95"}]',
                        '["ramp"]' if i == 2 else "[]",
                    ],
                )
            c.execute(f"COPY segments TO '{tmp_db}/segment.parquet' (FORMAT PARQUET)")
        build_roads(tmp_db)
        result = r.corridor(**args)
        assert result.source_ids == ["0", "1"] and result.geometry.covers(Point(1, 1))
        assert replay(result.provenance, None).equals(result.geometry)
        with pytest.raises(Ambiguous):
            r.corridor(**{**args, "end": [4, 4]})
        assert r.corridor(
            distance_km=1, start=[0, 0], end=[2, 0], straight=True
        ).geometry.covers(Point(1, 0))


@pytest.mark.parametrize("system,level", [("h3", 5), ("s2", 9)])
def test_cells(system, level):
    pytest.importorskip("h3" if system == "h3" else "s2sphere")
    g = box(0, 0, 1, 1).difference(box(0.2, 0.2, 0.8, 0.8))
    r = ResolverResult("x", MultiPolygon([g, box(2, 2, 3, 3)]))
    result = r.cells(system, level)
    assert result and result == sorted(set(result))
    with pytest.raises(ValueError):
        r.cells(system, level, 1)
    with pytest.raises(ValueError):
        r.cells(system, 31)
    dateline = ResolverResult("x", Polygon([(179, 0), (-179, 0), (-179, 1), (179, 1)]))
    assert dateline.cells(system, level)
