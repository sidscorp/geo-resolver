"""Golden v1: project-authored synthetic shapes from test_db (MIT), not surveyed borders."""

import json
import os
import time
from statistics import median
from unittest.mock import MagicMock
import pytest
from shapely.geometry import box
from geo_resolver import GeoResolver
from geo_resolver.models import TokenUsage
from geo_resolver.errors import NoMatch
from tests.test_db import tmp_db
from tests.conftest import make_adapter_response


def check(actual, expected):
    iou = actual.intersection(expected).area / actual.union(expected).area
    assert actual.is_valid and iou >= 0.999
    assert actual.bounds == pytest.approx(expected.bounds)
    return dict(
        valid=actual.is_valid,
        iou=iou,
        bounds=actual.bounds,
        area_error=abs(actual.area / expected.area - 1),
    )


def test_wrong_polygon():
    with pytest.raises(AssertionError):
        check(box(0, 0, 1, 1), box(1, 1, 2, 2))


def test_quality_v1(tmp_db):
    ca = box(-124, 32, -114, 42)
    sf = box(-122.52, 37.70, -122.35, 37.82)
    adapter = MagicMock(model="scripted")
    adapter.chat_completion.side_effect = [
        make_adapter_response(
            [dict(id=str(i), name=n, arguments=args)], usage=TokenUsage(10, 2, 12)
        )
        for i, (n, args) in enumerate(
            [
                ("search_places", dict(name="California")),
                ("search_places", dict(name="San Francisco")),
                ("difference", dict(geometry_id_a="g1", geometry_id_b="g2")),
                ("finalize", dict(geometry_id="g3")),
            ]
        )
    ]
    cases = [
        ("Georgia", ["d2"], box(-85.6, 30.4, -80.8, 35)),
        ("Golden Gate Park", ["lu1"], box(-122.5, 37.75, -122.45, 37.78)),
        ("Northern California", ["d1"], box(-124, 37, -114, 42)),
        ("California excluding San Francisco", ["d1", "d5"], ca.difference(sf)),
    ]
    samples = []
    with GeoResolver(data_dir=str(tmp_db), mode="auto", adapter=adapter) as r:
        for query, ids, expected in cases:
            start = time.perf_counter()
            result = r.resolve(query)
            samples.append(1000 * (time.perf_counter() - start))
            metrics = check(result.geometry, expected)
            assert result.source_ids == ids
            if len(ids) > 1:
                from geo_resolver.models import replay

                assert replay(
                    result.provenance, lambda source, id: {"d1": ca, "d5": sf}[id]
                ).equals(expected)
            metrics.update(query=query, ids=ids, tokens=result.usage.total_tokens)
            if "PRICE_PER_MILLION" in os.environ:
                metrics["cost"] = (
                    metrics["tokens"] * float(os.environ["PRICE_PER_MILLION"]) / 1e6
                )
            print(json.dumps(metrics))
        with pytest.raises(NoMatch):
            r.resolve("Missing", mode="direct")
    print(dict(p50_ms=median(samples), p95_ms=max(samples)))
