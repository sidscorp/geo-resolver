import pytest
import duckdb
from tests.test_db import tmp_db
from geo_resolver.data.snapshot import active, install, pack, metadata
from geo_resolver.data.build import build, build_divisions, build_features
from geo_resolver.data.download import raw_dir, DEFAULT_RELEASE
from geo_resolver import GeoResolver
from geo_resolver.errors import NoMatch


def test_build(tmp_path):
    raw = raw_dir(tmp_path, DEFAULT_RELEASE)
    raw.mkdir(parents=True)
    with duckdb.connect() as con:
        con.execute("LOAD spatial")
        con.execute(
            f"""COPY (SELECT 'x' id, {{'primary':'Test','common':{{'en':'Test'}}}} AS names,'country' subtype,'US' country,'CA' region, 1 population,{{'prominence':1}} cartography, 'p' parent_division_id,'Q1' wikidata) TO '{raw}/division.parquet' (FORMAT parquet)"""
        )
        con.execute(
            f"COPY (SELECT 'x' division_id,true is_land,ST_MakeEnvelope(0,0,1,1) geometry) TO '{raw}/division_area.parquet' (FORMAT parquet)"
        )
    info = build(tmp_path, DEFAULT_RELEASE, ["divisions"])
    with pytest.raises(FileNotFoundError):
        build(tmp_path, "2025-01-01.0", ["divisions"])
    with pytest.raises(FileNotFoundError):
        build(tmp_path, DEFAULT_RELEASE, ["divisions", "places"])
    assert metadata(active(tmp_path)) == info
    with GeoResolver(tmp_path, mode="direct") as r:
        assert r.resolve("Test").source_ids == ["x"]


def test_country_water_extent(tmp_path):
    with duckdb.connect() as con:
        con.execute("LOAD spatial")
        con.execute(f"""
            COPY (SELECT 'gb' id, {{'primary':'United Kingdom','common':{{'en':'United Kingdom'}}}} AS names,
                         'country' subtype, 'GB' country, NULL region, 1 population,
                         {{'prominence':1}} cartography, NULL parent_division_id, NULL wikidata)
            TO '{tmp_path}/division.parquet' (FORMAT parquet)
        """)
        con.execute(f"""
            COPY (SELECT 'gb' division_id, true is_land, false is_territorial,
                         ST_MakeEnvelope(0,0,1,1) geometry
                  UNION ALL SELECT 'gb', false, true, ST_MakeEnvelope(0,0,2,2))
            TO '{tmp_path}/division_area.parquet' (FORMAT parquet)
        """)
        con.execute(f"""
            COPY (SELECT id, {{'primary':'Bay','common':{{'en':'Bay'}}}} AS names, 'bay' AS class,
                         NULL wikidata, ST_MakeEnvelope(x,0.5,x+0.1,0.6) geometry
                  FROM (VALUES ('inside',1.5), ('outside',2.5)) AS features(id,x))
            TO '{tmp_path}/water.parquet' (FORMAT parquet)
        """)
    build_divisions(tmp_path)
    build_features(tmp_path)
    with GeoResolver(tmp_path, mode="direct") as r:
        assert r.resolve("United Kingdom").geometry.bounds == (0, 0, 1, 1)
        assert r.db.reverse_geocode(0.5, 1.5) is None
        for context in ("GB", "United Kingdom"):
            matches = r.db.search_water_features("Bay", context=context)
            assert [feature.id for feature in matches] == ["inside"]


def test_us_pack_respects_out_of_coverage_country_codes(tmp_db):
    with duckdb.connect(str(tmp_db / "divisions.duckdb")) as con:
        con.execute("""
            INSERT INTO divisions VALUES
            ('nj', 'Newark', NULL, 'locality', 'US', 'US-NJ', NULL, NULL),
            ('ca', 'Newark', NULL, 'locality', 'US', 'US-CA', NULL, NULL)
        """)
        con.execute("""
            INSERT INTO division_areas
            SELECT 'nj', geom_wkb FROM division_areas WHERE division_id='d2'
            UNION ALL SELECT 'ca', geom_wkb FROM division_areas WHERE division_id='d5'
        """)
    target = tmp_db / "us"
    pack(tmp_db, target, "us")
    with GeoResolver(target, mode="direct") as r:
        assert r.resolve("Newark, NJ").source_ids == ["nj"]
        assert r.resolve("Newark, US-CA").source_ids == ["ca"]
        for code in ("CA", "ca", "XK"):
            with pytest.raises(NoMatch):
                r.resolve(f"Newark, {code}")


@pytest.mark.parametrize("preset", ["us", "lite"])
def test_pack(tmp_db, preset):
    out = tmp_db / "pack"
    dest = tmp_db / "install"
    assert metadata(tmp_db)["schema"] == 0
    for _ in range(2):
        info = pack(tmp_db, out, preset)
        print(preset, (active(out) / "divisions.duckdb").stat().st_size)
    with pytest.raises(ValueError):
        install(out, dest, "bad")
    install(out, dest, info["fingerprint"])
    with GeoResolver(dest, mode="direct") as r:
        assert r.resolve("California").geometry.area == pytest.approx(100)
        with pytest.raises(NoMatch):
            r.resolve("France")
