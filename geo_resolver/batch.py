from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from itertools import islice
from .models import ResolverResult, TokenUsage


@dataclass
class Outcome:
    status: str
    result: ResolverResult | None = None
    duplicate: bool = False

    def to_dict(self):
        return dict(
            status=self.status,
            duplicate=self.duplicate,
            feature=self.result.geojson if self.result else None,
            tokens=self.result.usage.total_tokens if self.result else 0,
        )


class BatchMixin:
    def resolve_batch(self, queries, *, workers=1, limit=100, cancel=None, **options):
        if isinstance(queries, str) or not 1 <= limit <= 1000 or not 1 <= workers <= 8:
            raise ValueError("Invalid batch settings")
        rows = list(islice(queries, limit + 1))
        if len(rows) > limit:
            raise ValueError("Batch too large")

        def resolve(query):
            if cancel is not None and cancel.is_set():
                return Outcome("cancelled")
            try:
                return Outcome("ok", self.resolve(query, **options))
            except ValueError:
                return Outcome("invalid_request")
            except TimeoutError:
                return Outcome("timeout")
            except Exception as exc:
                return Outcome(str(getattr(exc, "code", "error")))

        unique = dict.fromkeys(q for q in rows if isinstance(q, str))
        with ThreadPoolExecutor(workers) as pool:
            results = dict(zip(unique, pool.map(resolve, unique)))
        seen = set()
        out = []
        for q in rows:
            if not isinstance(q, str):
                out.append(Outcome("invalid_request"))
                continue
            item = results[q]
            if q in seen:
                item = deepcopy(item)
                item.duplicate = True
                if item.result:
                    item.result.usage = TokenUsage()
                    item.result.iteration_usage = []
            out.append(item)
            seen.add(q)
        return out

    def enrich(self, frame, column, *, metadata=False, **options):
        import json

        names = ["geo_status", "geo_ids", "geo_geometry", "geo_crs"] + (
            ["geo_metadata"] if metadata else []
        )
        if set(names).intersection(frame.columns):
            raise ValueError("Output column already exists")
        polars = type(frame).__module__.startswith("polars.")
        if polars:
            import polars as pl
        else:
            import geopandas as gpd
        rows = self.resolve_batch(frame[column], **options)
        data = {
            "geo_status": [r.status for r in rows],
            "geo_ids": [r.result.source_ids if r.result else [] for r in rows],
            "geo_crs": ["EPSG:4326"] * len(rows),
        }
        if metadata:
            data["geo_metadata"] = [
                json.dumps(r.result.geojson["properties"]) if r.result else None
                for r in rows
            ]
        geoms = [r.result.geometry if r.result else None for r in rows]
        if polars:
            return frame.with_columns(
                pl.Series(
                    "geo_geometry",
                    [g.wkb if g else None for g in geoms],
                    dtype=pl.Binary,
                ),
                *[
                    pl.Series(
                        k, v, dtype=pl.List(pl.String) if k == "geo_ids" else pl.String
                    )
                    for k, v in data.items()
                ],
            )
        return gpd.GeoDataFrame(
            frame.assign(**data, geo_geometry=geoms),
            geometry="geo_geometry",
            crs="EPSG:4326",
        )
