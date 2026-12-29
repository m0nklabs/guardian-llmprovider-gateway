# G0-01 — Endpoint, Auth and Route Matrix

Baseline inventory required by `docs/ROADMAP.md` §4 G0 and backlog row G0-01. It
links every route registered on both FastAPI apps to the handler that serves it,
the authentication dependency the code applies, the required privilege scope
(enforced since G1-01), and the test that invokes it.

**Guard:** `tests/unit/test_g0_endpoint_matrix.py` collects both apps and fails
when this file and the code disagree — including the `Scope` column, which must
equal the declaration in `app/proxy/scopes.py:ROUTE_SCOPES`.

**Route count: 59 — 43 proxy, 16 dashboard.** One row per `(method, path)` of a
registered route object; `HEAD` is folded into `GET` (Starlette adds it to every
`GET` route) and a method-less route is classified by kind: a `Mount` is one
`MOUNT` row, a WebSocket route is `WEBSOCKET`, anything else is `OTHER`. Both apps
also register the four FastAPI documentation routes; they are listed because they
are reachable, not because they belong to the Guardian API.

## Reading the columns

- **Auth dependency** — the dependency present in the route's own `dependant`
  graph. `none` means the handler takes no auth dependency at all. HTTP routes
  use `verify_api_key`; the WebSocket route uses `verify_websocket_api_key`.
  Both wrappers end in the same authenticator, which enforces the key store,
  route scope (`app/proxy/scopes.py:ROUTE_SCOPES`), admission rate limit and
  attribution before the handler runs — and for a WebSocket, before the
  handshake is accepted; a failed WebSocket check sends the same HTTP-shaped
  status and `detail` denial and returns without running the handler.
- **Privilege class** — the class the handler's semantics require:
  `public` = reachable without a key by design; `client` = an authenticated
  caller acting on its own models and requests; `operator` = process/model
  lifecycle (restart-equivalent impact) plus the read-only operational
  surfaces a monitoring credential renders; `admin` = the key store, runtime
  configuration and shared control state (keys, catalogs, scaler, sessions,
  diagnostics); `capture-export` = capture payload data (WAL status/rotation and
  export), i.e. prompt content; `notices-read` = the engine-routing notice record
  only, granted to a monitoring credential that must not gain inference or
  lifecycle control.
  Since G1-01 the class **is** the required scope and the code enforces it: the
  auth dependency resolves the matched route's declaration from
  `app/proxy/scopes.py:ROUTE_SCOPES` and authorizes the caller's key against it
  (`docs/decisions/G1-01-privilege-scopes.md`). A key holds its declared
  scopes; `admin` implies `operator`, `client` and `capture-export`, and
  `operator` implies `client`. A legacy key with no `metadata.scopes` keeps the
  old flat access only until `auth.scopes_enforced_after`.
- **Scope** — the enforced requirement, identical to the privilege class. `public`
  routes take no auth dependency; every other row is an entry in
  `ROUTE_SCOPES`, keyed by the route **template**, so a parameterised or
  catch-all path cannot borrow another route's privilege.
- **Covering tests** — up to three tests that invoke the route: an HTTP request
  through the app, or a direct `await` of the endpoint function. `none` means no
  test invokes it. Two markers:
  - `†` — delegate-level: the test calls the implementation the handler
    delegates to (`app.gateway.*`), not the handler itself, so a route-level
    auth or wiring regression would not be caught by it.
  - `tests/integration/…` — live-service test, deselected by default; run with
    `-m integration` against a running Guardian.
- **Handler** — for repo code, the `def` line of the endpoint (`file.py:line`);
  the guard fails when a handler moves out of the documented line range, so a
  stale row cannot survive. Framework-owned handlers carry the module only
  (`fastapi/applications.py`), because pinning a line inside an installed
  dependency would turn the guard red on a routine version bump; the guard still
  checks that the module resolves in the installed package.

## Proxy surface — `app.proxy.server:app` (`:11434`)

| # | Surface | Method | Path | Handler | Auth dependency | Privilege | Scope | Covering tests |
|---|---------|--------|------|---------|-----------------|-----------|-------|----------------|
| 1 | proxy | GET | `/openapi.json` | `fastapi/applications.py` | none | public | public | none |
| 2 | proxy | GET | `/docs` | `fastapi/applications.py` | none | public | public | none |
| 3 | proxy | GET | `/docs/oauth2-redirect` | `fastapi/applications.py` | none | public | public | none |
| 4 | proxy | GET | `/redoc` | `fastapi/applications.py` | none | public | public | none |
| 5 | proxy | POST | `/api/chat` | `app/proxy/server.py:1224` | `verify_api_key` | client | client | `tests/unit/test_model_switch_verification.py::test_ollama_chat_fails_closed_when_backend_serves_other_model`<br>`tests/unit/test_model_switch_verification.py::test_ollama_chat_same_model_reload_still_succeeds` |
| 6 | proxy | POST | `/api/generate` | `app/proxy/server.py:1232` | `verify_api_key` | client | client | `tests/unit/test_model_switch_verification.py::test_ollama_generate_fails_closed_when_backend_serves_other_model` |
| 7 | proxy | GET | `/api/tags` | `app/proxy/server.py:1240` | `verify_api_key` | client | client | `tests/integration/test_live_inference.py::TestRestartRace::test_api_tags` |
| 8 | proxy | GET | `/healthz` | `app/proxy/server.py:1249` | none | public | public | none |
| 9 | proxy | GET | `/v1/models` | `app/proxy/server.py:1296` | `verify_api_key` | client | client | `tests/unit/test_server.py::test_list_models_includes_cloud_models`<br>`tests/unit/test_server.py::test_list_models_includes_vision_metadata`<br>`tests/unit/test_server.py::test_list_models_includes_failover_groups` |
| 10 | proxy | GET | `/v1/models/{model_id:path}/endpoints` | `app/proxy/server.py:1302` | `verify_api_key` | client | client | `tests/unit/test_model_endpoints.py::test_cloud_model_served_by_two_providers_yields_two_endpoints` †<br>`tests/unit/test_model_endpoints.py::test_unserved_model_gets_no_fabricated_endpoint` †<br>`tests/unit/test_model_endpoints.py::test_cloud_access_disabled_returns_403` † |
| 11 | proxy | GET | `/v1/models/{model_id:path}` | `app/proxy/server.py:1317` | `verify_api_key` | client | client | `tests/unit/test_server.py::test_get_model_metadata_resolves_public_alias`<br>`tests/unit/test_server.py::test_get_model_metadata_returns_cloud_model`<br>`tests/unit/test_server.py::test_get_model_metadata_returns_404_for_unknown_failover_group` |
| 12 | proxy | POST | `/api/show` | `app/proxy/server.py:1327` | `verify_api_key` | client | client | `tests/unit/test_server.py::test_ollama_show_reports_context_for_cloud_model`<br>`tests/unit/test_server.py::test_show_model_failover_address_stays_cloud_branch` |
| 13 | proxy | POST | `/admin/unload` | `app/proxy/server.py:1335` | `verify_api_key` | operator | operator | `tests/unit/test_lifespan_caretaker.py::test_admin_unload_delegates_to_caretaker`<br>`tests/unit/test_lifespan_caretaker.py::test_admin_unload_falls_back_to_local_unload_on_caretaker_unavailable`<br>`tests/unit/test_lifespan_caretaker.py::test_admin_unload_503_on_definitive_caretaker_refusal` |
| 14 | proxy | POST | `/admin/load` | `app/proxy/server.py:1457` | `verify_api_key` | operator | operator | `tests/unit/test_server.py::test_admin_load_returns_400_for_runtime_override_validation_error`<br>`tests/unit/test_server.py::test_admin_load_passes_kv_type_runtime_override` |
| 15 | proxy | GET | `/api/keys` | `app/proxy/server.py:1466` | `verify_api_key` | operator | operator | `tests/unit/test_dashboard_read_scopes.py::test_operator_key_is_authorized_on_read_routes` |
| 16 | proxy | POST | `/api/keys` | `app/proxy/server.py:1472` | `verify_api_key` | admin | admin | none |
| 17 | proxy | GET | `/api/cloud/ratelimit-stats` | `app/proxy/server.py:1479` | `verify_api_key` | admin | admin | none |
| 18 | proxy | GET | `/api/cloud/providers` | `app/proxy/server.py:1485` | `verify_api_key` | admin | admin | none |
| 19 | proxy | GET | `/api/cloud/catalog` | `app/proxy/server.py:1491` | `verify_api_key` | operator | operator | `tests/unit/test_server.py::test_list_cloud_catalog_admin_reports_provider_state` |
| 20 | proxy | POST | `/api/cloud/catalog/refresh` | `app/proxy/server.py:1497` | `verify_api_key` | admin | admin | `tests/unit/test_server.py::test_refresh_cloud_catalog_admin_force_refresh` |
| 21 | proxy | POST | `/api/config/reload` | `app/proxy/server.py:1512` | `verify_api_key` | admin | admin | `tests/unit/test_config_reload.py::test_admin_reload_config_orchestrates_all_subsystems` †<br>`tests/unit/test_config_reload.py::test_reload_config_skips_retry_defaulting_when_settings_failed` † |
| 22 | proxy | GET | `/api/cloud/models` | `app/proxy/server.py:1532` | `verify_api_key` | admin | admin | none |
| 23 | proxy | GET | `/api/crashes` | `app/proxy/server.py:1539` | `verify_api_key` | admin | admin | none |
| 24 | proxy | GET | `/api/status` | `app/proxy/server.py:1545` | `verify_api_key` | admin | admin | `tests/integration/test_live_inference.py::TestStatus::test_api_status`<br>`tests/integration/test_live_inference.py::TestRestartRace::test_api_status_vram_fields` |
| 25 | proxy | GET | `/api/capture/status` | `app/proxy/server.py:1551` | `verify_api_key` | capture-export | capture-export | none |
| 26 | proxy | POST | `/api/capture/rotate` | `app/proxy/server.py:1557` | `verify_api_key` | capture-export | capture-export | none |
| 27 | proxy | GET | `/metrics` | `app/proxy/server.py:1566` | `verify_api_key` | client | client | `tests/unit/test_privilege_scopes.py::TestMetricsGate::test_client_key_gets_the_same_prometheus_payload`<br>`tests/unit/test_privilege_scopes.py::TestMetricsGate::test_unauthenticated_metrics_is_the_existing_typed_401`<br>`tests/integration/test_live_inference.py::TestRestartRace::test_metrics_endpoint` |
| 28 | proxy | GET | `/api/scaler` | `app/proxy/server.py:1585` | `verify_api_key` | admin | admin | none |
| 29 | proxy | PUT | `/api/scaler` | `app/proxy/server.py:1591` | `verify_api_key` | admin | admin | none |
| 30 | proxy | POST | `/api/scaler/reset` | `app/proxy/server.py:1597` | `verify_api_key` | admin | admin | none |
| 31 | proxy | POST | `/api/scaler/recommend` | `app/proxy/server.py:1603` | `verify_api_key` | admin | admin | none |
| 32 | proxy | GET | `/v1/queue/status` | `app/proxy/server.py:1612` | `verify_api_key` | client | client | `tests/integration/test_live_inference.py::TestQueueBehavior::test_status_shows_active_during_inference`<br>`tests/integration/test_live_inference.py::TestRestartRace::test_queue_status` |
| 33 | proxy | GET | `/v1/queue/requests/{request_id}` | `app/proxy/server.py:1618` | `verify_api_key` | client | client | `tests/unit/test_server.py::test_queue_request_status_endpoint_returns_snapshot`<br>`tests/unit/test_server.py::test_queue_request_status_endpoint_is_isolated_per_api_key` |
| 34 | proxy | DELETE | `/v1/queue/requests/{request_id}` | `app/proxy/server.py:1624` | `verify_api_key` | client | client | `tests/unit/test_server.py::test_cancel_queue_request_endpoint_marks_running_request` |
| 35 | proxy | GET | `/v1/{path:path}` | `app/proxy/server.py:1632` | `verify_api_key` | client | client | `tests/unit/test_v1_path_bound.py::test_get_passthrough_forwards_a_legitimate_path_and_its_query`<br>`tests/unit/test_v1_path_bound.py::test_get_passthrough_refuses_a_dot_segment`<br>`tests/unit/test_v1_path_bound.py::test_get_route_refuses_an_unapproved_backend_destination` |
| 36 | proxy | POST | `/v1/audio/speech` | `app/proxy/server.py:1762` | `verify_api_key` | client | client | `tests/unit/test_tts_route.py::test_success_primary_provider_and_expanded_keys` †<br>`tests/unit/test_tts_routes.py::test_cloud_route_forwards_canonical_payload` †<br>`tests/unit/test_tts_routes.py::test_cloud_route_failure_is_exact_no_local_fallback` † |
| 37 | proxy | POST | `/v1/audio/transcriptions` | `app/proxy/server.py:1768` | `verify_api_key` | client | client | `tests/unit/test_stt_routes.py::test_cloud_route_forwards_brand_model_id_and_language` †<br>`tests/unit/test_stt_routes.py::test_unknown_provider_returns_404_model_not_served` †<br>`tests/unit/test_stt_routes.py::test_cloud_error_body_never_reaches_client_detail` † |
| 38 | proxy | WEBSOCKET | `/v1/realtime` | `app/proxy/server.py:1774` | `verify_websocket_api_key` | client | client | `tests/unit/test_realtime_proxy.py::test_handshake_relays_text_binary_and_upstream_close`<br>`tests/unit/test_realtime_proxy.py::test_restricted_key_cannot_start_unlisted_model`<br>`tests/unit/test_realtime_proxy.py::test_idle_session_closes_with_normal_closure` |
| 39 | proxy | POST | `/v1/{path:path}` | `app/proxy/server.py:1786` | `verify_api_key` | client | client | `tests/unit/test_model_switch_verification.py::test_v1_switch_verify_fails_closed_when_backend_serves_other_model`<br>`tests/unit/test_grammar_passthrough.py::test_local_passthrough_preserves_all_gcd_fields_byte_identical`<br>`tests/unit/test_server.py::test_v1_post_forwards_cloud_model_to_provider_not_local`<br>`tests/unit/test_v1_path_bound.py::test_post_passthrough_refuses_a_dot_segment_before_reading_the_body`<br>`tests/unit/test_v1_path_bound.py::test_nonstreaming_inference_hop_sends_the_validated_v1_url` |
| 40 | proxy | POST | `/api/session/save` | `app/proxy/server.py:1984` | `verify_api_key` | admin | admin | none |
| 41 | proxy | POST | `/api/session/load` | `app/proxy/server.py:1990` | `verify_api_key` | admin | admin | none |
| 42 | proxy | GET | `/api/session/list` | `app/proxy/server.py:1996` | `verify_api_key` | admin | admin | none |
| 43 | proxy | GET | `/api/engine-notices` | `app/proxy/server.py:1503` | `verify_api_key` | notices-read | notices-read | `tests/unit/test_engine_notices.py::test_recording_appends_one_json_line_per_change` |

## Dashboard surface — `app.main:app` (`127.0.0.1:11437`)

| # | Surface | Method | Path | Handler | Auth dependency | Privilege | Scope | Covering tests |
|---|---------|--------|------|---------|-----------------|-----------|-------|----------------|
| 1 | dashboard | GET | `/openapi.json` | `fastapi/applications.py` | none | public | public | none |
| 2 | dashboard | GET | `/docs` | `fastapi/applications.py` | none | public | public | none |
| 3 | dashboard | GET | `/docs/oauth2-redirect` | `fastapi/applications.py` | none | public | public | none |
| 4 | dashboard | GET | `/redoc` | `fastapi/applications.py` | none | public | public | none |
| 5 | dashboard | MOUNT | `/static` | `app/main.py:73` | none | public | public | none |
| 6 | dashboard | GET | `/` | `app/main.py:98` | none | public | public | none |
| 7 | dashboard | GET | `/favicon.ico` | `app/main.py:102` | none | public | public | none |
| 8 | dashboard | GET | `/api/stats` | `app/main.py:108` | `verify_api_key` | operator | operator | `tests/unit/test_main.py::test_get_stats_includes_api_usage` |
| 9 | dashboard | GET | `/api/benchmark` | `app/main.py:195` | `verify_api_key` | operator | operator | `tests/unit/test_dashboard_read_scopes.py::test_operator_key_is_authorized_on_read_routes` |
| 10 | dashboard | POST | `/api/benchmark/start` | `app/main.py:259` | `verify_api_key` | admin | admin | none |
| 11 | dashboard | POST | `/api/benchmark/stop` | `app/main.py:264` | `verify_api_key` | admin | admin | none |
| 12 | dashboard | GET | `/api/keys` | `app/main.py:272` | `verify_api_key` | operator | operator | `tests/unit/test_dashboard_read_scopes.py::test_operator_key_is_authorized_on_read_routes` |
| 13 | dashboard | POST | `/api/keys` | `app/main.py:287` | `verify_api_key` | admin | admin | none |
| 14 | dashboard | GET | `/api/cloud/providers` | `app/main.py:330` | `verify_api_key` | admin | admin | none |
| 15 | dashboard | GET | `/api/cloud/catalog` | `app/main.py:338` | `verify_api_key` | operator | operator | `tests/unit/test_main.py::test_both_surfaces_serve_the_same_catalog_payload`<br>`tests/unit/test_main.py::test_dashboard_cloud_catalog_delegates_to_the_shared_implementation` |
| 16 | dashboard | POST | `/api/cloud/catalog/refresh` | `app/main.py:353` | `verify_api_key` | admin | admin | `tests/unit/test_main.py::test_dashboard_cloud_catalog_refresh_delegates` |

## G1-01 changes to this matrix

Three rows changed privilege class when the classes became enforced scopes:

- `POST /api/config/reload` — `operator` → `admin`: it re-reads provider
  credentials, capture policy and failover configuration at runtime, i.e. a
  broader lever than a model load (issue #52 requires `admin`).
- `GET /api/capture/status` and `POST /api/capture/rotate` — `admin` →
  `capture-export`: capture data is user payload, so exporting/rotating it is
  its own privilege. `admin` still reaches them through scope implication.

## Read-only dashboard scope change (2026-12-09)

Four **GET** route identities moved from `admin` to **`operator`**, the next
scope down — six rows, because `/api/keys` and `/api/cloud/catalog` appear on
both surfaces: `GET /api/stats`, `GET /api/keys`, `GET /api/cloud/catalog` and
`GET /api/benchmark`. The dashboard on `:11437` renders its numbers from exactly
these routes, and its stored credential (`guardian_dashboard_api_key`) should not
hold the scope that mints keys and reloads runtime configuration just to draw
charts. Every mutating sibling stays `admin`: `POST /api/keys`,
`POST /api/cloud/catalog/refresh`, `POST /api/config/reload`,
`POST /api/benchmark/start` and `POST /api/benchmark/stop`.

`GET /api/keys` was checked before it was lowered: both surfaces return
`key_fingerprint` (`sha256(token)[:12]`), name, timestamps and
declared/effective scope state — never a token, and no value that can be
replayed as a Bearer credential. The privilege boundary is `POST /api/keys`
(minting), which remains `admin`. `GET /api/stats` exposes cross-client counters,
VRAM and queue state, so `client` would be too low; `operator` is the monitoring
tier. Decision record: `docs/decisions/G1-01-privilege-scopes.md` §3 and its
2026-12-09 amendment.

## Metrics gate change (issue #46, 2026-10-28)

`GET /metrics` moved from `public` to **`client`**: the payload names the loaded
models and exposes queue depth and process state, so it is reconnaissance data
for any host on the LAN and key-holder data for a Guardian key
([#46](https://github.com/m0nklabs/guardian-llmprovider-gateway/issues/46)).
One row changed; `GET /healthz` stays `public` because a liveness probe must not
need a key, and the docs routes and dashboard shell are untouched.

Why this option and not loopback binding or payload reduction:

- **Loopback binding** would need an nginx path split on top of the stream
  multiplexer and would make a LAN-side scraper impossible to add later without
  undoing the change.
- **Payload reduction** would remove exactly the model/queue/process detail the
  key holders want from the scrape target.
- **`client` scope** keeps one enforcement point (`verify_api_key`), returns the
  existing typed `401` for an anonymous request, and needs no nginx or config
  change.

No consumer scrapes `/metrics` today (checked `/etc/prometheus`, the alloy,
Grafana and telegraf units, systemd units, `scripts/` and `dashboard/src/`), so
the change breaks no live integration. Scrapers now pass a key:

```bash
curl -H "Authorization: Bearer $GUARDIAN_API_KEY" http://127.0.0.1:11434/metrics
```

## Uncovered routes

30 of the 59 routes list no test at all. Eleven of those are framework
surfaces (the four FastAPI docs routes per app, the `/static` mount, `/` and
`/favicon.ico`), leaving **20 app-owned routes with no listed test**. On top of
those, **4 app-owned routes are covered only at delegate level** (`†`): their
tests call the `app.gateway.*` implementation, never the handler, so a
route-level auth or wiring regression slips through. That makes
**24 app-owned routes without route-level coverage** — the G1 test backlog. The
guard keeps the `none` list below in sync with the `none` cells above.

- `GET` `/openapi.json` — proxy
- `GET` `/docs` — proxy
- `GET` `/docs/oauth2-redirect` — proxy
- `GET` `/redoc` — proxy
- `GET` `/healthz` — proxy
- `POST` `/api/keys` — proxy
- `GET` `/api/cloud/ratelimit-stats` — proxy
- `GET` `/api/cloud/providers` — proxy
- `GET` `/api/cloud/models` — proxy
- `GET` `/api/crashes` — proxy
- `GET` `/api/capture/status` — proxy
- `POST` `/api/capture/rotate` — proxy
- `GET` `/api/scaler` — proxy
- `PUT` `/api/scaler` — proxy
- `POST` `/api/scaler/reset` — proxy
- `POST` `/api/scaler/recommend` — proxy
- `POST` `/api/session/save` — proxy
- `POST` `/api/session/load` — proxy
- `GET` `/api/session/list` — proxy
- `GET` `/openapi.json` — dashboard
- `GET` `/docs` — dashboard
- `GET` `/docs/oauth2-redirect` — dashboard
- `GET` `/redoc` — dashboard
- `MOUNT` `/static` — dashboard
- `GET` `/` — dashboard
- `GET` `/favicon.ico` — dashboard
- `POST` `/api/benchmark/start` — dashboard
- `POST` `/api/benchmark/stop` — dashboard
- `POST` `/api/keys` — dashboard
- `GET` `/api/cloud/providers` — dashboard

## G1-03 changes — which rows are admission-bounded (2026-10-28)

No route changed its auth dependency or its scope class for G1-03, so the table
above is unchanged in shape. What changed is that three admission bounds now sit
in front of the rows; the rule is stated once here instead of as a 59-row column
(decision record: `docs/decisions/G1-03-admission-and-audit.md` §7).

| Bound | Rows it covers | Rows it does not cover |
| --- | --- | --- |
| Request body size (`413`) | all 58 HTTP rows on both surfaces — the middleware is installed on `app.proxy.server:app` and `app.main:app` | the `WEBSOCKET /v1/realtime` row; its upgrade request has no request body, and frame size is bounded by `realtime.max_message_bytes` instead |
| Per-key request rate (`429`) | the 47 rows with an auth dependency: 37 proxy and 9 dashboard rows using `verify_api_key`, plus the proxy `verify_websocket_api_key` row (the check runs in the shared authenticator) | the 12 `public` rows: `/docs`, `/docs/oauth2-redirect`, `/openapi.json`, `/redoc` on each surface, plus `/healthz`, and on the dashboard `/`, `/favicon.ico`, `/static` |
| Waiting queue depth (`503 queue_full`) | the rows that enqueue inference: `POST /v1/{path:path}` for `chat/completions`, `completions`, `embeddings`, `messages`, `responses`; `POST /api/chat`; `POST /api/generate` | every other row, including `POST /v1/{path:path}` for non-inference paths and all cloud-only rows (cloud traffic never enters the local queue) |

How to read the second row: the rate bucket is keyed on the G1-01 identity
(`key_fingerprint`), and it is checked inside the shared authenticator
(`_authenticate_token`) **after** the route's scope has been authorized. A
route without that dependency has no identity, so it has no bucket — `/healthz`
and the docs surfaces stay reachable for a liveness probe. A caller that is
denied with `403` does not consume budget (it is refused before the rate check
and cannot do work either way).

## Provenance

Collected from `app.proxy.server:app` and `app.main:app` at import time
(`app.routes`, `route.methods`, `route.dependant`, `endpoint.__code__`). No
server is started, no network or model call is made. The dashboard `/static`
mount is created by `app/main.py` only when the working directory is the repo
root; the guard restores it through the app's own `_configure_static_mount`
helper so the set does not depend on the invocation directory.
