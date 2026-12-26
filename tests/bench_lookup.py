"""Run with python tests/bench_lookup.py. Synthetic 40k grid; not production timings."""

import tempfile
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter as clock
import duckdb


def bench(directory, kind):
    path = directory / (kind + ".duckdb")
    with duckdb.connect(str(path)) as db:
        db.execute("LOAD spatial")
        start = clock()
        db.execute("""CREATE TABLE areas AS SELECT i,IF(i=1,'San Francisco','City'||i) AS name,
            ST_AsWKB(IF(i=0,ST_Difference(ST_MakeEnvelope(0,0,1,1),ST_MakeEnvelope(.2,.2,.8,.8)),ST_MakeEnvelope(x,y,x+1,y+1))) AS w
            FROM (SELECT i,i%200 x,i//200 y FROM range(40000) t(i))""")
        geo = "ST_GeomFromWKB(w)"
        pre = ""
        if kind == "bbox":
            for col, func in [
                ("l", "XMin"),
                ("r", "XMax"),
                ("b", "YMin"),
                ("t", "YMax"),
            ]:
                db.execute(f"ALTER TABLE areas ADD {col} DOUBLE")
                db.execute(f"UPDATE areas SET {col}=ST_{func}({geo})")
            pre = "{x} BETWEEN l AND r AND {y} BETWEEN b AND t AND "
        if kind == "rtree":
            db.execute("ALTER TABLE areas ADD g GEOMETRY")
            db.execute(f"UPDATE areas SET g={geo}")
            db.execute("CREATE INDEX idx ON areas USING RTREE(g)")
            geo = "g"
        db.execute("CHECKPOINT")
        print(kind, round(clock() - start, 3), path.stat().st_size)
        queries = [
            f"SELECT i FROM areas WHERE {pre.format(x=x, y=y)} ST_Covers({geo}, ST_Point({x},{y})) ORDER BY i"
            for x, y in [(0.1, 0.1), (-1, -1), (1, 0.5), (0.5, 0.5)]
        ]
        assert [db.execute(q).fetchall() for q in queries] == [
            [(0,)],
            [],
            [(0,), (1,)],
            [],
        ]
        for label, group in [
            ("spatial", queries),
            ("name", ["SELECT i FROM areas WHERE name ILIKE '%san francisco%'"]),
            ("normalized", ["SELECT i FROM areas WHERE norm='san francisco'"]),
        ]:
            if label == "normalized":
                db.execute("ALTER TABLE areas ADD norm VARCHAR")
                db.execute("UPDATE areas SET norm=lower(nfc_normalize(name))")
                db.execute("CREATE INDEX names_idx ON areas(norm)")
            times = []
            for q in group * 21:
                start = clock()
                values = db.execute(q).fetchall()
                times.append((clock() - start) * 1000)
                if label != "spatial":
                    assert values == [(1,)]
            plan = db.execute("EXPLAIN ANALYZE " + group[0]).fetchone()[1]
            warm = times[len(group) :]
            print(
                label,
                *[
                    round(v, 3)
                    for v in (times[0], median(warm), quantiles(warm, n=20)[-1])
                ],
                "index"
                if "Index Scan" in plan or "RTREE_INDEX_SCAN" in plan
                else "scan",
            )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        for kind in ("wkb", "bbox", "rtree"):
            bench(Path(directory), kind)
