from dataclasses import dataclass, field
from functools import cached_property
import json
from shapely.geometry import mapping
from shapely import Geometry
from pyproj import Geod


@dataclass
class Place:
    """An administrative division (country, state, county, city, etc.)."""

    id: str
    name: str
    subtype: str
    country: str | None
    region: str | None
    geometry: Geometry | None
    population: int | None = None
    prominence: int | None = None
    centroid: tuple[float, float] | None = None

    wikidata: str | None = None
    parent_id: str | None = None
    local_name: str | None = None

    def to_dict(self) -> dict:
        d = {
            "id": self.id,
            "name": self.name,
            "subtype": self.subtype,
            "country": self.country,
            "region": self.region,
            "has_geometry": self.geometry is not None,
        }
        if self.wikidata:
            d["wikidata"] = self.wikidata
        if self.parent_id:
            d["parent_id"] = self.parent_id
        if self.population is not None:
            d["population"] = self.population
        if self.prominence is not None:
            d["prominence"] = self.prominence
        if self.centroid is not None:
            d["centroid"] = list(self.centroid)
        return d


@dataclass
class Feature:
    """A geographic feature (land, water, land-use, or point of interest)."""

    id: str
    name: str
    source: str  # "land", "water", "land_use", "place"
    feature_class: str  # "lake", "island", "park", "museum", etc.
    geometry: Geometry | None
    geom_type: str | None = None  # "Polygon", "LineString", "Point", etc.
    is_point: bool = False
    confidence: float | None = None
    country: str | None = None
    region: str | None = None
    locality: str | None = None
    wikidata: str | None = None
    elevation: int | None = None
    centroid: tuple[float, float] | None = None
    local_name: str | None = None

    def to_dict(self) -> dict:
        d = {
            "id": self.id,
            "name": self.name,
            "source": self.source,
            "feature_class": self.feature_class,
            "has_geometry": self.geometry is not None,
            "is_point": self.is_point,
        }
        if self.geom_type:
            d["geom_type"] = self.geom_type
        if self.confidence is not None:
            d["confidence"] = round(self.confidence, 3)
        if self.country is not None:
            d["country"] = self.country
        if self.region is not None:
            d["region"] = self.region
        if self.locality is not None:
            d["locality"] = self.locality
        if self.wikidata is not None:
            d["wikidata"] = self.wikidata
        if self.elevation is not None:
            d["elevation"] = self.elevation
        if self.centroid is not None:
            d["centroid"] = list(self.centroid)
        return d


@dataclass
class TokenUsage:
    """Accumulated token usage across all LLM calls in a resolve session."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    def summary(self) -> str:
        """Human-readable one-line summary of token usage."""
        return (
            f"{self.prompt_tokens:,} prompt + "
            f"{self.completion_tokens:,} completion = "
            f"{self.total_tokens:,} total"
        )


@dataclass
class ResolverResult:
    """The output of :meth:`GeoResolver.resolve`."""

    query: str
    geometry: Geometry
    steps: list[dict] = field(default_factory=list)
    usage: TokenUsage = field(default_factory=TokenUsage)
    iteration_usage: list[TokenUsage] = field(default_factory=list)
    model: str | None = None
    provenance: dict = field(default_factory=dict)
    dataset: dict = field(default_factory=dict)
    alternatives: list[dict] = field(default_factory=list)

    @property
    def source_ids(self):
        def walk(node):
            if node.get("op") == "source":
                yield node["id"]
            for child in node.get("inputs", []):
                yield from walk(child)

        return list(walk(self.provenance))

    @property
    def geojson(self) -> dict:
        """Return the geometry as a GeoJSON Feature dict."""
        return {
            "type": "Feature",
            "properties": {
                "query": self.query,
                "source_ids": self.source_ids,
                "provenance": self.provenance,
                "dataset": self.dataset,
                "alternatives": self.alternatives,
            },
            "geometry": mapping(self.geometry),
        }

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        """Bounding box as ``(minx, miny, maxx, maxy)``."""
        return self.geometry.bounds

    @cached_property
    def area_km2(self) -> float:
        """Geodesic area in square kilometres."""
        geod = Geod(ellps="WGS84")
        area, _ = geod.geometry_area_perimeter(self.geometry)
        return abs(area) / 1e6

    @property
    def wkt(self):
        return self.geometry.wkt

    @property
    def wkb(self):
        return self.geometry.wkb

    def cells(self, system, level, cap=10000):
        from .exports import cells

        return cells(self.geometry, system, level, cap)

    def to_parquet(self, path):
        from .exports import parquet

        parquet([self.geojson], path)

    def predicate(self, column, dialect="duckdb", relation="intersects"):
        import re

        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", column):
            raise ValueError("Invalid column")
        if relation not in ("intersects", "covers"):
            raise ValueError("Invalid relationship")
        if dialect not in ("duckdb", "postgis"):
            raise ValueError("Unknown dialect")
        params = "?" if dialect == "duckdb" else "%s,4326"
        return f'ST_{relation.title()}(ST_GeomFromWKB({params}), "{column}")', (
            self.wkb,
        )

    def save(self, path: str):
        """Write the GeoJSON Feature to *path*."""
        with open(path, "w") as f:
            json.dump(self.geojson, f, indent=2)


def source_node(item):
    return {
        "op": "source",
        "source": getattr(item, "source", "division"),
        **item.to_dict(),
    }


def operation(op, inputs, **params):
    node = dict(op=op, inputs=inputs, params=params)
    if op in ("directional_subset", "buffer", "simplify"):
        node["approximate"] = True
    if op == "directional_subset":
        params.setdefault("policy", "full")
    return node


def replay(node, lookup):
    """Evaluate a provenance tree against lookup(source, id) -> Shapely geometry."""
    from . import spatial_ops as ops

    op = node["op"]
    if op == "source":
        return lookup(node["source"], node["id"])
    if op == "corridor":
        from shapely.geometry import shape

        return ops.buffer_km(
            shape(node["params"]["route"]), node["params"]["distance_km"]
        )
    inputs = [replay(child, lookup) for child in node["inputs"]]
    if op == "union":
        return ops.union(inputs)
    if op == "simplify":
        return inputs[0].simplify(**node["params"])
    fn = {
        "buffer": ops.buffer_km,
        "directional_subset": ops.directional_subset,
        "difference": ops.difference,
        "intersection": ops.intersection,
    }[op]
    return fn(*inputs, **node["params"])


@dataclass
class FeatureSet:
    features: list[dict]
    truncated: bool = False
    warnings: list[str] = field(default_factory=list)

    @property
    def geojson(self):
        return dict(
            type="FeatureCollection",
            features=self.features,
            truncated=self.truncated,
            warnings=self.warnings,
        )

    def to_parquet(self, path):
        from .exports import parquet

        parquet(self.features, path)

    def cells(self, system, level, cap=10000):
        from .exports import cells
        from shapely.geometry import shape

        ids = set()
        for f in self.features:
            if f["geometry"]:
                ids.update(cells(shape(f["geometry"]), system, level, cap))
            if len(ids) > cap:
                raise ValueError("Cell cap exceeded")
        return sorted(ids)
