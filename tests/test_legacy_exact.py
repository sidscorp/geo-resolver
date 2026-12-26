"""Regression tests for the legacy-schema exact-lookup fast path.

Legacy (schema 0) DuckDBs have no norm/norm_en columns but do carry ART
indexes on the raw name/name_en columns. Exact searches therefore stage
from cheapest to richest: the indexed raw-equality probe (the predicate
main used before normalization existed), then a lower() case-folding probe
for case variants, then the computed lower(nfc_normalize(...)) form for
non-ASCII queries the probes missed (for pure-ASCII queries it cannot
match rows the probes missed), and finally the ILIKE substring scan.
This keeps case-insensitive and Unicode-form matching, the substring
fallback, result ordering and IDs, and schema-2 normalized-index behavior
intact while avoiding per-row normalization scans.

The fixtures here build tiny real DuckDB files with the same shapes and
indexes as the production legacy databases, so ordering, IDs, Unicode
handling and the schema-2 normalized-index behavior are all exercised
for real. Requires the DuckDB spatial extension (downloaded on first
use by PlaceDB).
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb
import pytest
from shapely import wkb as shapely_wkb
from shapely.geometry import Point, box

from geo_resolver.db import PlaceDB

# Same name in composed (NFC) and decomposed (NFD) Unicode forms.
NFC_CAFE = "caf\u00e9"
NFD_CAFE = "cafe\u0301"

RAW_EXACT_PREDICATE = "(name = $exact_name OR name_en = $exact_name)"
CASE_PROBE_PREDICATE = (
    "(lower(name) = lower($exact_name) OR lower(name_en) = lower($exact_name))"
)

DIVISION_ROWS = [
    # id, name, name_en, subtype, country, region, parent, wikidata, population, prominence
    ("div-ca", "California", "California", "region", "US", "US-CA", None, "Q99", 38965193, 100),
    ("div-ca-ky", "California", None, "locality", "US", "US-KY", None, None, 500, 10),
    # Case variant: matches the computed normalized form only, never raw equality.
    ("div-ca-alt", "CALIFORNIA", None, "locality", "US", "US-CA", None, None, 10, 1),
    ("div-cafe-nfc", NFC_CAFE, None, "locality", "US", "US-CA", None, None, 100, 5),
    ("div-cafe-nfd", NFD_CAFE, None, "locality", "US", "US-CA", None, None, 90, 4),
    ("div-springfield", "Springfield", "Springfield", "locality", "US", "US-IL", None, None, 1000, 5),
]

POI_ROWS = [
    # id, name, name_en, category, confidence, country, region, locality
    ("poi-eiffel", "Tour Eiffel", "Eiffel Tower", "sights", 0.9, "FR", "\u00cele-de-France", "Paris"),
    ("poi-eiffel-vegas", "Eiffel Tower", "Eiffel Tower", "sights", 0.7, "US", "NV", "Las Vegas"),
    ("poi-eiffel-typos", "EIFFEL TOWER", None, "sights", 0.5, "US", "TN", "Paris"),
]


def _poly_wkb():
    return shapely_wkb.dumps(box(-120.3, 38.8, -119.8, 39.3))


def _point_wkb():
    return shapely_wkb.dumps(Point(2.2945, 48.8584))


def _index(con, table, columns):
    for column in columns:
        con.execute(f"CREATE INDEX idx_{table}_{column} ON {table}({column})")


def _build_legacy_db(directory: Path):
    """Mimic the production legacy (schema 0) databases: raw name columns
    with ART indexes, no norm/norm_en, no envelope columns."""
    con = duckdb.connect(str(directory / "divisions.duckdb"))
    con.execute(
        """
        CREATE TABLE divisions (
            id VARCHAR, name VARCHAR, name_en VARCHAR, subtype VARCHAR,
            country VARCHAR, region VARCHAR, parent_division_id VARCHAR,
            wikidata VARCHAR, population BIGINT, prominence BIGINT
        )
        """
    )
    con.executemany(
        "INSERT INTO divisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        DIVISION_ROWS,
    )
    con.execute("CREATE TABLE division_areas (division_id VARCHAR, geom_wkb BLOB)")
    con.execute("INSERT INTO division_areas VALUES ('div-ca', ?)", [_poly_wkb()])
    _index(con, "divisions", ["name", "name_en", "subtype", "country"])
    con.close()

    con = duckdb.connect(str(directory / "places.duckdb"))
    con.execute(
        """
        CREATE TABLE places (
            id VARCHAR, name VARCHAR, name_en VARCHAR, category VARCHAR,
            geom_wkb BLOB, confidence DOUBLE, country VARCHAR,
            region VARCHAR, locality VARCHAR
        )
        """
    )
    con.executemany(
        "INSERT INTO places VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(pid, name, name_en, cat, _point_wkb(), conf, c, r, loc)
         for pid, name, name_en, cat, conf, c, r, loc in POI_ROWS],
    )
    _index(con, "places", ["name", "name_en"])
    con.close()

    con = duckdb.connect(str(directory / "features.duckdb"))
    con.execute(
        "CREATE TABLE water_features ("
        "id VARCHAR, name VARCHAR, name_en VARCHAR, class VARCHAR, "
        "geom_wkb BLOB, geom_type VARCHAR, wikidata VARCHAR)"
    )
    con.execute(
        "INSERT INTO water_features VALUES "
        "('feat-tahoe', 'Lake Tahoe', 'Lake Tahoe', 'lake', ?, 'Polygon', 'Q188287'),"
        "('feat-tahoe-alt', 'LAKE TAHOE', NULL, 'lake', ?, 'Polygon', NULL)",
        [_poly_wkb(), _poly_wkb()],
    )
    con.execute(
        "CREATE TABLE land_features ("
        "id VARCHAR, name VARCHAR, name_en VARCHAR, class VARCHAR, "
        "geom_wkb BLOB, geom_type VARCHAR, wikidata VARCHAR, elevation DOUBLE)"
    )
    con.execute(
        "INSERT INTO land_features VALUES "
        "('feat-rainier', 'Mount Rainier', 'Mount Rainier', 'peak', ?, 'Polygon', 'Q214244', 4392.0)",
        [_poly_wkb()],
    )
    con.execute(
        "CREATE TABLE land_use_features ("
        "id VARCHAR, name VARCHAR, name_en VARCHAR, subtype VARCHAR, "
        "geom_wkb BLOB, geom_type VARCHAR, wikidata VARCHAR)"
    )
    con.execute(
        "INSERT INTO land_use_features VALUES "
        "('feat-central-park', 'Central Park', 'Central Park', 'park', ?, 'Polygon', 'Q160402')",
        [_poly_wkb()],
    )
    for table in ("water_features", "land_features", "land_use_features"):
        _index(con, table, ["name", "name_en"])
    con.close()


def _build_schema2_divisions(directory: Path):
    """Schema-2 divisions: norm/norm_en columns built like data/build.py,
    with indexes on the normalized columns."""
    con = duckdb.connect(str(directory / "divisions.duckdb"))
    con.execute(
        """
        CREATE TABLE divisions (
            id VARCHAR, name VARCHAR, name_en VARCHAR, subtype VARCHAR,
            country VARCHAR, region VARCHAR, parent_division_id VARCHAR,
            wikidata VARCHAR, population BIGINT, prominence BIGINT,
            norm VARCHAR, norm_en VARCHAR
        )
        """
    )
    con.executemany(
        "INSERT INTO divisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
        [
            ("div2-ca", "California", "California", "region", "US", "US-CA", None, "Q99", 38965193, 100),
            ("div2-ca-alt", "CALIFORNIA", None, "locality", "US", "US-CA", None, None, 10, 1),
            ("div2-cafe-nfd", NFD_CAFE, None, "locality", "US", "US-CA", None, None, 90, 4),
        ],
    )
    # Populate the normalized columns with the same SQL the builder uses.
    con.execute(
        "UPDATE divisions SET norm = lower(nfc_normalize(name)), "
        "norm_en = lower(nfc_normalize(name_en))"
    )
    con.execute("CREATE TABLE division_areas (division_id VARCHAR, geom_wkb BLOB)")
    con.execute("INSERT INTO division_areas VALUES ('div2-ca', ?)", [_poly_wkb()])
    _index(con, "divisions", ["name", "name_en", "norm", "norm_en", "subtype", "country"])
    con.close()


def _build_unicode_only_divisions(directory: Path):
    """Legacy divisions whose only café row is stored in decomposed (NFD)
    form — composed queries must reach the computed nfc fallback."""
    con = duckdb.connect(str(directory / "divisions.duckdb"))
    con.execute(
        """
        CREATE TABLE divisions (
            id VARCHAR, name VARCHAR, name_en VARCHAR, subtype VARCHAR,
            country VARCHAR, region VARCHAR, population BIGINT, prominence BIGINT
        )
        """
    )
    con.execute(
        "INSERT INTO divisions VALUES ('div-nfd-only', ?, NULL, 'locality', 'US', 'US-CA', 90, 4)",
        [NFD_CAFE],
    )
    con.execute("CREATE TABLE division_areas (division_id VARCHAR, geom_wkb BLOB)")
    _index(con, "divisions", ["name", "name_en"])
    con.close()


@pytest.fixture(scope="module")
def legacy_db(tmp_path_factory):
    directory = tmp_path_factory.mktemp("legacy-data")
    _build_legacy_db(directory)
    db = PlaceDB(str(directory))
    yield db
    db.close()


@pytest.fixture(scope="module")
def unicode_legacy_db(tmp_path_factory):
    directory = tmp_path_factory.mktemp("legacy-unicode")
    _build_unicode_only_divisions(directory)
    db = PlaceDB(str(directory))
    yield db
    db.close()


@pytest.fixture(scope="module")
def schema2_db(tmp_path_factory):
    directory = tmp_path_factory.mktemp("schema2-data")
    _build_schema2_divisions(directory)
    db = PlaceDB(str(directory))
    yield db
    db.close()


def test_legacy_uses_probe_predicates_and_schema2_uses_norm(legacy_db, schema2_db):
    assert legacy_db.normalized == set()
    assert legacy_db.exact_probe("divisions") == RAW_EXACT_PREDICATE
    assert legacy_db.case_probe("divisions") == CASE_PROBE_PREDICATE
    assert "nfc_normalize(name)" in legacy_db.exact("divisions")

    assert "divisions" in schema2_db.normalized
    assert schema2_db.exact_probe("divisions") is None
    assert schema2_db.case_probe("divisions") is None
    assert "norm=" in schema2_db.exact("divisions")


def test_legacy_raw_exact_lookup_is_attempted_first(legacy_db):
    """A canonically-cased query is answered by the indexed raw-equality
    probe alone: raw-equal rows return without running the case probe, the
    computed normalization, or the substring scan — the same rows the
    pre-branch (main) exact stage returned."""
    places = legacy_db.search_places("California", limit=5)
    assert [p.id for p in places] == ["div-ca", "div-ca-ky"]


def test_legacy_ordering_and_ids_match_previous_behavior(legacy_db):
    """Same ordering keys as before: raw-equal rows first, then subtype
    rank, then prominence."""
    places = legacy_db.search_places("California", limit=5)
    assert places[0].name == "California"
    assert places[0].subtype == "region"
    assert places[1].subtype == "locality"
    assert places[1].id == "div-ca-ky"  # higher prominence than div-ca-alt
    # Geometry joined from division_areas for the region row.
    assert places[0].geometry is not None
    assert places[1].geometry is None  # no division_areas row for it


def test_legacy_case_insensitive_fallback_still_works(legacy_db):
    """Lowercase input misses raw equality; the lower() case probe must
    catch the case variants (ordered by subtype rank then prominence),
    reproducing the case-insensitive matching the computed stage provided."""
    places = legacy_db.search_places("california", limit=5)
    assert [p.id for p in places] == ["div-ca", "div-ca-ky", "div-ca-alt"]


def test_legacy_unicode_composed_and_decomposed_fallback(legacy_db, unicode_legacy_db):
    """Uppercase composed input misses raw equality and is caught by the
    case probe's lower() equality (the composed row); a composed query
    against decomposed-only data misses both probes and must be caught by
    the computed nfc fallback."""
    from unittest.mock import patch

    places = legacy_db.search_places("CAF\u00c9", limit=5)
    assert [p.id for p in places] == ["div-cafe-nfc"]

    with patch.object(unicode_legacy_db, "exact", wraps=unicode_legacy_db.exact) as computed:
        places = unicode_legacy_db.search_places("caf\u00e9", limit=5)
        assert [p.id for p in places] == ["div-nfd-only"]
        assert computed.call_count == 1  # probes missed: computed fallback ran


def test_legacy_computed_fallback_skipped_for_ascii_queries(legacy_db):
    """White-box: for pure-ASCII queries the computed normalized predicate is
    never built — the raw and case probes plus ILIKE cover them — while
    probe hits never reach it either."""
    from unittest.mock import patch

    with patch.object(legacy_db, "exact", wraps=legacy_db.exact) as computed:
        legacy_db.search_places("Eiffel Tower", limit=5)
        assert computed.call_count == 0  # ASCII miss: probes then ILIKE only
        legacy_db.search_places("California", limit=5)
        assert computed.call_count == 0  # raw probe hit
        legacy_db.search_places("CAF\u00c9", limit=5)
        assert computed.call_count == 0  # non-ASCII but case probe hit


def test_legacy_decomposed_exact_form_matches_raw(legacy_db):
    """Raw equality is form-sensitive: a decomposed query matches the
    decomposed row directly via the fast path (same result as the
    pre-branch raw-equality exact stage)."""
    places = legacy_db.search_places(NFD_CAFE, limit=5)
    assert [p.id for p in places] == ["div-cafe-nfd"]


def test_legacy_substring_fallback_still_works(legacy_db):
    places = legacy_db.search_places("Springfiel", limit=5)
    assert [p.id for p in places] == ["div-springfield"]


def test_legacy_pois_raw_probe_then_fallback(legacy_db):
    # Canonical casing: raw-equality hits, case-variant excluded from the
    # exact stage (same as the pre-branch behavior).
    pois = legacy_db.search_pois("Eiffel Tower", limit=5)
    assert [p.id for p in pois] == ["poi-eiffel", "poi-eiffel-vegas"]

    # Lowercase: case probe, confidence ordering preserved.
    pois = legacy_db.search_pois("eiffel tower", limit=5)
    assert [p.id for p in pois] == [
        "poi-eiffel",
        "poi-eiffel-vegas",
        "poi-eiffel-typos",
    ]


def test_legacy_features_raw_probe_then_fallback(legacy_db):
    water = legacy_db.search_water_features("Lake Tahoe", limit=5)
    assert [f.id for f in water] == ["feat-tahoe"]

    water = legacy_db.search_water_features("lake tahoe", limit=5)
    assert [f.id for f in water] == ["feat-tahoe", "feat-tahoe-alt"]

    land_use = legacy_db.search_land_use("Central Park", limit=5)
    assert [f.id for f in land_use] == ["feat-central-park"]

    land = legacy_db.search_land_features("Mount Rainier", limit=5)
    assert [f.id for f in land] == ["feat-rainier"]


def test_schema2_still_matches_through_norm_columns(schema2_db):
    """Schema-2 keeps the normalized-index behavior: case-variants match in
    the exact stage (unlike legacy), and decomposed data matches a composed
    query via norm."""
    places = schema2_db.search_places("California", limit=5)
    assert [p.id for p in places] == ["div2-ca", "div2-ca-alt"]

    places = schema2_db.search_places("caf\u00e9", limit=5)
    assert [p.id for p in places] == ["div2-cafe-nfd"]


def test_legacy_concurrent_searches_are_independent(legacy_db):
    """Independent cursors per query: concurrent searches on one PlaceDB
    each return their own correct results."""
    errors = []

    def run(query, expected):
        try:
            for _ in range(5):
                results = legacy_db.search_places(query, limit=5)
                assert [p.id for p in results] == expected
        except Exception as exc:  # pragma: no cover - failure reporting
            errors.append(exc)

    jobs = [
        ("California", ["div-ca", "div-ca-ky"]),
        ("california", ["div-ca", "div-ca-ky", "div-ca-alt"]),
        ("Springfield", ["div-springfield"]),
    ]
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = [pool.submit(run, q, expected) for q, expected in jobs]
        for future in futures:
            future.result()
    assert errors == []
