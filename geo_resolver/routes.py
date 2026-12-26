from collections import defaultdict
from pathlib import Path
import duckdb
from shapely.geometry import LineString, mapping, shape
from shapely import from_wkb
from .models import ResolverResult, operation
from .spatial_ops import buffer_km
from .errors import Ambiguous, NoMatch


class Unsupported(ValueError):
    code = "unsupported_route"


def road(db, alias, start, end):
    path = Path(db.data_dir) / "roads.duckdb"
    if not path.is_file():
        raise Unsupported("Road pack unavailable")
    with duckdb.connect(str(path), read_only=True) as con:
        rows = con.execute(
            "SELECT DISTINCT id,geom_wkb FROM roads WHERE lower(alias)=lower(?) ORDER BY id LIMIT 10001",
            [alias],
        ).fetchall()
    if not rows:
        raise NoMatch("Unknown road")
    if len(rows) > 10000:
        raise Unsupported("Too many segments")
    graph = defaultdict(list)
    for id, w in rows:
        coords = list(from_wkb(w).coords)
        graph[coords[0]].append((id, coords))
        graph[coords[-1]].append((id, coords[::-1]))
    paths = []
    stack = [(tuple(start), [], [], set())]
    budget = 20000
    while stack:
        budget -= 1
        if not budget:
            raise Ambiguous([])
        point, ids, coords, seen = stack.pop()
        if point == tuple(end):
            paths.append((ids, coords))
            if len(paths) > 1:
                raise Ambiguous([{"segments": p[0]} for p in paths])
            continue
        for id, line in graph[point]:
            if line[-1] not in seen and line[-1] != point:
                stack.append(
                    (
                        line[-1],
                        ids + [id],
                        coords + line[bool(coords) :],
                        seen | {point},
                    )
                )
    if not paths:
        raise Ambiguous([{"reason": "disconnected anchors"}])
    return paths[0]


def corridor(
    db, distance_km, route=None, start=None, end=None, straight=False, alias=None
):
    ids = []
    if sum([route is not None, straight, alias is not None]) != 1:
        raise Unsupported("Supply one explicit route source")
    if route is not None:
        if route.get("type") != "LineString" or start or end:
            raise ValueError("Expected LineString only")
        line = shape(route)
        source = "supplied"
    else:
        if not start or not end or start == end:
            raise ValueError("Distinct anchors required")
        if alias is not None:
            ids, coords = road(db, alias, start, end)
            source = "road"
        else:
            coords = [start, end]
            source = "straight"
        line = LineString(coords)
    if line.has_z or not line.is_valid or line.is_empty or len(line.coords) > 100000:
        raise ValueError("Invalid route")
    node = operation(
        "corridor",
        [dict(op="source", source="road", id=i) for i in ids],
        route=mapping(line),
        distance_km=distance_km,
        source=source,
        approximate=straight,
    )
    return ResolverResult(
        alias or source,
        buffer_km(line, distance_km),
        provenance=node,
        dataset=db.dataset,
    )
