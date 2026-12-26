import json
import duckdb
import pytest
from tests.test_db import tmp_db
from geo_resolver import GeoResolver
from geo_resolver.errors import NoMatch, Ambiguous
from geo_resolver.models import replay
from geo_resolver.tools import ToolExecutor


def test_qualified_conjunction_without_model(tmp_db):
    with duckdb.connect(str(tmp_db / "divisions.duckdb")) as con:
        con.execute("""
            INSERT INTO divisions VALUES
            ('tt', 'Trinidad and Tobago', NULL, 'country', 'TT', NULL, NULL, NULL)
        """)
        con.execute("INSERT INTO division_areas SELECT 'tt', geom_wkb FROM division_areas WHERE division_id='d2'")
    with GeoResolver(tmp_db, mode="auto") as r:
        result = r.resolve("Trinidad and Tobago, TT")
        assert result.source_ids == ["tt"]
        assert result.query == "Trinidad and Tobago, TT"


def test_local_name_with_english_display(tmp_db):
    with duckdb.connect(str(tmp_db / "divisions.duckdb")) as con:
        con.execute("""
            INSERT INTO divisions VALUES
            ('de', 'Deutschland', 'Germany', 'country', 'DE', NULL, NULL, NULL),
            ('by', 'Bayern', 'Bavaria', 'region', 'DE', 'DE-BY', NULL, NULL)
        """)
        con.execute("INSERT INTO division_areas SELECT 'by', geom_wkb FROM division_areas WHERE division_id='d2'")
    with GeoResolver(tmp_db, mode="direct") as r:
        result = r.resolve("Bayern, Germany")
        assert result.source_ids == ["by"]
        assert result.alternatives[0]["name"] == "Bavaria"
        assert result.alternatives[0]["reason"] == "exact"
        with pytest.raises(NoMatch):
            r.resolve("Bayer, Germany")


def test_country_code_filters_features(tmp_db):
    with duckdb.connect(str(tmp_db / "divisions.duckdb")) as con:
        con.execute("""
            INSERT INTO divisions VALUES
            ('us', 'United States', NULL, 'country', 'US', NULL, NULL, NULL),
            ('gb', 'United Kingdom', NULL, 'country', 'GB', NULL, NULL, NULL)
        """)
        con.execute("""
            INSERT INTO division_areas
            SELECT 'us', geom_wkb FROM division_areas WHERE division_id='d1'
            UNION ALL SELECT 'gb', geom_wkb FROM division_areas WHERE division_id='d2'
        """)
    with GeoResolver(tmp_db, mode="direct") as r:
        for query in ("Lake Merritt", "Mount Diablo", "Golden Gate Park", "Exploratorium"):
            assert r.resolve(query, context="us").source_ids
            for country in ("GB", "ZZ", "CA"):
                with pytest.raises(NoMatch):
                    r.resolve(query, context=country)


def test_two_letter_locality_context(tmp_db):
    with duckdb.connect(str(tmp_db / "divisions.duckdb")) as con:
        con.execute("INSERT INTO divisions VALUES ('ho', 'Ho', NULL, 'locality', 'GH', NULL, NULL, NULL)")
        con.execute("INSERT INTO division_areas SELECT 'ho', geom_wkb FROM division_areas WHERE division_id='d5'")
    with duckdb.connect(str(tmp_db / "places.duckdb")) as con:
        con.execute("UPDATE places SET country='GH', locality='Ho'")
        con.execute("""
            INSERT INTO places SELECT 'p2', name, name_en, category, 1.0,
                                      'US', 'TX', 'Houston', geom_wkb FROM places
        """)
    with GeoResolver(tmp_db, mode="direct") as r:
        assert r.resolve("Golden Gate Park", context="Ho").source_ids == ["lu1"]
        assert r.resolve("Exploratorium", context="ho").source_ids == ["p1"]
        with pytest.raises(NoMatch):
            r.resolve("Lake Merritt", context="Ho")


def test_context_skips_higher_ranked_division_without_geometry(tmp_db):
    with duckdb.connect(str(tmp_db / "divisions.duckdb")) as con:
        con.execute("""
            INSERT INTO divisions VALUES
            ('missing', 'San Francisco', NULL, 'locality', 'US', 'US-CA', 0, 99)
        """)
    with GeoResolver(tmp_db, mode="direct") as r:
        assert r.db._resolve_context_geom("San Francisco") == r.db.area("d5")


def test_water_only_dataset(tmp_db):
    with duckdb.connect(str(tmp_db / "features.duckdb")) as con:
        con.execute("DROP TABLE land_features; DROP TABLE land_use_features")
    with GeoResolver(tmp_db, mode="auto") as r:
        assert r.resolve("Lake Merritt").source_ids == ["wf1"]
        assert r.resolve("California").source_ids == ["d1"]
        with pytest.raises(NoMatch):
            r.resolve("Golden Gate Park")
        with pytest.raises(FileNotFoundError):
            r.db.within("d1", "park")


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
