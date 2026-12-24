"""Publish complete immutable datasets via a single atomic pointer switch."""

import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
import duckdb

SCHEMA = 2


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def active(root):
    root = Path(root)
    marker = root / "CURRENT"
    if marker.exists():
        name = marker.read_text().strip()
        if not re.fullmatch("snapshot-[a-zA-Z0-9_-]+", name):
            raise ValueError("Invalid dataset pointer")
        root = root / name
    return root


def metadata(path):
    file = Path(path) / "manifest.json"
    if file.exists():
        return json.loads(file.read_text())
    return dict(release="legacy", schema=0)


def publish(root, writer):
    root = Path(root)
    root.mkdir(exist_ok=True, parents=True)
    stage = Path(tempfile.mkdtemp(dir=root, prefix="snapshot-"))
    pointer = root / (stage.name + ".tmp")
    try:
        info = writer(stage)
        if not (stage / "divisions.duckdb").exists():
            raise ValueError("Missing divisions")
        info.update(
            schema=SCHEMA, files={p.name: digest(p) for p in stage.glob("*.duckdb")}
        )
        info.pop("fingerprint", None)
        info["fingerprint"] = hashlib.sha256(
            json.dumps(info, sort_keys=True).encode()
        ).hexdigest()
        (stage / "manifest.json").write_text(json.dumps(info, indent=2))
        pointer.write_text(stage.name)
        pointer.replace(root / "CURRENT")
        return info
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def pack(source, target, preset):
    if preset not in ("us", "lite"):
        raise ValueError("Unknown preset")
    source = active(source)

    def write(stage):
        with duckdb.connect(str(stage / "divisions.duckdb")) as con:
            con.execute("LOAD spatial")
            src = str(source / "divisions.duckdb").replace("'", "''")
            con.execute(f"ATTACH '{src}' AS src (READ_ONLY)")
            where = "WHERE country='US'" if preset == "us" else ""
            con.execute(
                "CREATE TABLE divisions AS SELECT * FROM src.divisions " + where
            )
            expr = (
                "geom_wkb"
                if preset == "us"
                else "ST_AsWKB(ST_SimplifyPreserveTopology(ST_GeomFromWKB(geom_wkb),0.01)) AS geom_wkb"
            )
            con.execute(
                f"CREATE TABLE division_areas AS SELECT division_id,{expr} FROM src.division_areas SEMI JOIN divisions ON id=division_id"
            )
            con.execute("CREATE INDEX areas ON division_areas(division_id)")
        return dict(
            metadata(source),
            preset=preset,
            themes=["division", "division_area"],
            tolerance_degrees=0.01 if preset == "lite" else 0,
        )

    return publish(target, write)


def install(source, target, checksum):
    source = active(source)
    info = metadata(source)
    if (
        info["schema"] != SCHEMA
        or info.get("preset") not in ("us", "lite")
        or info.get("fingerprint") != checksum
    ):
        raise ValueError("Unsupported pack or checksum mismatch")

    def copy(stage):
        shutil.copyfile(source / "divisions.duckdb", stage / "divisions.duckdb")
        if digest(stage / "divisions.duckdb") != info["files"]["divisions.duckdb"]:
            raise ValueError("Data checksum mismatch")
        payload = {k: v for k, v in info.items() if k != "fingerprint"}
        if (
            hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
            != checksum
        ):
            raise ValueError("Manifest checksum mismatch")
        return info

    return publish(target, copy)
