from unittest.mock import MagicMock, patch
from time import perf_counter
from tests.test_db import tmp_db
from tests.conftest import make_adapter_response
from geo_resolver import GeoResolver
from geo_resolver.models import TokenUsage
from geo_resolver.tools import ToolExecutor


def test_cache(tmp_db):
    adapter = MagicMock(model="mock")
    adapter.chat_completion.side_effect = [
        make_adapter_response(
            [dict(id="1", name=n, arguments=a)], usage=TokenUsage(1, 1, 2)
        )
        for n, a in [
            ("search_places", dict(name="California")),
            ("finalize", dict(geometry_id="g1")),
        ]
    ]
    with GeoResolver(tmp_db, adapter=adapter, cache_size=1) as r:
        assert r.resolve("CA").usage.total_tokens == 4
        assert not r.resolve("CA").usage.total_tokens
        assert adapter.chat_completion.call_count == 2
        with patch.object(
            r.db, "_search_divisions", wraps=r.db._search_divisions
        ) as db:
            r.db.search_places("california")[0].name = "modified"
            assert (
                r.db.search_places("california")[0].name == "California"
                and db.call_count == 1
            )
            r.db.dataset["fingerprint"] = "other"
            r.db.search_places("california")
            assert db.call_count == 2
            r.db.search_places("Georgia")
            r.db.search_places("california")
            assert db.call_count == 4
            r.clear_cache()
            assert not r.cache.entries


def test_parallel(tmp_db):
    with GeoResolver(tmp_db, mode="direct") as r:
        calls = make_adapter_response(
            [
                dict(id=str(i), name="search_places", arguments=dict(name=n))
                for i, n in enumerate(["California", "San Francisco", "Georgia", ""])
            ]
        ).tool_calls

        def run(workers):
            t = perf_counter()
            e = ToolExecutor(r.db)
            import json

            results = [json.loads(v) for _, v in e.turn(calls, workers)]
            print(workers, perf_counter() - t)
            return results, e.nodes

        assert run(1) == run(3)
