# geo-resolver

Natural language to GeoJSON boundary resolver. Describe a geographic region in plain English and get back a precise boundary polygon.

## Features

- **Natural language queries** — "Northern California", "Manhattan excluding Central Park", "within 50km of the Eiffel Tower"
- **Multi-source data** — searches administrative divisions, land features, water bodies, land-use areas, and points of interest from Overture Maps
- **Spatial operations** — union, intersection, difference, buffer, and directional clipping composed automatically by an LLM agent
- **Two resolution modes** — LLM-powered (complex queries, spatial compositions) or direct (no LLM, fast entity lookup with smart ranking)
- **Streaming API** — real-time step-by-step progress via Server-Sent Events
- **Multi-provider LLM** — works with any OpenAI-compatible API (OpenAI, OpenRouter, Ollama, etc.)

## Get a polygon from the hosted API

Use Python 3.10+ and a fresh virtual environment. From a checkout of this
branch, install the HTTP client and optional MCP server.

```bash
python -m pip install '.[remote,mcp]'
geo-resolve resolve "San Francisco" --mode direct --endpoint https://georesolver.snambiar.com --output sf.geojson
```

The hosted service receives your query and supplies the data. Direct mode
uses geographic lookups without model calls. For example, qualify a division
by country code (`Georgia, US`) or region (`San Francisco, California`).

```python
from geo_resolver import RemoteGeoResolver

with RemoteGeoResolver("https://georesolver.snambiar.com") as client:
    result = client.resolve("San Francisco", mode="direct")
    print(result.geometry.geom_type, result.source_ids, result.dataset)
    result.save("sf.geojson")
```

For an MCP client that supports stdio, use the absolute path printed by
`which geo-resolve` as the command if the virtual environment is outside
the client's PATH.

```json
{
  "mcpServers": {
    "geo": {
      "command": "geo-resolve",
      "args": ["mcp", "--endpoint", "https://georesolver.snambiar.com"]
    }
  }
}
```

Ask the agent to call `resolve` with `{"query":"San Francisco","mode":"direct","strict":false}`
and report the source IDs. For a large result, read `geometry` with the returned
handle starting at offset 0, then follow `next_offset` until it reaches `length`
and join the chunks before parsing the GeoJSON. Leave strict mode enabled to
inspect ambiguous matches first. To choose a candidate, repeat the query with
`"selection": ["division", "<candidate id>"]` using its source and ID.
If you supplied `context` to `candidates`, repeat it in `resolve` with direct or auto mode.
For a private service, pass its HTTPS origin and
set `GEO_SERVICE_KEY` in the client process environment.

## Local installation

```bash
pip install .  # from this checkout; use .[openai], .[anthropic] or .[google] for LLMs
```

## Data Setup

geo-resolver uses [Overture Maps](https://overturemaps.org/) data stored in local DuckDB databases. Download and build the data before first use:

```bash
# Download division boundaries (required)
geo-resolve download-data

geo-resolve build-db --source divisions
geo-resolve resolve "California" --mode direct

# Optional full setup: download additional themes (land, water, land_use, POIs)
geo-resolve download-data --theme land water land_use place

# Build indexed DuckDB databases
geo-resolve build-db --source divisions features places
```

By default, data is stored in `~/.geo-resolver/data/`. Set `GEO_RESOLVER_DATA_DIR` to use a different location.

## Quickstart

### Python API

```python
from geo_resolver import GeoResolver

# LLM mode — complex queries with spatial reasoning
with GeoResolver(model="gpt-4o") as resolver:
    result = resolver.resolve("San Francisco Bay Area")
    result.save("bay_area.geojson")
    print(f"Area: {result.area_km2:.0f} km²")

# Direct mode — fast entity lookup, no LLM needed
with GeoResolver(mode="direct") as resolver:
    result = resolver.resolve("California", mode="direct")
    result.save("california.geojson")
```

### CLI

```bash
# LLM mode (default); install .[openai], set OPENAI_API_KEY and GEO_RESOLVER_MODEL=gpt-4o
geo-resolve resolve "Northern California" --output norcal.geojson --pretty

# Direct mode (no LLM, instant)
geo-resolve resolve "San Francisco" --mode direct --output sf.geojson

# Auto mode (tries direct first, falls back to LLM)
geo-resolve resolve "Manhattan excluding Central Park" --mode auto
```

### Resolution Modes

| Mode | LLM Required | Best For |
|------|-------------|----------|
| `llm` | Yes | Complex queries, spatial compositions, landmark disambiguation |
| `direct` | No | Simple entity lookups, batch processing, offline use |
| `auto` | Optional | Tries direct first, falls back to LLM for complex queries |

## Configuration

| Environment Variable | Description | Default |
|---|---|---|
| `GEO_RESOLVER_MODEL` | LLM model identifier (e.g. `openai/gpt-4o`) | *(required for LLM mode)* |
| `GEO_RESOLVER_API_KEY` | API key for the LLM provider | — |
| `GEO_RESOLVER_BASE_URL` | Base URL for the LLM API | — |
| `GEO_RESOLVER_DATA_DIR` | Path to DuckDB data directory | `~/.geo-resolver/data` |
| `GEO_DUCKDB_MEMORY_LIMIT` | Buffer memory **per open database** (e.g. `512MiB`). Budget separately for divisions, features, places and Python geometry memory. | DuckDB default |
| `GEO_DUCKDB_THREADS` | Worker threads per database (e.g. `2` on a small host) | DuckDB default |
| `GEO_RESOLVER_CORS_ORIGINS` | Comma-separated CORS origins for the API | `http://localhost:5173` |

## Web API

Install with API dependencies:

```bash
pip install ".[api]"
```

Start the server:

```bash
uvicorn geo_resolver.api.main:app --host 127.0.0.1 --port 8012
```

Endpoints:

- `GET /api/health` — health check
- `POST /api/resolve` — synchronous resolve (JSON body: `{"query": "...", "mode": "llm|direct|auto"}`)
- `POST /api/resolve/stream` — streaming resolve via SSE

## Development

```bash
git clone https://github.com/sidscorp/geo-resolver.git
cd geo-resolver
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[api,dev]"
pytest
```

`pytest` collects `tests/test_*.py` only (see `[tool.pytest.ini_options]` in
`pyproject.toml`); a clean non-visual install needs no matplotlib. The visual
harness is a manual script, not part of the test run:

```bash
pip install geo-resolver[visual]   # contextily, matplotlib, geopandas
python tests/visual_test.py        # writes PNGs to tests/visual_results/
```

## License

[MIT](LICENSE)

### Usage privacy

`/api/usage` returns aggregates only. Application logs and resolver traces omit raw queries;
LLM requests still send prompts to your configured provider, whose retention policy applies.
SQLite query recording requires `GEO_RESOLVER_RECORD_QUERIES=1`; records older than
30 days are removed on the next write. To purge legacy records, stop the service,
run `DELETE FROM requests; VACUUM;` in the configured usage database, and apply your
retention policy separately to backups, historical logs and trace stores.

Blank queries and unsupported modes return 422. Unmatched or unfinalized
queries raise `geo_resolver.errors.NoMatch` (HTTP 404 or SSE error code
`no_match`), never a guessed largest candidate. Auto mode checks literal
names before splitting operators. Explicit point distances replace default radii.
Custom base URLs select OpenAI-compatible transport unless a provider is explicit.

`pytest -qs tests/test_quality.py` runs golden v1 offline with synthetic MIT
fixtures and scripted calls (requires the DuckDB spatial extension installed).
IoU and relative area error use coordinate space. Latencies are descriptive
(four cases, nearest-rank p95); set PRICE_PER_MILLION for blended token cost.

### Dataset snapshots

Default release `2026-12-16.0` was listed in the [public bucket](https://overturemaps-us-west-2.s3.us-west-2.amazonaws.com/?list-type=2&delimiter=/&prefix=release/).
Releases expire: pass the same `--release YYYY-MM-DD.N` to both commands and verify
schema compatibility before upgrading. Build all desired sources together including divisions.
`raw/<release>` isolates inputs. Unversioned databases remain readable until the
first successful pointer switch. Restart readers after switching and remove old
snapshot directories only after all readers exit. Use one writer per data root.

`geo-resolve pack DATA PACK us` retains entire US-coded divisions (no border clipping);
`lite` instead simplifies all divisions independently at 0.01° (possible gaps).
Both omit features/POIs. Use `geo-resolve install-pack PACK DEST FINGERPRINT`
with the trusted fingerprint printed at build; preinstall DuckDB spatial before
going offline. Out-of-coverage names can miss or match in-coverage homonyms.
Synthetic fixture: each pack 1,060,864 bytes, zero California rectangle area drift;
not a production estimate. Data isn't covered by the code license: retain
[Overture and upstream attribution](https://docs.overturemaps.org/attribution/)
and comply with applicable licenses including ODbL share-alike before redistribution.

Directional clipping is approximate: `policy="full"` bisects the entire envelope,
`primary` uses the largest polygon in square degrees (ties by lowest bounds then WKB).
Both cut all components. Buffers use local azimuthal equidistant offsets, with
point ring vertices tested within 0.1%; wide polygon offsets are approximate.
Extents above 30° after longitude unwrapping, pole crossings and radii above
1,000 km are unsupported. Long edges across ±180° mean the short crossing.

### Selection and reverse lookup

Use `resolver.resolve('Georgia', mode='direct', context='US', strict=True,
candidate_limit=5)` or `selection=('division', id)` within the candidate window.
CLI equivalents: `--strict`, `--context US`, `--selection division ID` and `--policy primary`.
Two-letter country codes take precedence even outside a regional pack's coverage.
For example, use `CA` for Canada and `California` or `US-CA` for the US state in division searches.
Water searches use Overture's territorial boundary for country contexts when available.
Older databases use the land boundary. Rebuild divisions from the full division area
download to include offshore waters.
Strict selection raises `Ambiguous` for two exact names or scores within two
points. Rankings are heuristics, not probabilities. Inspect `.alternatives`;
`.provenance` includes only selected inputs. Use `geo_resolver.models.replay(tree,
lookup)` with a function returning the source geometry by source and ID from
the same dataset. API GeoJSON properties include the tree for unsimplified results.

`geo-resolve reverse 37.75 -122.4`, `resolver.reverse_geocode(lat, lon)` and
POST `/api/reverse` with `lat` and `lon` return covering land divisions, most
specific subtype first, then lowest ID, including edges. NoMatch includes ocean.
Only out-of-range swaps can be detected. No model call is required.

### Service v1 and clients

Install `.[api]`, set `GEO_RESOLVER_DATA_DIR`, and run
`uvicorn geo_resolver.api.main:app --host 127.0.0.1`. `/v1/api` aliases `/api`;
see `/docs` for schemas. POST `/resolve` or `/resolve/stream` with JSON
`{"query":"California","mode":"direct","simplify_tolerance":0}`. SSE sends
`step` then `result` or `error` with a code. 409 means ambiguous, 429 busy or
quota, 503 unavailable, 504 deadline. GET `/ready` checks local divisions.

Before external exposure: require TLS and a nonempty `GEO_SERVICE_KEY` (Bearer,
separate from model keys; absent means open), restrict CORS and request size,
set `GEO_REQUESTS_PER_MINUTE` (global per process including probes, default unlimited),
set `GEO_DEADLINE_SECONDS` (default 300), disable proxy buffering, and configure
provider timeouts, budgets and global rate limits upstream. In-flight native calls
can outlive a disconnect/deadline and retain one of three slots until they exit.
Verify readiness and data attribution, then smoke-test direct and stream before rollout.

With `.[remote]` and `GEO_SERVICE_KEY`, use `geo-resolve resolve California --mode direct
--endpoint https://example.org` or `RemoteGeoResolver('https://example.org',timeout=60)`
from `geo_resolver` as a context manager; pass `on_step=print` for SSE. First
fixture polygon took ~29 ms in-process; excludes setup and network.

With `.[mcp]`, configure `{"mcpServers":{"geo":{"command":"geo-resolve","args":["mcp"]}}}`.
For remote add `--endpoint` and URL to args. `resolve` defaults to strict direct;
read large results using `geometry(handle,offset)` until next_offset equals length.
Handles are process-local (last eight, up to 16M characters each).

### Lookup performance

Rebuild for NFC + lowercase exact name columns and envelope prefilters;
legacy tables stage exact searches from cheapest to richest: an indexed
raw-equality probe (the pre-normalization predicate), then a `lower()`
case-folding probe for case variants, then the computed
`lower(nfc_normalize(...))` form for non-ASCII queries the probes missed
(for pure-ASCII queries it cannot add rows), with the ILIKE substring
scan as the final fallback. Canonically-cased queries therefore match the
pre-normalization exact stage without any per-row normalization.
`python tests/bench_lookup.py` compares 40k synthetic cells. On this VM warm
reverse p50/p95 ms: WKB 11.73/11.97, envelopes 0.96/1.12, native R-tree
0.52/0.62. Envelopes used 1.85 MB vs 1.59/5.52 MB respectively and retained
WKB compatibility. Single normalized index probe p50 0.23 vs substring scan
1.83 ms; combined multilingual predicates may still scan. Not global timings.

`GeoResolver(...,cache_size=64,cache_ttl=300,search_workers=3)` enables
per-instance in-memory result and entity caches (entries, seconds; disabled by
default) and independent model searches (1–4, default serial; four shared
worker threads). Fixture turn: 11 ms serial vs 6 ms parallel in one run.
`clear_cache()` invalidates both. Reopen the resolver after dataset changes.

### Analytics

`geo-resolve resolve California --mode direct --format wkb -o ca.bin` writes
raw WKB (omit `-o` for binary stdout); `hex` and `wkt` are text. Python
`result.wkb` and `.wkt` are geometry only (EPSG:4326, longitude then latitude).
`sql, params = result.predicate('geom','duckdb','covers')` returns an expression
and separate binary parameters: `con.execute('SELECT * FROM events WHERE '+sql, params)`
with spatial loaded. Use `postgis` with psycopg and SRID 4326 geometry. Only
simple column identifiers; covers includes edges, intersects allows partial overlap.

`resolver.resolve_batch(['California','California'],workers=2,mode='direct')`
returns ordered outcomes with status, optional result and duplicate flag.
Default 100 rows (max 1000), 1–8 workers; use serial for non-thread-safe clients.
Pass a threading Event as `cancel` to skip queued work. CLI `geo-resolve batch`
reads up to 100 JSONL objects with `query` on stdin. POST `/v1/api/batch` with
`{"queries":["California",null]}` allows 50 rows per request. With `.[tables]`:

```python
import polars as pl, geopandas as gpd
from geo_resolver import GeoResolver
with GeoResolver(mode='direct') as r:
    data = {'region': ['California', None]}
    geo = r.enrich(gpd.GeoDataFrame(data), 'region')
    binary = r.enrich(pl.DataFrame(data), 'region', metadata=True)
```

Polars wheels: the standard `polars` package ships SIMD-optimized wheels;
on older x86-64 hosts these can crash (illegal instruction) at import. For
such hosts install the LTS build, which provides the same `polars` package
and API:

```bash
pip install ".[tables-lts-cpu]"   # polars-lts-cpu + geopandas
```

Install `.[tables]` (standard polars) or `.[tables-lts-cpu]` — never both in
one environment, since both provide the `polars` package.

### Collections and corridors

`r.collection('list_children',parent_id=id,subtype='county',offset=0,limit=50)`
returns a FeatureSet. CLI: `geo-resolve collection list_children '{"parent_id":"d1"}'`.
POST `/v1/api/collection` with `method` and `params` (the same keyword arguments).
`.geojson` keeps overlapping members separate, missing child geometries null,
empty results as `features:[]`, and flags `truncated` beyond limit (max 100).
Children use direct parent links only. Other methods:

- `bordering`: `source_id`, `subtype`, optional `country`. Exact shared line,
  no corner contacts or snapping; gaps in source data can omit neighbors.
  Synthetic Mexico fixture returns `d1` for US regions, not a real boundary.
- `within`: `source_id`, `category` (e.g. park), `source` (land_use, land,
  water or poi), `relation` (covers including boundary, or intersects).
- `nearest`: `lat`, `lon`, `radius_km` and POI `category` or `name`;
  point-to-point ellipsoidal km, then ID. Only downloaded categories qualify.

`r.corridor(distance_km=1,route=geojson_line)` buffers the supplied LineString
by 1 km per side. Or pass longitude/latitude pairs `start`, `end` with
`straight=True` (approximation) or `alias='I-95'`. POST `/v1/api/corridor`
accepts the same fields. For roads add `segment` to download themes and
`roads` to build sources alongside divisions. This is **not navigation**:
only complete motorway/trunk/primary segments with exact matching endpoints,
undirected, no traffic restrictions, no snapping or partial-route clipping.
Ramps/links filtered; disconnected or multiple paths require clarification.
Missing data never falls back to a straight line.

### Optional GIS outputs

`.[parquet]`: `result.to_parquet('areas.parquet')`, CLI `resolve --format parquet
-o areas.parquet` or `collection ... --parquet areas.parquet`. One WKB row per
feature with longitude-first CRS84 and JSON-encoded IDs, dataset and provenance.
Use GeoJSON or Parquet for labeled collections; WKB/WKT are single geometry only.

`.[cells]`: `result.cells('h3',7,cap=10000)` or `result.cells('s2',12)` on
polygons/collections. Sorted unique strings, center inclusion, not full coverage;
small areas may disappear and edges are approximate. Width >180° denotes a
dateline crossing. Large candidate searches may be rejected before enumeration.
Join `SELECT * FROM events WHERE h3_cell IN (SELECT unnest(?))` binding the
list as one parameter, with event cells computed at the same resolution.
