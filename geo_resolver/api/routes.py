import asyncio
from collections import deque
import hmac
import json
import os
import threading
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from dataclasses import replace
from sse_starlette.sse import EventSourceResponse

from ..errors import NoMatch, Ambiguous
from ..models import operation
from .schemas import ResolveRequest, ResolveResponse, Coordinates
from .dependencies import get_resolver
from .usage_tracker import log_request, get_stats

RESOLVE_TIMEOUT_SECONDS = 300
_resolve_semaphore = threading.BoundedSemaphore(3)
_recent = deque()
_lock = threading.Lock()


def authorize(request: Request):
    key = os.getenv("GEO_SERVICE_KEY")
    if key and not hmac.compare_digest(
        request.headers.get("authorization", "").encode(), ("Bearer " + key).encode()
    ):
        raise HTTPException(401, "unauthorized")
    quota = int(os.getenv("GEO_REQUESTS_PER_MINUTE", "0"))
    if quota > 0:
        with _lock:
            now = time.monotonic()
            while _recent and _recent[0] <= now - 60:
                _recent.popleft()
            if len(_recent) >= quota:
                raise HTTPException(429, "quota")
            _recent.append(now)


router = APIRouter(prefix="/api", dependencies=[Depends(authorize)])


@router.get("/health")
def health():
    return {"status": "ok"}


@router.get("/ready")
def ready():
    try:
        resolver = get_resolver()
        resolver.db.get_subtypes()
        return {"status": "ready", "dataset": resolver.db.dataset}
    except Exception:
        raise HTTPException(503, "data_unavailable")


def failure(exc):
    if isinstance(exc, NoMatch):
        return 404, exc.code
    if isinstance(exc, Ambiguous):
        return 409, dict(code=exc.code, candidates=exc.candidates)
    if isinstance(exc, FileNotFoundError):
        return 503, "data_unavailable"
    if getattr(exc, "code", None) == "unsupported_route":
        return 422, exc.code
    if isinstance(exc, ValueError):
        return 422, "invalid_request"
    return 500, "Internal server error"


def payload(result, tolerance):
    if tolerance:
        simplified = result.geometry.simplify(tolerance, preserve_topology=True)
        if not simplified.equals_exact(result.geometry, 0):
            provenance = result.provenance
            if provenance:
                provenance = operation(
                    "simplify", [provenance], tolerance=tolerance, preserve_topology=True
                )
            result = replace(result, geometry=simplified, provenance=provenance)
    return dict(
        query=result.query,
        model=result.model,
        geojson=result.geojson,
        bounds=list(result.bounds),
        area_km2=result.area_km2,
        geometry_type=result.geometry.geom_type,
        steps=result.steps,
        usage=vars(result.usage)
        if result.usage and result.usage.total_tokens
        else None,
    )


def run(req, step):
    start = time.monotonic()
    try:
        result = get_resolver().resolve(
            req.query, on_step=step, mode=req.mode, **req.options()
        )
        data = payload(result, req.simplify_tolerance)
    except Exception:
        log_request(
            query=req.query,
            mode=req.mode,
            status="error",
            error="failed",
            latency_s=time.monotonic() - start,
        )
        raise
    log_request(
        query=req.query,
        mode=req.mode,
        model=result.model,
        latency_s=time.monotonic() - start,
        **(data["usage"] or {}),
    )
    return data


async def submit(fn, *args):
    if not _resolve_semaphore.acquire(blocking=False):
        raise HTTPException(429, "busy")

    def worker():
        try:
            return fn(*args)
        finally:
            _resolve_semaphore.release()

    try:
        future = asyncio.get_running_loop().run_in_executor(None, worker)
    except Exception:
        _resolve_semaphore.release()
        raise
    future.add_done_callback(lambda f: None if f.cancelled() else f.exception())
    return future


def timeout():
    return float(os.getenv("GEO_DEADLINE_SECONDS", str(RESOLVE_TIMEOUT_SECONDS)))


async def bounded(fn, *args):
    future = await submit(fn, *args)
    try:
        return await asyncio.wait_for(asyncio.shield(future), timeout())
    except asyncio.TimeoutError:
        raise HTTPException(504, "timeout")
    except Exception as exc:
        raise HTTPException(*failure(exc))


@router.post("/resolve", response_model=ResolveResponse)
async def resolve(req: ResolveRequest):
    return await bounded(run, req, None)


@router.post("/reverse")
async def reverse(req: Coordinates):
    return await bounded(lambda: get_resolver().reverse_geocode(req.lat, req.lon))


@router.post("/resolve/stream")
async def resolve_stream(req: ResolveRequest):
    loop = asyncio.get_running_loop()
    q = asyncio.Queue()
    closed = threading.Event()
    deadline = loop.time() + timeout()

    def on_step(step):
        if closed.is_set():
            raise TimeoutError()
        loop.call_soon_threadsafe(q.put_nowait, ("step", step))

    future = await submit(run, req, on_step)

    def finish(done):
        try:
            event = ("result", done.result())
        except Exception as exc:
            _, detail = failure(exc)
            event = ("error", detail if isinstance(detail, dict) else {"code": detail})
        q.put_nowait(event)

    future.add_done_callback(finish)

    async def events():
        try:
            while True:
                try:
                    name, data = await asyncio.wait_for(q.get(), deadline - loop.time())
                except asyncio.TimeoutError:
                    name, data = "error", {"code": "timeout"}
                yield {"event": name, "data": json.dumps(data)}
                if name != "step":
                    break
        finally:
            closed.set()

    return EventSourceResponse(
        events(),
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@router.get("/usage")
def usage(days: int = 30):
    return get_stats(days=days)


from pydantic import BaseModel, Field
from typing import Literal


class Batch(BaseModel):
    queries: list[str | None] = Field(max_length=50)
    mode: Literal["direct", "auto", "llm"] = "direct"


@router.post("/batch")
async def batch(req: Batch):
    stop = threading.Event()
    try:
        return await bounded(
            lambda: [
                o.to_dict()
                for o in get_resolver().resolve_batch(
                    req.queries, mode=req.mode, cancel=stop
                )
            ]
        )
    finally:
        stop.set()


class CollectionRequest(BaseModel):
    method: Literal["list_children", "within", "nearest", "bordering"]
    params: dict


class CorridorRequest(BaseModel):
    distance_km: float = Field(gt=0, le=1000)
    start: tuple[float, float] | None = None
    end: tuple[float, float] | None = None
    route: dict | None = None
    alias: str | None = None
    straight: bool = False


@router.post("/collection")
async def collection(req: CollectionRequest):
    def call():
        try:
            return get_resolver().collection(req.method, **req.params).geojson
        except TypeError as e:
            raise ValueError("Invalid parameters") from e

    return await bounded(call)


@router.post("/corridor")
async def corridor(req: CorridorRequest):
    return await bounded(lambda: get_resolver().corridor(**req.model_dump()).geojson)
