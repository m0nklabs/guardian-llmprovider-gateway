# AGENTS.md — Guardian Policy and Traffic Gateway

> Canonical durable AI-agent context for this repo. Read targeted cold context only when the task requires it.
> Goose: `.goosehints` → here. Copilot: `.github/copilot-instructions.md` references this. `CLAUDE.md` is deliberately absent: this file is the single instruction source, and a second name made the harness inject the same text twice.

## Product scope and naming

Guardian is the policy and traffic gateway for explicitly onboarded services,
not only an LLM proxy. It mediates client access, security, routing and capacity
policy; generalized load balancing and non-LLM adapters retain the delivery
status documented in `docs/ROADMAP.md`. The standing ambition includes exceptional
cross-platform routing, proxying, protocol bridging and privacy-aware logging,
backed by measured engineering quality, reproducible debugging and bounded
innovation. These are ongoing goals, not completed-capability claims.
Caretaker owns authorized lifecycle/resource control and readiness/recovery;
Guardian owns client policy and traffic. Never introduce competing controllers.

The general conceptual address is `{provider}/{brand}/{service}` (application
or service). Existing `{provider}/{brand}/{model}` cloud addresses are its
LLM specialization, not a separate product hierarchy. Guardian sits above the
namespace; API protocols, capabilities, engines and bridges are separate
architecture concerns. Preserve existing aliases and adapter-specific address
forms; this naming convention does not introduce a generic runtime resolver.
See `docs/ROADMAP.md` for definitions and compatibility boundaries.

## Stack

- **Language:** Python 3.14 (venv at `./venv`)
- **Web:** FastAPI + uvicorn + httpx
- **Backend:** llama.cpp (`llama-server` on `:11440`, launched via `scripts/start_llama.sh`)
- **Frontend:** React/Vite/Tailwind dashboard on `:11437` (`dashboard/`), bound to `127.0.0.1`
- **Config:** `config/global.settings.yaml` (proxy, providers, queue, timeouts), `config/providers/<naam>.settings.yaml` (één bestand per provider sinds F2; lokale registry/aliases/guardian in `ai-node-local.settings.yaml`), `config/guardian.keys.yaml` (named API keys)
- **Secrets:** `.env` — `${VAR}` expansion in YAML; never commit secrets
- **Deploy:** systemd unit `guardian-llmprovider-gateway.service`, productie-checkout `/home/flip/guardian-llmprovider-gateway` — de legacy-dir `/home/flip/llama_cpp_guardian` is frozen (archief). Nginx exposes the public API on `:11434`.
- **TLS:** nginx stream TLS preread multiplexes both `http://192.168.1.G:11434` and `https://192.168.1.G:11434`. It passes TLS unchanged to Guardian on `127.0.0.1:11435` and routes plain HTTP through nginx on `127.0.0.1:11436`. See `deploy/nginx/guardian-llmprovider-gateway-protocol-mux.conf` and `deploy/nginx/guardian-llmprovider-gateway-loopback-http.conf`.
- **TLS trust:** this host trusts the Guardian certificate through `/usr/local/share/ca-certificates/llama-guardian-192.168.1.G.crt`. Other LAN clients must trust that same certificate before connecting without a custom CA setting.
- **Tests:** pytest (`tests/`, `asyncio_mode=auto`)

## Critical rules

- **Verify before claiming a fix.** Run `./venv/bin/python -m py_compile <file>`
  and relevant pytest coverage; use `./venv/bin/python -m pytest tests/ -x`
  when the full suite is warranted. Do not claim success without evidence.
- **Code restarts; configuration hot-reloads.** `app/*.py` changes require
  `sudo systemctl restart guardian-llmprovider-gateway`; there is no hot code reload.
  `global.settings.yaml` changes hot-reload through authenticated
  `POST /api/config/reload`. Ports, PIDs, and TLS remain restart-only.
- **Run the pre-restart gate before every restart.**
  `./venv/bin/python scripts/pre_restart_check.py` runs py_compile, pyflakes,
  signature validation, and the full pytest suite. Every gate must pass first.
  The reviewed `scripts/self_deploy.py` path runs this gate in the deployed tree
  and is the loop's only restart path.
- **Restarting cuts the agent's own model traffic.** Validate first, notify the
  operator that the session will drop, and keep the restart out of the agent
  turn: the reviewed self-deploy path hands it to a detached transient unit,
  and any other restart is the operator's, outside the session. A failed start
  is not self-healable; recover from outside Guardian.
- **TLS and secrets are strict boundaries.** `GUARDIAN_TLS_CERTFILE` and
  `GUARDIAN_TLS_KEYFILE` are an all-or-nothing pair; keep private keys `0600`
  and preserve the nginx stream multiplexer. Keep keys in `.env` or
  `config/guardian.keys.yaml`, never inline or commit them, and use
  `scripts/generate_key.py` to mint Guardian keys.
- **Keep the split config and routing contract.** Global settings, per-provider
  settings, and Guardian keys remain separate. Cloud models match `models:` or
  `model_prefixes:`; local aliases live in `ai-node-local.settings.yaml`; unknown
  models return `404 model_not_served`. The local `managed: true` provider is
  addressable but never cloud-routed.
- **Preserve cloud authorization and discovery.** Cloud addresses are
  `{provider}/{brand}/{model}` with no `guardian/` prefix or credential-link
  store. `cloud_gateway_access: false` must hide cloud models and return `403`.
  `catalog_url` limits a provider to reachable models; changing its endpoint
  invalidates the corresponding cold-start catalog cache.
- **Treat capability metadata as routing data.** Use local image fallback only
  for configured text-only cloud models with `image_fallback`. Resolve context
  metadata in order: `context_overrides`, cloud overrides, catalog or `/props`,
  then the `131072` fallback.
- **Preserve streaming and grammar contracts.** Every SSE path passes
  `heartbeat_interval_s=STREAM_HEARTBEAT_INTERVAL_S` to
  `_iter_sse_lines_with_watchdog`. Local OpenAI passes `response_format`,
  `json_schema`, and GBNF unchanged; cloud strips GBNF and `json_schema`, keeps
  native `response_format`, and capture records only presence flags.
- **Do not hardcode deployment values.** Keep paths, ports, URLs, filenames, and
  timeouts in configuration or `app/paths.py`; inject them when extracting code.
- **Diagnose dashboard empty shells as auth first.** Dashboard `/api/*` requests
  require a Bearer key; verify `guardian_dashboard_api_key` in localStorage
  before treating an empty dashboard as a code failure.

## Task-directed documentation

- **Cloud routing, model resolution, or cloud access:** read `docs/LLM_ROUTER.md`.
- **Configuration schema or provider files:** read `docs/CONFIG_SCHEMA.md` and
  `docs/CONFIG_PROVIDER_FILES.md`.
- **Anthropic bridge, API, clients, or architecture:** read the applicable
  `docs/ANTHROPIC_BRIDGE.md`, `docs/API_REFERENCE.md`,
  `docs/CLIENT_INTEGRATION.md`, or `docs/ARCHITECTURE.md`.
- **Deployment, TLS, or host operations:** read `docs/skills/operator-runbook.md`.
- **Product scope or roadmap:** read `docs/ROADMAP.md` (policy and traffic
  gateway, including non-LLM services). `docs/IMPLEMENTATION_PLAN.md` is the
  historical Guardian 2.0 F0–F7 migration specification, not the active roadmap.
- **Hardware tuning:** read `docs/HARDWARE_TUNING.md`; consult
  `docs/HANDOFF.md` for current operational state.

## Repository guide

- `app/proxy/` owns authentication, provider discovery, failover, queues,
  streaming, process state, metrics, and service lifespan.
- `app/gateway/` owns extracted routing, normalization, streaming, model
  discovery, admin API, sessions, context metadata, and caretaker wiring.
- `app/cloud_inference/`, `app/local_inference/`, and `app/capture/` own cloud
  forwarding, local model execution, and privacy-aware capture respectively.
- `config/` contains global, per-provider, and Guardian-key configuration.
- `scripts/pre_restart_check.py` is the restart gate;
  `scripts/update_guardian_config.py` mutates live configuration; and
  `scripts/guardianctl.py` manages capture operations.

## State, maintenance, and runners

- Read `docs/HANDOFF.md` only to continue active work, report current status, or
  address a named open item. Append same-session behavior changes and repository
  findings to the handoff or `docs/AGENT_JOURNAL.md`; completed handoffs go to
  `docs/ARCHIVED_HANDOFFS.md`.
- Historical detail, including prior capture phases and resolved decisions, lives
  in `docs/AGENT_CONTEXT_ARCHIVE.md`. The exact pre-condensation source is
  `docs/archive/agent-instructions-2026-09-22.md`; neither archive is startup
  context.
- `.goosehints` is a relative symlink to this file. Keep hot
  instructions durable; place dated status and tool details in cold documents.
- The **guardian loop** follows `docs/GUARDIAN_LOOP.md`, reporting on issue #30.
  Its standing objective spans both product roadmaps, cross-platform evidence,
  engineering quality, debugging and measured innovation, not feature closure
  alone. Schedule identity/cadence live in `docs/GUARDIAN_LOOP_HANDOFF.md`;
  never change operator-owned timing implicitly. Scope: this repo plus
  `caretaker-llamacpp`. At most two new issue implementations per run; there is
  no per-run merge limit. Never approve PRs, push to `main` or force-push. Deploy
  only through the reviewed self-deploy procedure (`scripts/self_deploy.py`);
  it hands the restart to a detached unit and never runs it in the turn. Any
  other restart stays in the operator batch.
- Reuse the organization-level self-hosted runner pool; never add a project
  runner. GPU jobs use `[self-hosted, Linux, gpu]` and
  `/home/flip/github-action-runners/bin/gpu-run.sh` so GPU work stays serial.
  Reuse suitable organization workflows and never commit workflow secrets.

## Git, PR, and review

- Operator-facing notes may be Dutch; code, APIs, and public documentation are
  English. Use the configured implementing-model commit identity; never replace
  it with the reviewer identity.
- PR-Piet is the repository PR-review workflow. Post `/review` from a human
  account after the final commit and after every later push; bot senders are
  ignored. Apply correct suggested changes in sensible batches.
- Merge readiness requires a completed independent review of the current head,
  findings fixed or answered with evidence, resolved threads and passing checks.
  A closing comment normally records evidence/next action, but is not a prerequisite.
  The waiting window is the operator's live setting — read it from
  `~/.dsh/AGENTS.md` and `~/.agents/AGENTS.md` at merge time (15 minutes
  globally since 2026-12-08; a number written here never overrides it). It
  starts after the last outstanding review answer (with no findings: later of
  completed current-head review and green checks), never before the latest push.
  Read all latest activity before merging;
  new activity needing an answer/fix/decision restarts the clock after handling.
  Refresh the base and rerun checks at merge time; a changed head needs fresh
  review. Authentication, secrets, migrations, deployment outside the reviewed
  self-deploy path and dependency majors remain human-gated. Never auto-approve.
  See `docs/GUARDIAN_LOOP.md` for the merge procedure and pinned-head squash
  guard.
- Treat review findings as hypotheses. Verify before accepting or rejecting;
  use independent evidence for uncertain or high-impact conclusions. Preserve
  `if`/`elif` routing chains and pin changed public contracts with tests.
- A cancelled review run is a failed check: rerun it. If a deep `/review` times
  out on a large diff, rerun the automatic `pull_request` review.

## Lessons

- **Engines-shaped context is per variant (#266).** A caretaker model entry
  with `engines:` and `default_engine:` carries its context window per engine
  (llama `context`/`vision_context`, strata `--max-context` in `strata.args`,
  basalt router config per-alias `max-context`), not at the entry's top level.
  `ModelRegistry.get_runtime_context_window`/`get_advertised_context_window`/
  `get_benchmark_context_limit` accept an optional `engine` and resolve the
  active variant (explicit engine, else `default_engine`, else a declared
  `llama` variant, else the single variant); an explicit top-level
  `context`/`ctx` still wins. Thread the `@engine` suffix through
  `context_metadata`, `model_discovery` (`/v1/models`, `/v1/models/{id}`,
  `/api/show`) and `/v1/models/{id}/endpoints`, and never run the llama
  `/props` probe for a non-llama variant. Flat entries stay unchanged.
- **WebSocket auth is not an HTTP dependency (#263).** `HTTPBearer` does not
  run on a WebSocket, so `WEBSOCKET /v1/realtime` uses
  `verify_websocket_api_key`, which calls the shared `_authenticate_token` and
  then sends the same HTTP-shaped status/`detail` denial via
  `websocket.send_denial_response(...)` before returning `None`; the endpoint
  must stop when that dependency returns `None` so it never accepts after a
  refusal. Raising `WebSocketException` from the dependency surfaces as a 500
  in uvicorn; declare the route as `("WEBSOCKET", path)` in `ROUTE_SCOPES` and
  assert denial statuses in tests (`WebSocketDisconnect` alone hides 500 vs
  4xx).
- **Pin the WebSocket upstream address (#263).** After the destination policy
  validates a provider URL, pass the validated IP as `host=` to
  `websockets.connect` (URI hostname stays for `Host`/SNI) and disable
  environment proxies; otherwise the dialler resolves the name a second time
  and bypasses the HTTP guard's rebinding protection. The pinned websockets
  16.0 client accepts `host` through `**kwargs` (forwarded to
  `loop.create_connection`); a real loopback dial test pins this because the
  other tests stub `ws_connect`. An oversized upstream frame raises
  `ConnectionClosedError` with the 1009 close in `.sent` and `.rcvd` unset, so
  the `upstream_closed` path must send the documented `message_too_large` error
  event before forwarding 1009. WebSocket handshake tests also cover 429 and
  503 through the shared admission core, not only 401/403. Both
  `upstream.send()` and `upstream.recv()` can raise `ConnectionClosed` when the
  provider ends a session; map both through the same `rcvd`-or-`sent` helper so
  an in-flight client frame does not turn the provider's close into
  `relay_failed`/1011. Cancel the relay's child tasks in a `finally` so
  cancelling `serve()` also stops the idle watchdog. Realtime tests also
  exercise the real `ProviderRegistry` resolution and canonicalisation, not
  only the stub registry. `realtime.max_message_bytes` is clamped to
  `config_loader.REALTIME_MAX_MESSAGE_BYTES_LIMIT` (20,000,000); uvicorn's
  default `ws_max_size` is 16 MiB, so both proxy `uvicorn.Config` entry points
  set `ws_max_size` to that limit (test_service_ports pins the production
  wiring) — raise it with the ceiling or valid frames close before the app
  bound. `_upstream_rejection_message` must actually scrub credentials:
  `clean_log_value` only sanitises control characters, so it composes
  `redact_secrets` plus the provider `api_key`; the rejection test includes
  the fake key in the upstream body to keep the assertion non-vacuous.
  Realtime refusal tests cover `model_not_found`,
  `destination_policy_unavailable`, `provider_configuration_error` and
  `relay_failed` with their documented 1008/1011 close codes. Pin the
  `retryable` flag too: upstream handshake 429/503 are retryable, local
  `_reject` refusals and `relay_failed` are not.
- **Realtime catalog is separate from chat discovery (#263).** A provider's
  `realtime_url` opts into the WS route; OpenRouter realtime models are listed
  by `/api/alpha/realtime/models`, not `/api/v1/models/user`, and workspace
  guardrail policies intersect. OpenAI realtime models can still 403 on a
  provider-side moderation requirement while Gemini/ElevenLabs handshake.
- **Guard markers must name actions, not announcements (#150).** `BACKEND_CONTACT_MARKERS` in `scripts/smoke_boot.py` matched `Entering`/`Exiting Maintenance Mode`, which `app/scheduler/manager.py` logs on every weekday 04:00–11:00 UTC window even when `services_to_stop` is blanked — so the guard false-fired every weekday morning. A marker belongs on the list only if the string is emitted *when* `app/` actually switches the backend, touches a systemd unit, frees GPU memory or kills a port holder; `tests/unit/test_smoke_boot.py` pins the list against the scheduler source's `logger.info` announcements so a re-added announcement marker fails the test by name.
- **Suffix activation regression tests need a different reload target (#206).** For `engine or _engine_for_activation(reload_model)` on the unloaded auto-reload path, a namespaced `<local-provider>/<brand>/<model>@<engine>` request resolves to the bare canonical model before activation, so a same-model reload target makes `target == requested_model` true and the old expression passes (vacuous). Use a reload target that is a different bare catalogue model, record every `ensure_backend` `(model, engine, engine_is_explicit)` plus the outgoing caretaker path/body, and mutation-check by reverting the ensure engine expression.
