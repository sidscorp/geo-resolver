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
            uncached = db.call_count
            # An uncached search may run the raw fast-path probe plus the
            # computed fallback, so only relative counts are asserted.
            assert uncached >= 1
            assert (
                r.db.search_places("california")[0].name == "California"
                and db.call_count == uncached  # cache hit: no new queries
            )
            r.db.dataset["fingerprint"] = "other"
            r.db.search_places("california")
            bust = db.call_count
            assert bust > uncached  # fingerprint change busts the cache
            r.db.search_places("Georgia")
            after_georgia = db.call_count
            assert after_georgia > bust  # different args query the DB again
            r.db.search_places("california")
            assert db.call_count > after_georgia  # evicted (cache_size=1)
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


def test_expiry_and_failures(tmp_db):
    import pytest
    from geo_resolver.errors import NoMatch

    with (
        GeoResolver(tmp_db, mode="direct", cache_size=2, cache_ttl=1) as r,
        patch("geo_resolver.cache.monotonic", return_value=0) as clock,
        patch.object(r, "_resolve", wraps=r._resolve) as fn,
    ):
        r.resolve("California")
        r.resolve("California")
        assert fn.call_count == 1
        with pytest.raises(ValueError):
            r.resolve("California", mode="")
        clock.return_value = 2
        r.resolve("California")
        assert fn.call_count == 2
        for _ in range(2):
            with pytest.raises(NoMatch):
                r.resolve("Not here")
        assert fn.call_count == 4
