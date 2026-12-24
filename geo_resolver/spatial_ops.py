from pyproj import Transformer
from shapely import Geometry
from shapely.ops import unary_union
from shapely import transform
import numpy as np
from shapely.geometry import box


def union(geometries: list[Geometry]) -> Geometry:
    """Return the union of all *geometries*."""
    return unary_union(geometries)


def intersection(a: Geometry, b: Geometry) -> Geometry:
    """Return the geometric intersection of *a* and *b*."""
    return a.intersection(b)


def difference(a: Geometry, b: Geometry) -> Geometry:
    """Return *a* minus *b* (geometric difference)."""
    return a.difference(b)


def buffer_km(geometry: Geometry, distance_km: float) -> Geometry:
    """Approximate local offsets in a WGS84 azimuthal equidistant projection."""
    from shapely.affinity import translate

    if geometry.is_empty or not 0 < distance_km <= 1000:
        raise ValueError("Expected nonempty geometry and radius in (0,1000] km")
    west, south, east, north = geometry.bounds
    if not (-180 <= west <= east <= 180 and -90 <= south <= north <= 90):
        raise ValueError("Expected longitude, latitude in WGS84")
    if east - west > 180:
        geometry = transform(
            geometry, lambda xy: np.column_stack((xy[:, 0] % 360, xy[:, 1]))
        )
        west, south, east, north = geometry.bounds
    if (
        east - west > 30
        or north - south > 30
        or max(abs(north), abs(south)) + distance_km / 110 >= 90
    ):
        raise ValueError("Unsupported extent or pole-crossing buffer")
    lon = (west + east) / 2
    crs = f"+proj=aeqd +lon_0={lon} +lat_0={(north + south) / 2} +ellps=WGS84"
    forward = Transformer.from_crs(4326, crs, always_xy=True)
    inverse = Transformer.from_crs(crs, 4326, always_xy=True)
    projected = transform(
        geometry.segmentize(0.1), lambda xy: np.column_stack(forward.transform(*xy.T))
    )

    def unwrap(xy):
        lng, lat = inverse.transform(*xy.T)
        return np.column_stack((lon + ((lng - lon + 180) % 360) - 180, lat))

    result = transform(projected.buffer(distance_km * 1000, quad_segs=32), unwrap)
    if result.bounds[2] - result.bounds[0] >= 180 or not result.is_valid:
        raise ValueError("Unsupported projected buffer")
    if result.bounds[0] >= -180 and result.bounds[2] <= 180:
        return result
    return unary_union(
        [
            translate(result.intersection(box(k - 180, -90, k + 180, 90)), xoff=-k)
            for k in (-360, 0, 360)
        ]
    )


def directional_subset(geometry: Geometry, direction: str, policy="full") -> Geometry:
    """Clip *geometry* to a compass *direction* (e.g. ``"north"``, ``"southwest"``)."""
    minx, miny, maxx, maxy = geometry.bounds
    if policy not in ("full", "primary"):
        raise ValueError("Unknown clipping policy")
    reference = geometry
    if policy == "primary" and geometry.geom_type == "MultiPolygon":
        reference = min(geometry.geoms, key=lambda g: (-g.area, g.bounds, g.wkb))
    a, b, c, d = reference.bounds
    cx, cy = (a + c) / 2, (b + d) / 2
    pad = 1.0

    clips = {
        "north": box(minx - pad, cy, maxx + pad, maxy + pad),
        "south": box(minx - pad, miny - pad, maxx + pad, cy),
        "east": box(cx, miny - pad, maxx + pad, maxy + pad),
        "west": box(minx - pad, miny - pad, cx, maxy + pad),
        "northeast": box(cx, cy, maxx + pad, maxy + pad),
        "northwest": box(minx - pad, cy, cx, maxy + pad),
        "southeast": box(cx, miny - pad, maxx + pad, cy),
        "southwest": box(minx - pad, miny - pad, cx, cy),
    }

    clip_box = clips.get(direction.lower())
    if clip_box is None:
        raise ValueError(f"Unknown direction: {direction}. Use: {list(clips.keys())}")

    return geometry.intersection(clip_box)
