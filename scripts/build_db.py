#!/usr/bin/env python3
"""Convert downloaded parquet files into indexed DuckDB databases."""

import argparse

from geo_resolver.data.build import BUILDERS, DATA_DIR, build
from geo_resolver.data.download import DEFAULT_RELEASE

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build DuckDB databases from parquet files")
    parser.add_argument(
        "--source", nargs="+", choices=list(BUILDERS.keys()),
        help="Sources to build (default: divisions)",
    )
    parser.add_argument("--release", default=DEFAULT_RELEASE)
    args = parser.parse_args()

    # Published snapshots always require divisions from the same release.
    sources = list(dict.fromkeys(["divisions", *(args.source or [])]))
    print(build(DATA_DIR, args.release, sources))
