from typing import Literal
from pydantic import BaseModel, Field


class ResolveRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000, pattern=r"\S")
    simplify_tolerance: float = Field(0.001, ge=0, le=1)
    mode: Literal["llm", "direct", "auto"] | None = (
        None  # "llm", "direct", "auto", or None for default
    )
    context: str | None = Field(None, max_length=200)
    selection: tuple[str, str] | None = None
    strict: bool = False
    candidate_limit: int = Field(5, ge=1, le=20)
    policy: Literal["primary", "full"] = "full"

    def options(self):
        return self.model_dump(
            exclude_defaults=True, exclude={"query", "simplify_tolerance", "mode"}
        )


class UsageResponse(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class ResolveResponse(BaseModel):
    model: str | None = None
    query: str
    geojson: dict
    bounds: list[float]
    area_km2: float
    geometry_type: str
    steps: list[dict]
    usage: UsageResponse | None = None


class Coordinates(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
