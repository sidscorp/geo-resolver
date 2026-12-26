from typing import Any
from collections import OrderedDict
import json
import secrets
from threading import Lock
from .errors import Ambiguous, NoMatch


def server(resolver, limit=32000):
    from mcp.server.fastmcp import FastMCP

    app = FastMCP("GeoResolver")
    cache = OrderedDict()
    lock = Lock()

    @app.tool()
    def resolve(
        query: str,
        mode: str = "direct",
        strict: bool = True,
        selection: tuple[str, str] | None = None,
        context: str | None = None,
    ) -> dict[str, Any]:
        """Resolve using the same query and context as candidates, with selection=[source, id]."""
        if mode == "llm" and (context is not None or selection is not None):
            return {"code": "invalid_request"}
        options = {"strict": strict} if mode == "direct" else {}
        if context is not None:
            options["context"] = context
        if selection is not None:
            options["selection"] = selection
        try:
            result = resolver.resolve(query, mode=mode, **options)
        except Ambiguous as exc:
            return dict(code=exc.code, candidates=exc.candidates)
        except NoMatch:
            return dict(code="no_match")
        raw = json.dumps(result.geojson, ensure_ascii=True)
        if len(raw) <= limit:
            return result.geojson
        if len(raw) > 16_000_000:
            return {"code": "too_large"}
        key = secrets.token_hex(16)
        with lock:
            cache[key] = raw
            if len(cache) > 8:
                cache.popitem(last=False)
        return dict(handle=key, length=len(raw))

    @app.tool()
    def geometry(handle: str, offset: int = 0) -> dict[str, Any]:
        """Read another chunk of GeoJSON from the given character offset."""
        with lock:
            raw = cache.get(handle)
        if not raw or not 0 <= offset < len(raw):
            return {"code": "not_found"}
        return dict(
            chunk=raw[offset : offset + limit],
            next_offset=min(offset + limit, len(raw)),
        )

    @app.tool()
    def candidates(query: str, context: str | None = None) -> dict[str, Any]:
        """Rank matching geographic entities without using a model."""
        try:
            return dict(
                candidates=resolver.resolve(
                    query, mode="direct", context=context
                ).alternatives
            )
        except NoMatch:
            return dict(candidates=[])

    @app.tool()
    def reverse(lat: float, lon: float) -> dict[str, Any]:
        """Look up a covering administrative division."""
        try:
            return resolver.reverse_geocode(lat, lon)
        except NoMatch:
            return dict(code="no_match")

    return app
