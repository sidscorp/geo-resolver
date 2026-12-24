import re
from pathlib import Path

"""Download Overture Maps data to local parquet files."""

import logging
import os
import duckdb

logger = logging.getLogger(__name__)

DATA_DIR = os.environ.get(
    "GEO_RESOLVER_DATA_DIR", os.path.expanduser("~/.geo-resolver/data")
)
DEFAULT_RELEASE = "2026-12-16.0"

THEMES = {
    "segment": {
        "s3": "theme=transportation/type=segment",
        "filter": "subtype='road' AND coalesce(subclass,'') NOT IN ('link','ramp') AND class IN ('motorway','trunk','primary')",
    },
    "division": {
        "s3": "theme=divisions/type=division",
        "filter": None,
    },
    "division_area": {
        "s3": "theme=divisions/type=division_area",
        "filter": None,
    },
    "land": {
        "s3": "theme=base/type=land",
        "filter": "class IN ('island','islet','mountain_range','peak','glacier','peninsula','cape','cliff','ridge','valley','volcano') AND names.primary IS NOT NULL",
    },
    "water": {
        "s3": "theme=base/type=water",
        "filter": "class IN ('lake','river','reservoir','bay','strait','ocean','sea','spring','waterfall') AND names.primary IS NOT NULL",
    },
    "land_use": {
        "s3": "theme=base/type=land_use",
        "filter": "subtype IN ('park','protected','recreation','cemetery','military','campground','entertainment') AND names.primary IS NOT NULL",
    },
    "place": {
        "s3": "theme=places/type=place",
        "filter": "taxonomy.primary IN ('landmark_and_historical_building','park','beach','train_station','campground','museum','airport','amusement_park','golf_course','bridge','national_park','marina','ski_resort','castle','water_park','zoo','botanical_garden','aquarium','lighthouse','monument_and_memorial','tourist_attraction','stadium','sports_complex','performing_arts_theater','dam')",
    },
}


def raw_dir(root, release):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", release):
        raise ValueError("Invalid release")
    return Path(root) / "raw" / release


def download(themes: list[str] | None = None, release: str = DEFAULT_RELEASE):
    s3_base = f"s3://overturemaps-us-west-2/release/{release}"
    directory = raw_dir(DATA_DIR, release)
    directory.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute("INSTALL spatial; INSTALL httpfs; LOAD spatial; LOAD httpfs;")
    con.execute("SET s3_region='us-west-2';")

    to_download = themes if themes else ["division", "division_area"]

    for name in to_download:
        if name not in THEMES:
            logger.warning(
                "Unknown theme: %s (available: %s)", name, ", ".join(THEMES.keys())
            )
            continue

        theme = THEMES[name]
        outfile = os.path.join(directory, f"{name}.parquet")
        if os.path.exists(outfile):
            logger.info("%s already exists, skipping", outfile)
            continue

        s3_path = f"{s3_base}/{theme['s3']}/*"
        where = f"WHERE {theme['filter']}" if theme["filter"] else ""

        logger.info("Downloading %s... (this may take a while)", name)
        partial = (outfile + ".partial").replace("'", "''")
        con.execute(f"""
            COPY (
                SELECT * FROM read_parquet('{s3_path}', filename=true, hive_partitioning=1)
                {where}
            ) TO '{partial}' (FORMAT PARQUET)
        """)
        os.replace(outfile + ".partial", outfile)
        size_mb = os.path.getsize(outfile) / (1024 * 1024)
        logger.info("Saved %s (%.0f MB)", outfile, size_mb)

    con.close()
    logger.info("Download complete")
