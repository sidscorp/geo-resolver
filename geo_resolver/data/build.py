"""Convert downloaded parquet files into indexed DuckDB databases."""

import logging
import os
import duckdb

logger = logging.getLogger(__name__)

DATA_DIR = os.environ.get(
    "GEO_RESOLVER_DATA_DIR", os.path.expanduser("~/.geo-resolver/data")
)


def _source(con, path):
    fields = dict(
        (r[0], r[1])
        for r in con.execute(
            "DESCRIBE SELECT * FROM read_parquet(?)", [str(path)]
        ).fetchall()
    )
    projection = (
        "* REPLACE(ST_GeomFromWKB(geometry) AS geometry)"
        if fields.get("geometry") == "BLOB"
        else "*"
    )
    escaped = str(path).replace("'", "''")
    return f"(SELECT {projection} FROM read_parquet('{escaped}'))"


def build_divisions(directory):
    """Build divisions.duckdb from division parquet files."""
    db_path = os.path.join(directory, "divisions.duckdb")
    division_path = os.path.join(directory, "division.parquet")
    division_area_path = os.path.join(directory, "division_area.parquet")

    for f in [division_path, division_area_path]:
        if not os.path.exists(f):
            logger.warning("Missing %s, skipping divisions build", f)
            return

    con = duckdb.connect(db_path)
    con.execute("INSTALL spatial; LOAD spatial;")

    logger.info("Importing divisions...")
    con.execute(f"""
        CREATE TABLE divisions AS
        SELECT
            id,
            names.primary as name,
            names.common.en as name_en,
            lower(nfc_normalize(names.primary)) AS norm, lower(nfc_normalize(names.common.en)) AS norm_en,
            subtype,
            country,
            region,
            parent_division_id,
            wikidata,
            population,
            cartography.prominence as prominence
        FROM {_source(con, division_path)}
    """)
    count = con.execute("SELECT count(*) FROM divisions").fetchone()[0]
    logger.info("  %d divisions", count)

    logger.info("Creating division indexes...")
    con.execute("CREATE INDEX idx_div_name ON divisions(name)")
    con.execute("CREATE INDEX idx_div_name_en ON divisions(name_en)")
    con.execute(
        "CREATE INDEX idx_div_name_en_n ON divisions(norm); CREATE INDEX idx_div_name_en_e ON divisions(norm_en)"
    )
    con.execute("CREATE INDEX idx_div_subtype ON divisions(subtype)")
    con.execute("CREATE INDEX idx_div_country ON divisions(country)")
    con.execute("CREATE INDEX idx_div_prominence ON divisions(prominence)")

    logger.info("Importing division areas (land only)...")
    areas = _source(con, division_area_path)
    con.execute(f"""
        CREATE TABLE division_areas AS
        SELECT
            division_id,
            ST_XMin(geometry) AS xmin, ST_XMax(geometry) AS xmax, ST_YMin(geometry) AS ymin, ST_YMax(geometry) AS ymax, ST_AsWKB(geometry) as geom_wkb
        FROM {areas}
        WHERE is_land = true
    """)
    count = con.execute("SELECT count(*) FROM division_areas").fetchone()[0]
    logger.info("  %d division areas", count)

    logger.info("Creating area indexes...")
    con.execute("CREATE INDEX idx_area_divid ON division_areas(division_id)")

    # Overture can supply a distinct territorial boundary for coastal countries.
    fields = {row[0] for row in con.execute(f"DESCRIBE SELECT * FROM {areas}").fetchall()}
    if "is_territorial" in fields:
        con.execute(f"""
            CREATE TABLE country_territories AS
            SELECT division_id, ST_AsWKB(geometry) AS geom_wkb
            FROM {areas}
            WHERE is_territorial AND NOT coalesce(is_land, false)
              AND division_id IN (SELECT id FROM divisions WHERE subtype = 'country')
        """)

    db_size = os.path.getsize(db_path) / (1024 * 1024)
    logger.info("Database: %s (%.0f MB)", db_path, db_size)
    con.close()


def build_features(directory):
    """Build features.duckdb from land, water, land_use parquet files."""
    db_path = os.path.join(directory, "features.duckdb")

    con = duckdb.connect(db_path)
    con.execute("INSTALL spatial; LOAD spatial;")

    tables_built = 0

    land_path = os.path.join(directory, "land.parquet")
    if os.path.exists(land_path):
        logger.info("Importing land features...")
        con.execute(f"""
            CREATE TABLE land_features AS
            SELECT
                id,
                names.primary as name,
                names.common.en as name_en,
            lower(nfc_normalize(names.primary)) AS norm, lower(nfc_normalize(names.common.en)) AS norm_en,
                class,
                wikidata,
                elevation,
                ST_XMin(geometry) AS xmin, ST_XMax(geometry) AS xmax, ST_YMin(geometry) AS ymin, ST_YMax(geometry) AS ymax, ST_AsWKB(geometry) as geom_wkb,
                ST_GeometryType(geometry) as geom_type
            FROM {_source(con, land_path)}
        """)
        count = con.execute("SELECT count(*) FROM land_features").fetchone()[0]
        logger.info("  %d land features", count)
        con.execute("CREATE INDEX idx_land_name ON land_features(name)")
        con.execute("CREATE INDEX idx_land_name_en ON land_features(name_en)")
        con.execute(
            "CREATE INDEX idx_land_name_en_n ON land_features(norm); CREATE INDEX idx_land_name_en_e ON land_features(norm_en)"
        )
        con.execute("CREATE INDEX idx_land_class ON land_features(class)")
        tables_built += 1
    else:
        logger.warning("Missing %s, skipping land features", land_path)

    water_path = os.path.join(directory, "water.parquet")
    if os.path.exists(water_path):
        logger.info("Importing water features...")
        con.execute(f"""
            CREATE TABLE water_features AS
            SELECT
                id,
                names.primary as name,
                names.common.en as name_en,
            lower(nfc_normalize(names.primary)) AS norm, lower(nfc_normalize(names.common.en)) AS norm_en,
                class,
                wikidata,
                ST_XMin(geometry) AS xmin, ST_XMax(geometry) AS xmax, ST_YMin(geometry) AS ymin, ST_YMax(geometry) AS ymax, ST_AsWKB(geometry) as geom_wkb,
                ST_GeometryType(geometry) as geom_type
            FROM {_source(con, water_path)}
        """)
        count = con.execute("SELECT count(*) FROM water_features").fetchone()[0]
        logger.info("  %d water features", count)
        con.execute("CREATE INDEX idx_water_name ON water_features(name)")
        con.execute("CREATE INDEX idx_water_name_en ON water_features(name_en)")
        con.execute(
            "CREATE INDEX idx_water_name_en_n ON water_features(norm); CREATE INDEX idx_water_name_en_e ON water_features(norm_en)"
        )
        con.execute("CREATE INDEX idx_water_class ON water_features(class)")
        tables_built += 1
    else:
        logger.warning("Missing %s, skipping water features", water_path)

    land_use_path = os.path.join(directory, "land_use.parquet")
    if os.path.exists(land_use_path):
        logger.info("Importing land use features...")
        con.execute(f"""
            CREATE TABLE land_use_features AS
            SELECT
                id,
                names.primary as name,
                names.common.en as name_en,
            lower(nfc_normalize(names.primary)) AS norm, lower(nfc_normalize(names.common.en)) AS norm_en,
                subtype,
                class,
                wikidata,
                ST_XMin(geometry) AS xmin, ST_XMax(geometry) AS xmax, ST_YMin(geometry) AS ymin, ST_YMax(geometry) AS ymax, ST_AsWKB(geometry) as geom_wkb,
                ST_GeometryType(geometry) as geom_type
            FROM {_source(con, land_use_path)}
        """)
        count = con.execute("SELECT count(*) FROM land_use_features").fetchone()[0]
        logger.info("  %d land use features", count)
        con.execute("CREATE INDEX idx_lu_name ON land_use_features(name)")
        con.execute("CREATE INDEX idx_lu_name_en ON land_use_features(name_en)")
        con.execute(
            "CREATE INDEX idx_lu_name_en_n ON land_use_features(norm); CREATE INDEX idx_lu_name_en_e ON land_use_features(norm_en)"
        )
        con.execute("CREATE INDEX idx_lu_subtype ON land_use_features(subtype)")
        tables_built += 1
    else:
        logger.warning("Missing %s, skipping land use features", land_use_path)

    if tables_built == 0:
        con.close()
        os.remove(db_path)
        logger.warning("No feature parquets found, skipping features.duckdb")
        return

    db_size = os.path.getsize(db_path) / (1024 * 1024)
    logger.info("Database: %s (%.0f MB)", db_path, db_size)
    con.close()


def build_places(directory):
    """Build places.duckdb from place parquet file."""
    db_path = os.path.join(directory, "places.duckdb")
    place_path = os.path.join(directory, "place.parquet")

    if not os.path.exists(place_path):
        logger.warning("Missing %s, skipping places build", place_path)
        return

    con = duckdb.connect(db_path)
    con.execute("INSTALL spatial; LOAD spatial;")

    logger.info("Importing places (POIs)...")
    category_field = (
        "taxonomy"
        if "taxonomy"
        in [
            row[0]
            for row in con.execute(
                "DESCRIBE SELECT * FROM read_parquet(?)", [place_path]
            ).fetchall()
        ]
        else "categories"
    )
    con.execute(f"""
        CREATE TABLE places AS
        SELECT
            id,
            names.primary as name,
            names.common.en as name_en,
            lower(nfc_normalize(names.primary)) AS norm, lower(nfc_normalize(names.common.en)) AS norm_en,
            {category_field}.primary as category,
            confidence,
            addresses[1].country as country,
            addresses[1].region as region,
            addresses[1].locality as locality,
            ST_XMin(geometry) AS xmin, ST_XMax(geometry) AS xmax, ST_YMin(geometry) AS ymin, ST_YMax(geometry) AS ymax, ST_AsWKB(geometry) as geom_wkb
        FROM {_source(con, place_path)}
    """)
    count = con.execute("SELECT count(*) FROM places").fetchone()[0]
    logger.info("  %d places", count)

    logger.info("Creating place indexes...")
    con.execute("CREATE INDEX idx_place_name ON places(name)")
    con.execute("CREATE INDEX idx_place_name_en ON places(name_en)")
    con.execute(
        "CREATE INDEX idx_place_name_en_n ON places(norm); CREATE INDEX idx_place_name_en_e ON places(norm_en)"
    )
    con.execute("CREATE INDEX idx_place_category ON places(category)")
    con.execute("CREATE INDEX idx_place_confidence ON places(confidence)")
    con.execute("CREATE INDEX idx_place_country ON places(country)")

    db_size = os.path.getsize(db_path) / (1024 * 1024)
    logger.info("Database: %s (%.0f MB)", db_path, db_size)
    con.close()


def build_roads(directory):
    with duckdb.connect(str(directory / "roads.duckdb")) as con:
        con.execute("LOAD spatial")
        con.execute(f"""CREATE TABLE roads AS WITH segments AS (
        SELECT id,ST_AsWKB(geometry) geom_wkb,to_json(names) n,to_json(routes) r,to_json(subclass_rules) rules FROM {_source(con, directory / "segment.parquet")})
        SELECT id,geom_wkb,unnest(list_concat([json_extract_string(n,'$.primary')],json_extract_string(r,'$[*].ref'))) AS alias FROM segments
        WHERE NOT regexp_matches(coalesce(rules::VARCHAR,''),'ramp|link')""")
        con.execute("CREATE INDEX road_alias ON roads(alias)")


BUILDERS = {
    "roads": build_roads,
    "divisions": build_divisions,
    "features": build_features,
    "places": build_places,
}


def build(root, release, sources):
    from .snapshot import publish
    from .download import THEMES, raw_dir

    raw = raw_dir(root, release)
    groups = {
        "divisions": ["division", "division_area"],
        "features": ["land", "water", "land_use"],
        "places": ["place"],
        "roads": ["segment"],
    }
    themes = [t for source in sources for t in groups[source]]

    def write(stage):
        for theme in themes:
            file = raw / (theme + ".parquet")
            if not file.is_file():
                raise FileNotFoundError(file)
            (stage / file.name).symlink_to(file.resolve())
        for source in sources:
            BUILDERS[source](stage)
        for path in stage.glob("*.parquet"):
            path.unlink()
        return dict(
            release=release,
            themes=themes,
            filters={t: THEMES[t]["filter"] for t in themes},
            attribution="Overture Maps Foundation; see https://docs.overturemaps.org/attribution/",
        )

    return publish(root, write)
