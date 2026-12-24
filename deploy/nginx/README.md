# GeoResolver nginx deployment notes (example only — not applied)

`georesolver.example.conf` is a tracked template for hosting the GeoResolver
backend and frontend on one host. It is **not applied** by this change;
applying it, reloading nginx, and restarting services remain owner-only
steps.

## Why both prefixes

The FastAPI app mounts its router twice (`geo_resolver/api/main.py`):

- `app.include_router(router)` → `/api/...`
- `app.include_router(router, prefix="/v1")` → `/v1/api/...`

The web frontend calls `/api/...`; the Python remote client
(`geo_resolver.remote`) hard-codes `/v1/api/`. Production nginx historically
proxied only `/api/`, so `/v1/api/health` fell through to the SPA fallback
and returned `index.html` with HTTP **200**. The template proxies both
prefixes with URI preserved (no rewrites), so each request reaches the
backend path it names.

## Backend environment: credentials and quota (placeholders only)

Set these in the service environment (e.g. a systemd drop-in
`/etc/systemd/system/geo-resolver.service.d/env.conf`), never in nginx and
never in the repository:

```ini
[Service]
Environment=GEO_SERVICE_KEY=<random-secret>      # omit to run unauthenticated
Environment=GEO_REQUESTS_PER_MINUTE=<n>          # 0 disables the quota
Environment=GEO_DEADLINE_SECONDS=300             # backend resolve deadline
```

Notes:

- When `GEO_SERVICE_KEY` is set, every API client must send
  `Authorization: Bearer <random-secret>`; `geo_resolver.remote` does this
  when constructed with `api_key=...`, and the MCP/CLI clients accept a key
  as well. Rotate by editing the drop-in and restarting the service
  (owner-only step).
- `GEO_REQUESTS_PER_MINUTE` is enforced in-process per worker; keep it in
  sync with any edge-level rate limiting.
- The nginx template intentionally contains **no secrets**. If nginx must
  inject the key for a trusted internal caller, do it with a
  `map`/`include` from a root-readable file outside the repo — not inline.

## Proxy behavior in the template

- `/api/` and `/v1/api/` → `127.0.0.1:8012` with the URI preserved
  (`proxy_pass .../api/` and `.../v1/api/`, no `rewrite`).
- Dedicated unbuffered locations for `/api/resolve/stream` and
  `/v1/api/resolve/stream` (`proxy_buffering off`, HTTP/1.1, cleared
  `Connection` header, `gzip off`) so SSE events arrive per-event.
- `Host`, `X-Real-IP`, `X-Forwarded-For`, `X-Forwarded-Proto` set on every
  proxied request.
- `proxy_read_timeout 310s` — slightly above the backend's 300-second
  `GEO_DEADLINE_SECONDS` default, so the backend's structured
  `{"code": "timeout"}` 504 reaches the client instead of nginx's generic
  gateway timeout. If you raise the backend deadline, raise this above it.

## Smoke checks (content-based, not status-code-only)

The historical failure mode was `HTTP 200` with HTML from the SPA fallback,
so assert on response bodies:

```bash
HOST=<domain>

# Health on both prefixes must answer backend JSON, not index.html
curl -fsS "https://$HOST/api/health"    | grep -q '"status":"ok"' || echo "FAIL /api/health"
curl -fsS "https://$HOST/v1/api/health" | grep -q '"status":"ok"' || echo "FAIL /v1/api/health"

# The bug this guards against: HTML masquerading as a healthy response
curl -s "https://$HOST/v1/api/health" | grep -qi '<html>' && echo "FAIL: SPA fallback served for /v1/api/health"

# SSE must actually stream events (not buffer until close)
curl -fsSN -X POST "https://$HOST/v1/api/resolve/stream" \
  -H 'Content-Type: application/json' -H "Authorization: Bearer <service-key>" \
  -d '{"query":"California","mode":"direct"}' --max-time 60 | head -n 8
# Expect `event: step` lines and an `event: result` with GeoJSON.

# Error path returns a structured SSE error event, not HTML
curl -fsSN -X POST "https://$HOST/v1/api/resolve/stream" \
  -H 'Content-Type: application/json' -H "Authorization: Bearer <service-key>" \
  -d '{"query":"zzqqxxyy no such place","mode":"direct"}' --max-time 60 | head -n 8
# Expect `event: error` with `{"code": "no_match"}`.

# Sync endpoints on both prefixes
curl -fsS -X POST "https://$HOST/api/resolve" \
  -H 'Content-Type: application/json' -H "Authorization: Bearer <service-key>" \
  -d '{"query":"California","mode":"direct"}' | grep -q '"bounds"' || echo "FAIL /api/resolve"
```

## Owner-only gates (not part of this change)

1. Copy the template into `/etc/nginx/sites-available/`, fill placeholders,
   and `nginx -t` before any reload.
2. Apply/reload nginx and confirm the smoke checks above.
3. Restart `geo-resolver.service` if the credential/quota environment
   changes.
4. Full Overture data rebuild, real road-connectivity verification, actual
   PostGIS checks, and approved live-model/cost checks remain separate,
   owner-run validations.
