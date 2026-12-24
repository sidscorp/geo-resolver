import json
from shapely.geometry import shape, mapping, Point
from shapely import transform
import numpy as np


def parquet(features, path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from pyproj import CRS

    geoms = [shape(f["geometry"]) if f["geometry"] else None for f in features]
    geo = {
        "version": "1.0.0",
        "primary_column": "geometry",
        "columns": {
            "geometry": {
                "encoding": "WKB",
                "crs": CRS.from_user_input("OGC:CRS84").to_json_dict(),
                "geometry_types": sorted({g.geom_type for g in geoms if g}),
            }
        },
    }
    table = pa.table(
        {
            "geometry": pa.array(
                [g.wkb if g else None for g in geoms], type=pa.binary()
            ),
            **{
                k: pa.array(
                    [json.dumps(f["properties"].get(k)) for f in features],
                    type=pa.string(),
                )
                for k in ("provenance", "dataset", "source_ids")
            },
            "name": pa.array(
                [
                    f["properties"].get("name", f["properties"].get("query"))
                    for f in features
                ],
                type=pa.string(),
            ),
        }
    )
    pq.write_table(table.replace_schema_metadata({"geo": json.dumps(geo)}), path)


def cells(geom, system, level, cap=10000):
    if (
        system not in ("h3", "s2")
        or not isinstance(level, int)
        or not 0 <= level <= (15 if system == "h3" else 30)
        or not 1 <= cap <= 100000
    ):
        raise ValueError("Invalid cell parameters")
    if geom.geom_type not in ("Polygon", "MultiPolygon"):
        raise ValueError("Polygon required")
    ids = set()
    for poly in geom.geoms if geom.geom_type == "MultiPolygon" else [geom]:
        if poly.is_empty:
            continue
        x, y, X, Y = poly.bounds
        crossing = X - x > 180
        if crossing:
            poly = transform(
                poly, lambda xy: np.column_stack((xy[:, 0] % 360, xy[:, 1]))
            )
            x, y, X, Y = poly.bounds
        if not poly.is_valid or X - x > 180:
            raise ValueError("Unsupported polygon")
        if system == "h3":
            import h3

            if (X - x) * (Y - y) * 12400 / h3.average_hexagon_area(level, "km^2") > max(
                cap * 20, 100000
            ):
                raise ValueError("Covering search too large")
            ids.update(
                h3.geo_to_cells(
                    mapping(
                        transform(
                            poly,
                            lambda xy: np.column_stack(
                                (
                                    np.where(xy[:, 0] > 180, xy[:, 0] - 360, xy[:, 0]),
                                    xy[:, 1],
                                )
                            ),
                        )
                    ),
                    level,
                )
            )
        else:
            from s2sphere import Cell, CellId, LatLngRect, LatLng

            rect = LatLngRect.from_point_pair(
                LatLng.from_degrees(y, x),
                LatLng.from_degrees(Y, X - 360 if X > 180 else X),
            )
            stack = [CellId.from_face_pos_level(i, 0, 0) for i in range(6)]
            budget = max(10000, cap * 50)
            while stack:
                budget -= 1
                if budget < 0:
                    raise ValueError("Covering search too large")
                cell = stack.pop()
                if not rect.intersects(Cell(cell).get_rect_bound()):
                    continue
                if cell.level() < level:
                    stack.extend(cell.children())
                    continue
                center = cell.to_lat_lng()
                lon = center.lng().degrees
                if poly.covers(
                    Point(lon % 360 if crossing else lon, center.lat().degrees)
                ):
                    ids.add(cell.to_token())
                    if len(ids) > cap:
                        raise ValueError("Cell cap exceeded")
        if len(ids) > cap:
            raise ValueError("Cell cap exceeded")
    return sorted(ids)
