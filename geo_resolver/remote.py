"""Explicit HTTP transport. No local datasets or model credentials."""

import json
import os
from shapely.geometry import shape
from .errors import NoMatch, Ambiguous
from .models import ResolverResult, TokenUsage


class ServiceError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(str(code))


def fail(detail):
    if isinstance(detail, dict):
        if detail.get("code") == "ambiguous":
            raise Ambiguous(detail["candidates"])
        detail = detail.get("code")
    if detail == "no_match":
        raise NoMatch(detail)
    if detail == "timeout":
        raise TimeoutError(detail)
    raise ServiceError(detail)


from .batch import BatchMixin


class RemoteGeoResolver(BatchMixin):
    def __init__(self, endpoint, service_key=None, timeout=60, transport=None):
        import httpx

        key = service_key or os.getenv("GEO_SERVICE_KEY")
        if key and httpx.URL(endpoint).scheme != "https":
            raise ValueError("Service keys require an HTTPS endpoint")
        self.client = httpx.Client(
            base_url=endpoint.rstrip("/") + "/v1/api/",
            timeout=timeout,
            transport=transport,
            headers={"Authorization": f"Bearer {key}"} if key else {},
        )

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self.client.close()

    def _request(self, path, body, step=None):
        import httpx

        try:
            with self.client.stream("POST", path, json=body) as response:
                if response.is_error:
                    response.read()
                    if response.status_code in (404, 409):
                        fail(response.json()["detail"])
                    fail(
                        "timeout"
                        if response.status_code == 504
                        else response.status_code
                    )
                if step is None:
                    return json.loads(response.read())
                event = None
                for line in response.iter_lines():
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    if not line.startswith("data:"):
                        continue
                    data = json.loads(line[5:])
                    if event == "result":
                        return data
                    if event == "error":
                        fail(data)
                    if event == "step":
                        step(data)
                raise ServiceError("incomplete_stream")
        except httpx.TimeoutException as exc:
            raise TimeoutError("timeout") from exc
        except httpx.HTTPError as exc:
            raise ServiceError("transport") from exc

    def reverse_geocode(self, lat, lon):
        return self._request("reverse", dict(lat=lat, lon=lon))

    def resolve(self, query, mode=None, on_step=None, **options):
        body = {"simplify_tolerance": 0, **options, "query": query, "mode": mode}
        data = self._request(
            "resolve/stream" if on_step is not None else "resolve", body, on_step
        )
        feature = data["geojson"]
        props = feature["properties"]
        return ResolverResult(
            query=query,
            geometry=shape(feature["geometry"]),
            steps=data["steps"],
            model=data.get("model"),
            usage=TokenUsage(**(data["usage"] or {})),
            provenance=props.get("provenance", {}),
            dataset=props.get("dataset", {}),
            alternatives=props.get("alternatives", []),
        )
