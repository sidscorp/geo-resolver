import json
import duckdb
import pytest
from tests.test_db import tmp_db
from geo_resolver import GeoResolver
from geo_resolver.errors import NoMatch, Ambiguous
from geo_resolver.models import replay
from geo_resolver.tools import ToolExecutor


def test_selection(tmp_db):
    with duckdb.connect(str(tmp_db / "divisions.duckdb")) as con:
        con.execute(
            "INSERT INTO division_areas SELECT 'd3',geom_wkb FROM division_areas WHERE division_id='d2'"
        )
    with GeoResolver(tmp_db, mode="direct") as r:
        with pytest.raises(Ambiguous) as err:
            r.resolve("Georgia", strict=True)
        assert len(err.value.candidates) == 2
        assert r.resolve("Georgia", selection=("division", "d2")).source_ids == ["d2"]
        assert r.resolve("Georgia", context="US").source_ids == ["d2"]
        state = r.resolve("Georgia, US", mode="auto", strict=True)
        assert state.query == "Georgia, US"
        assert state.source_ids == ["d2"]
        assert r.resolve("San Francisco, California").source_ids == ["d5"]
        with pytest.raises(NoMatch):
            r.resolve("Georgia, FR")
        assert r.reverse_geocode(37.75, -122.4)["id"] == "d5"
        assert r.reverse_geocode(32, -124)["id"] == "d1"
        with pytest.raises(ValueError):
            r.reverse_geocode(-122, 37)
        with pytest.raises(NoMatch):
            r.reverse_geocode(0, 0)
        assert (
            json.loads(
                ToolExecutor(r.db).execute("reverse_geocode", {"lat": 32, "lon": -124})
            )["id"]
            == "d1"
        )
        result = r.resolve("within 1 km of Exploratorium")
        assert replay(
            result.provenance,
            lambda source, id: r.db.search_pois("Exploratorium")[0].geometry,
        ).equals(result.geometry)
