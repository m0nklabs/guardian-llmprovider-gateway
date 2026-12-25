# AGENT_JOURNAL — append-only findings-log (cold file)

> **Werkwijze:** feiten/lessen die je had moeten opgraven (reverse-engineering,
> live tests, verborgen gedrag) → hier APPEN, zelfde sessie, met datum-kop.
> Dit bestand zit NIET in de DSH system prompt → appen kost geen prompt-cache.
> De **promotie-pass** (gebatcht, zie `~/.dsh/AGENTS.md` → "AGENTS.md maintenance
> discipline") distilleert periodiek: universele feiten → regels in `AGENTS.md`;
> detail → docs/-pagina's; verouderd → wissen of archiveren.
> Nederlands is prima (operator-facing, intern).

## Batch 1 gearchiveerd (2026-08-30) — voltekst in `docs/AGENT_JOURNAL_ARCHIVE.md`

## September-01-batch → gearchiveerd (voltekst in `docs/AGENT_JOURNAL_ARCHIVE.md`)

## Batch 2 gearchiveerd (2026-09-15, onderhoudspass: 38,6 kB → dit) — voltekst in `docs/AGENT_JOURNAL_ARCHIVE.md`

## Batch 3 gearchiveerd (2026-09-30, onderhoudspass: 42,8 kB → dit) — voltekst in `docs/AGENT_JOURNAL_ARCHIVE.md`

Gedistilleerde lessen uit de gearchiveerde entries (les → waar hij nu leeft):
- **Managed provider als failover-candidate** (09-11): vóór de forward `caretaker_runtime.ensure_backend(model=…, local_fallback=…)` (keyword-only), anders serveert llama-server stil het toevallig geladen model (09-01-mismatchklasse); lokale fallback schakelt de eigen backend om: volgorde = config.
- **Deploy-les (Windows):** de NSSM tree-kill neemt de caretaker-gespawnde llama-server mee bij ELKE service-(re)start → daarna `schtasks /run /tn caretaker-boot-ensure`; nooit engines via ssh/Start-Process starten (ze verdwijnen stil).
- **Speech is capability-in-config, geen host-eigenschap** (09-16 t/m 09-19, operator-bindend): `tts_url`/`stt_url` + management = lokale engine; `base_url` + `api_key` = cloud. Poorten: TTS :11450, STT :11451, caretaker :11440/:11441.
- **Lifecycle/VRAM:** ensure/release/status + idle-watcher (600 s) + VRAM-gate met wacht-of-opgeven + `_ensure_lock` (nooit twee engines op één GPU); `tts.ensure_timeout_seconds` (420) MOET boven start-timeout + wachttijd zitten (240+120=360), anders valt een gezonde primary stil weg.
- **Restart-verificatie:** na een herstart óók een nieuwe connectie verifiëren (`curl -m5 http://127.0.0.1:11435/healthz`) — de transient accept-wedge van 09-16 (16:14:56-restart) was self-herstellend; MainPID == listener is niet genoeg.
- **`tts:`/`stt:`-yaml wordt RAW gelezen:** `${VAR}`-expansie via `_expand_env` (providers.py); zonder die helper bleef `${WINDOWS_LAN_KEY}` letterlijk → Bearer-literal → 401.
- **Route-georiënteerde speech-routing (09-23) verving de dubbele cloud-opt-in** (09-22): adres `[guardian/]{provider}/…`, upstream-id = alles ná de provider verbatim, min. 2 segmenten — de `{brand}/{model}`-vorm gaf Groq 404 op `groq/groq/whisper-large-v3`.

Carry-forward per gearchiveerd milestone (essentie + bewijs → voltekst in `docs/AGENT_JOURNAL_ARCHIVE.md` Batch 3):
- **F6 + F7** (09-11, goal-95e50473): Windows/homelab-provider live e2e, catalog refresh 1 model, 283 totaal geadverteerd; unit-`WorkingDirectory` `/home/flip/guardian-llmprovider-gateway`, nginx TLS-mux live, legacy `/home/flip/llama_cpp_guardian` bevroren — F7 bleek al afgerond; modeladres `windows-gpu-local/windows/qwen3.5-9b`.
- **Cross-host failover** (09-11, §F6 'local → windows'): qwen35-groep primary `windows-gpu-local` → fallback `ai-node-local` met model-switch en F5 adopt-poll; de call-sites-gate ving een foute `ensure_backend`-aanroep vóór de restart.
- **TTS/STT-keten** (09-16 → 09-19): `/v1/audio/speech` + `/v1/audio/transcriptions`, engines `qwen3tts-http` (:11450) en Qwen3-ASR-1.7B via sherpa-onnx 1.13.8 (:11451); `tts.providers: [windows-gpu-local, ai-node-local]`; caretaker `stt.py` = parameterized copy van `tts.py` (dedup open).
- **TTS clone passthrough** (09-21/09-22): `tts.py` `_build_engine_payload` geeft `ref_audio`/`ref_text`/`language` door — nog live; op 09-22 verbatim als commit gered.
- **Cloud-forwarding met dubbele opt-in** (09-22): VERVANGEN door de route-georiënteerde routing van 09-23 — alleen historisch relevant.

## Batch 4 gearchiveerd (2026-10-04, onderhoudspass: 27,9 kB → dit) — voltekst in `docs/AGENT_JOURNAL_ARCHIVE.md`

Gearchiveerd: de entries 09-23 t/m 09-25 (speech-routing, speech-adresvorm, openrouter-correctie, caretaker-VRAM-uniform, Fish Audio-provider, Fish model-header) én de oudere gedistilleerden van B1/09-01/B2 — alles vóór de ~2026-09-30-grens; de marker-koppen, de Batch 3-gedistilleerden en alle 10-02-entries blijven staan.

Lessen (B1/09-01/B2) staan nu verbatim in het archief; woonplaatsen/kernpunten: zoek-tool-ranking + hot/cold-werkwijze → `~/.dsh/AGENTS.md`; F5-contract → `@docs/F5_GATEWAY_WIRING_ANALYSIS.md`; F6/F7 → `@docs/IMPLEMENTATION_PLAN.md` + ARCHIVED_HANDOFFS B3; namespace-claims zijn claims, geen garanties (resolutie op catalog-bewijs, `3f981e4`); BaseHTTPMiddleware breekt `is_disconnected()` (raw ASGI receive); persist-velden pinnen via persist→read-roundtrip; migreren vóór verwijderen (`aec0f7d`); contract-drift-tests door de échte keten; gate via `${PIPESTATUS[0]}`; degeneratie-guard op de fundamentele period q; restart-baseline (`29953e1`); model-mismatch nooit stil substitueren; live-feiten verifiëren vóór adviseren.

Carry-forward per nog-OPEN item (essentie + bewijs → voltekst in `docs/AGENT_JOURNAL_ARCHIVE.md` Batch 4):
- **Speech-routing route-georiënteerd** (09-23, OPEN): live in `app/gateway/speech_routing.py` — exact adres = exact resultaat (502 met de routenaam, onbekend = 404 model_not_served); 21 routepinnen, gate 5/5; opvolging door de 09-23-correcties (zelfde archief-batch).
- **Speech-adresvorm** (09-23, OPEN): upstream-id = alles na de provider, verbatim, min. 2 segmenten; nóg open: groq-TTS wacht op terms-acceptance (console.groq.com, org-admin).
- **Fish Audio-provider** (09-23, OPEN; `speech_adapter: fish`): TTS live via `model`-header (09-24, gratis `s2.1-pro-free` → 200/62 kB); nóg open: fish-STT (`transcribe-1`, $0.36/uur) levert eerlijke 502 tot er API-credit is; pinnen 24/24.
- **Comfy-start-herhaaltjes** (09-25, caretaker PR #11 → 063d419): volgkandidaat — alleen bij structurele herhaaltjes de comfy-versie/bat-lus onderzoeken.
- **OpenRouter-catalogusvelden** (08-30, B1): open punt → `docs/HANDOFF.md` (in deze pass ongemoeid gelaten).
- **Nemotron `supported_efforts`-verfijning** (09-10, `ed3344f`, B2): open optimalisatie — lightning exposeert géén efforts, super/ultra wel.

## 2026-10-02 — Guardian product scope expanded to a policy and traffic gateway

- **Owner / goal:** DSH roadmap lead (`github/copilot/gpt-6.1-sol`); operator
  requested a substantial roadmap revision beyond LLM-only use. Checkpoint:
  2026-10-02T20:28:55Z deployment observation, same-session documentation update.
- **Delivered:** `docs/ROADMAP.md` is the canonical product roadmap: shared
  policy/traffic core plus capability adapters, G0–G5 priorities/dependencies,
  security-first non-AI HTTP vertical slice, load balancing, operational/cost/
  privacy controls, and later tool/MCP and multi-replica contracts. The original
  F0–F7 `docs/IMPLEMENTATION_PLAN.md` remains unchanged as historical evidence.
- **Verified finding:** the F7-open handoff item was stale. Journal Batch 3
  already retains F6/F7 closure; `systemctl show
  guardian-llmprovider-gateway.service -p WorkingDirectory -p ActiveState
  -p FragmentPath` independently returned the new checkout and `active`.
  The replaced item was archived verbatim before correction.
- **Constraints / hypothesis:** always-in-path enforcement requires network and
  credential controls as well as gateway code. Existing ordered failover is not
  generalized load balancing; LLM tool-call passthrough is not tool authorization.
  Existing raw capture and Keanu responsibilities remain unchanged. No runtime
  capability, config, service name, endpoint or external issue was changed.
- **Changed files owned here:** `docs/ROADMAP.md`, `README.md`, `AGENTS.md`,
  `docs/ARCHITECTURE.md` (legacy warning), `docs/FILE_REGISTER.md`,
  `docs/HANDOFF.md`, `docs/ARCHIVED_HANDOFFS.md`, and this journal.
  Pre-existing forwarding/config/router/test/provider-file changes were preserved.
- **Independent audit accepted with correction:** child confirmed no generic
  HTTP/MCP path, reactive upstream-429 handling rather than ingress rate limiting,
  and ordered failover rather than load balancing. Its missing-path findings were
  independently corrected and path-checked (`auth.py`, `ratelimit.py`). The key
  minting/admin isolation gap was checked directly: `server.py:1343–1361`,
  `admin_api.py:106–120`, `auth.py:411–459`; recorded as G1 P0, not fixed here.
  Historic F6 completion and current uncommitted failover enhancements are
  distinct; the latter do not erase historical deployment evidence.
- **Late audit claim rejected:** the child described capture as automatically
  redacting/stripping payloads based on `redactor.py`. The actual integration
  explicitly stores raw system prompts, reasoning and tool results and delegates
  redaction to Keanu (`app/capture/integration.py:9–17,384–385`). The roadmap's
  raw-capture warning is correct; existence of a redaction helper is not evidence
  it runs in the request pipeline. No automatic capture sanitization is claimed.
- **Late delta accepted narrowly:** G1 now explicitly calls for migrating LAN
  management/speech Bearer-over-HTTP hops to verified TLS or reviewed encrypted
  transport. Current remote-ensure evidence: working-tree
  `app/cloud_inference/forwarding.py:178–187`; this is not a fresh live-network
  observation. Missing-path findings were already resolved. No pre-existing
  changes were committed; roadmap work does not authorize committing concurrent
  implementation or provider configuration.
- **Checks:** `git diff --check` passed; Python documentation validation passed
  for roadmap local links/source paths, six phase exit gates and entry-point
  references. Runtime pytest/compile/restart gate not run: documentation-only
  changes, no restart. Baseline failure claims remain historical, not revalidated.
- **Next action:** G0 endpoint/policy matrix and threat model, measured baseline,
  then select one private read-only non-AI HTTP service before implementation.
  No implementation blocker; first target and policy decisions are phase gates.
- **Owned work:** read-only capability-audit child
  `dae05518-c0c2-4e55-a826-bfd7d3b4447a`; no background shell jobs or services started.

## 2026-10-02 — General service naming clarification

- **Checkpoint UTC:** 2026-10-02T20:43:15Z; owner: DSH
  `github/copilot/gpt-6.1-sol`; documentation-only operator request.
- **Decision:** Guardian is the policy and traffic gateway for explicitly
  onboarded services. General conceptual addressing is
  `{provider}/{brand}/{service}` (application/service); existing
  `{provider}/{brand}/{model}` addresses are its LLM specialization.
  Guardian mediates above the namespace. API protocols, capabilities,
  engines and bridges are distinct architecture concerns, not address layers.
- **Compatibility:** no runtime identifier migration, forced brand segment,
  request-field rename, new generic resolver or routing change. Existing local
  aliases/upstream IDs remain valid under their adapter contracts. Brand-less
  general service naming remains a schema decision before implementation.
- **Evidence:** `app/proxy/providers.py` and
  `app/gateway/model_discovery.py` use provider-prefixed cloud IDs;
  `app/gateway/speech_routing.py` preserves the upstream remainder and accepts
  an optional `guardian/` prefix. `docs/LLM_ROUTER.md` still contains historical
  credential-link and prefixed-route instructions; a prominent current-contract
  warning now prevents treating these as current onboarding guidance.
- **Scope/status:** general HTTP/tool mediation remains planned and generalized
  balancing/policy remains partial. Failover is not healthy-backend load
  distribution. Pre-existing dirty code, config and documentation are preserved;
  no commit, push, service restart or deployment is authorized by this task.
- **Outputs:** `AGENTS.md`, `README.md`, `docs/ROADMAP.md`,
  `docs/ARCHITECTURE.md`, `docs/LLM_ROUTER.md`, and this journal.
- **Verification:** scoped `git diff --check` passed. Python assertions passed
  for naming consistency across the four documentation entry sections, their
  local links/heading anchors, and durable agent scope guidance. Diffs reviewed
  against the pre-existing working tree. The first link-check attempt used the
  wrong historical-section delimiter and included legacy architecture links,
  revealing the already-broken `../config/settings.yaml` reference; corrected
  scoped check passed, unrelated historical cleanup is outside this task.
  Runtime tests/compile/restart gate were not run: documentation-only changes.
- **Owned work:** documentation child `ad5552b8-1bf8-45c5-aadf-68244b23b345`;
  no background shell jobs or services started. Next: future G0 reconciliation
  of historical docs and service-adapter schema policy before implementation;
  no blocker for this clarification.

## 2026-10-02 — Astra missing from GitHub discovery (read-only diagnosis)

- **Owner/goal:** DSH `github/copilot/gpt-6.1-sol`; trace the missing Astra
  card and check naming against the general provider/brand/service vocabulary.
- **Live evidence:** verified TLS GETs to Guardian `/v1/models`,
  `/api/cloud/models`, and `/api/cloud/catalog` show only three GitHub entries:
  `github/copilot/gpt-6.1-sol` and two `github/github/claude-*` aliases.
  Astra is advertised instead as `openai/openai/gpt-6-astra`. Discovery is not
  proof of a successful inference call or account-level model entitlement.
- **Cause:** `config/providers/github.settings.yaml` points to LiteLLM on
  loopback port 4000. Its `/v1/models` advertises three static aliases.
  Authenticated GET to the underlying copilot-api `/models` on loopback port
  4141 returns 31 models, including exact ID `gpt-6-astra` (not
  `gpt-6.0-astra`), vendor `OpenAI`, policy enabled, context 1050000,
  output limit 128000, and Responses-only endpoints. Astra has no LiteLLM
  alias in the inspected external bridge config, so cannot appear in the
  Guardian GitHub catalog through the current discovery chain.
- **Naming mismatch:** the existing alias yields brand `copilot`, not model
  maker `openai`. Bare IDs are normalized to the provider name by
  `app/proxy/cloud_catalog.py:231–257`, yielding `github/github/claude-*`;
  those external LiteLLM aliases actually forward to a local Qwen target, not
  Copilot Claude. This catalog mixes unrelated routes under GitHub.
- **Next action:** provide a reachable Responses bridge alias and a consistent
  public GitHub/OpenAI model identity while preserving the existing Sol alias.
  Filter unrelated bridge aliases. Simply changing catalog_url to advertise
  Copilot's entire catalog would claim targets that the static forwarding
  bridge does not currently expose. External bridge changes require explicit
  cross-project scope; none made during this diagnosis.
- **Checks/limitations:** unauthenticated Copilot discovery returned 401 and a
  repository GITHUB_API_KEY was not accepted by copilot-api; its declared
  service environment COPILOT_GATEWAY_KEY authenticated discovery successfully.
  Initial loopback HTTP hit the TLS socket; trusted public TLS endpoint then
  worked. No inference traffic, runtime writes, config reloads or restarts.
  Credentials were used internally and not reproduced in the report.
- **Dashboard audit:** `app/ui/index.html:1625–1646` builds cards from
  `/api/cloud/catalog` and badges the serving provider (`p.name`), not the
  brand. Independently read and confirmed; no UI re-grouping defect explains
  Astra. Admin catalog lacks the configured-model fallback present in
  `/v1/models`, but this is not the observed Astra cause: GitHub has a nonempty
  three-entry catalog and no configured Astra model. Catalog normalizer uses
  provider-name defaults and ignores per-entry vendor metadata/config brand.
- **Verification:** existing brand-normalization pytest selection passed
  (4 passed, 27 deselected); journal `git diff --check` passed. Child isolated
  checks also passed, but no full-suite or inference success is claimed.
- **Owned work:** read-only dashboard/code audit child
  `306dbb95-770b-40df-b491-6feb54c0c8ad` completed; no background shell jobs
  started. Diagnosis complete; runtime correction awaits operator scope.

## 2026-10-02 — github-copilot naming live (operator: clean, no legacy)

- **Decision:** provider `github-copilot`, brand `openai`, service/model
  `gpt-6-astra` / `gpt-6.1-sol` (exact id `gpt-6-astra`, never `gpt-6.0-astra`).
  Operator explicitly rejected legacy compatibility: old `github` provider file
  deleted, `copilot/gpt-6.1-sol` LiteLLM alias removed, no preserved aliases.
- **Changes:** `config/providers/github-copilot.settings.yaml` (allowlist
  + per-model overrides, 1m context / 128k output), LiteLLM aliases
  `openai/gpt-6.{1-sol,astra}` → `openai/responses/…` via copilot-api,
  DSH client refs in `~/.dsh/settings.yaml` updated, docs updated
  (README/ROADMAP/LLM_ROUTER, child c91338ad), new pin test
  `tests/unit/test_github_copilot_provider.py`.
- **Activation:** full suite green (1467 passed; one load-timing flake in
  `test_lifespan_does_not_wait_for_startup_check` passed 5/5 isolated);
  `litellm-proxy.service` restarted (idle verified; ~9 s startup, no crash);
  Guardian `POST /api/config/reload` ok; forced catalog refresh fetched 2
  models (claude bridge aliases correctly filtered by `catalog_allowlist`).
- **Live verification:** Guardian `/v1/models` + `/api/cloud/catalog` advertise
  exactly `github-copilot/openai/gpt-6.1-sol` and
  `github-copilot/openai/gpt-6-astra`; zero `github/*` entries remain.
  End-to-end chat through Guardian for both models returned `OK`
  (finish_reason stop, served_model `openai/gpt-6-astra` resp.
  `openai/gpt-6.1-sol`). Guardian itself was NOT restarted (hot reload only;
  no `app/*.py` changes), so no session traffic was cut.
- **Untracked note:** `docs/ROADMAP.md`, new provider file and test are
  uncommitted, consistent with the preserved pre-existing dirty tree; no
  commit/push authorized this task.

## 2026-10-03 — OpenRouter-parity model metadata for Guardian's discovery API — DSH agent (deepseek-v4.1-flash)

- **Goal (operator):** Guardian's `/v1/models` returned a thin entry (`id`,
  `object`, `created`, `owned_by`, `permission`, `served_by`, `provider` plus
  context fields) while OpenRouter publishes `architecture`, `pricing`,
  `top_provider`, `supported_parameters`, `name`/`description`,
  `knowledge_cutoff`, … Guardian should answer the same information in the
  same style, **including for providers whose own `/v1/models` advertises
  almost nothing** — filled in from another provider's catalog for the same
  model. Contract: `docs/OPENROUTER_PARITY.md` (new).
- **Delivered:** per-model metadata capture in `CloudModelCatalog` (trap 3:
  added to **both** `_persist_cache` and `_load_disk_cache`); new
  `ModelReferenceCatalog` (`app/proxy/openrouter_reference.py`) + path helper;
  new pure `app/gateway/model_metadata_presentation.py`; new
  `app/gateway/metadata_enrichment.py` merge layer; new
  `GET /v1/models/{model_id}/endpoints` (`app/gateway/model_endpoints.py`,
  registered before the greedy `{model_id:path}` catch-all); dashboard catalog
  view in `app/ui/index.html`; `reference_catalog.sources` config block on the
  openrouter provider file (`catalog_url: /models/user` deliberately untouched,
  so discovery still advertises only account-reachable models while the public
  466-model list is used purely as reference data).
- **Decision worth replaying — model-shaped vs route-shaped metadata.**
  `architecture`, `supported_parameters`, `name`, `description` and
  `top_provider.context_length` may be filled from the reference catalog because
  they describe the *model*. `pricing` and `top_provider.is_moderated` may
  **not**: they describe the *route*. OpenRouter charges $2.50/M for
  `openai/gpt-4o`; NVIDIA serves it free. A borrowed price would state something
  false in a gateway that bills real traffic, so a cloud route with no price of
  its own reports `"pricing": null`. Operator was told this is a deliberate
  choice, not an omission, and can override it.
- **Verified (observed, in-process ASGI app + real config, no service restart):**
  `/v1/models` → 288 entries / 242 cloud, 285 with `metadata_sources`;
  `openai/openai/gpt-4.1-nano` and `openai/openai/gpt-4-turbo` receive name,
  architecture, `supported_parameters` and the true `context_length`
  (1047576 / 128000) from `reference:openrouter`, while
  `openai/openai/gpt-5.4-mini-2026-03-17` — which OpenRouter also lacks — stays
  honestly all-`null`/`derived`; local models report grounded zero pricing, a
  vision model `text+image->text` and an embedding model `text->embedding`;
  `failover/free` → 7 endpoints, `failover/qwen35` → 2 local machines;
  `cloud_gateway_access: false` → 0 cloud entries, local models still visible,
  `/endpoints` returns 403. Suite: **1669 passed, 0 failed**.
- **Bug found and fixed in my own wiring — the dashboard was a second app.**
  `app/main.py` serves the dashboard (port 11437) and `app/proxy/server.py`
  serves the API (11436); they are two FastAPI apps, and `main.py` carried its
  **own copy** of `/api/cloud/catalog` that returned only
  `name/configured/model_count/addresses/last_fetch`. The enrichment went into
  `app.gateway.admin_api`, reachable only through the API app — so the
  dashboard's new catalog view could never have rendered in production, it would
  have stayed on the legacy address pills forever. Every in-process check I had
  run used `server.app`, which is exactly why it was missed; the dashboard's own
  `/api/*` surface had no coverage from my side. Fixed by delegating both
  dashboard catalog routes to `app.gateway.admin_api` (one implementation, one
  payload, both ports) and pinned with a test asserting the two surfaces return
  the **same document**, plus an explicit delegation test. `tests/unit/test_main.py`
  had pinned the *local* shape instead — which is what let the copy survive — so
  those two tests were rewritten to pin the delegation.
- **Dashboard verified in a browser against the real payload.** Served the new
  `app.main` on a spare port with a temporary harness that let the page seed its
  own key (the Guardian key never entered the transcript or a tool argument) and
  drove it with Playwright. Observed: toolbar and grid visible, legacy pill list
  hidden, 60 cards rendered with 182 provenance badges, 25 of them showing
  `⇄ ref:openrouter`. Card for `github-copilot/openai/gpt-6.1-sol`:
  `file image text` modality, `tools tool_choice reasoning reasoning_effort
  structured_outputs response_format` capabilities, `reasoning forced`, all
  `ref:openrouter`, with `ctx 1,050,000 ★ override`. Harness and spare port
  removed afterwards; production service never touched (`systemctl is-active`
  checked before and after).
  Note: the dashboard catalog covers *cloud providers* only — its
  `/api/cloud/catalog` never carried the local aliases that appear on
  `/v1/models`, so `free (local)` pricing is legitimately absent there.
- **Live HTTP verification achieved without touching the production process.**
  The operator restart had not happened, and it was not needed to obtain real
  HTTP evidence: `uvicorn app.proxy.server:app --port 11445 --lifespan off`
  serves the real API app over real HTTP while skipping startup entirely — no
  PID-file write, no caretaker calls, no catalog loop. A wrapper loaded `.env`
  first, because `app/proxy/server.py` does not (only `app/main.py` does for the
  production process) and without it every provider looks unconfigured, which
  silently yields "0 cloud models" and made the first attempt look like a bug.
  Verified against that instance: `/v1/models` → **273 entries / 227 cloud**,
  270 with `metadata_sources`, 126 with architecture; gap fill confirmed on
  `github-copilot/openai/gpt-6.1-sol` (`context_length: override` = the
  operator's 1050000, everything else `reference:openrouter`) and
  `google/google/gemini-2.5-flash` (all `reference:openrouter`);
  `/v1/models/{id}/endpoints` → 1 endpoint with `status=0` resolved from the
  live health tracker; unknown addresses → 404 on both routes. Production
  checked before and after (`guardian.pid` identical, service active, spare port
  released).
- **Full app audit after the round-3 miss.** With three FastAPI apps in the tree
  (`app/proxy/server.py`, `app/main.py`, `app/copilot_bridge.py`), every surface
  that emits an OpenAI-style model list was enumerated: only
  `model_discovery.list_models` and the copilot bridge. The bridge is a
  **deliberate non-goal** — it is the internal LiteLLM↔copilot-api protocol
  translator, its `/v1/models` is consumed by LiteLLM, and Guardian's own
  provider config explicitly says to advertise only an allowlisted subset rather
  than the bridge's whole catalog. Guardian's public surface covers those models
  richly (`github-copilot/openai/gpt-6.1-sol` carries `reference:openrouter`
  metadata). No other surface needs enrichment.
- **Contract narrowed for one honest exception.** Live output showed exactly 3 of
  288 `/v1/models` entries lacking parity keys, all `failover/*`. That was the
  deliberate round-1 choice, but spec §3 literally promised the keys on *every*
  entry, so the spec was wrong, not the code. A failover group is a route
  spanning providers: no single upstream advertisement, price or context window
  to report, and a fifteen-`null` skeleton would say nothing. §3 now states the
  carve-out and points at `/v1/models/failover/{group}/endpoints`, where each
  candidate is described properly.
- **POST-RESTART PRODUCTION CONFIRMATION (2026-10-03 18:50-18:52 UTC).** The
  operator restarted `llama-guardian`; the production process now serves the
  parity surface. Before the restart the live service was measured missing
  **every** parity field (`architecture` 0, `pricing` 0, `metadata_sources` 0)
  and `/v1/models/{id}/endpoints` did not exist. After it, against
  `http://127.0.0.1:11436`: `/v1/models` → **288 entries / 242 cloud**, **285 with
  `metadata_sources`**, **141 with architecture**; gap fill live on
  `github-copilot/openai/gpt-6.1-sol` (`context_length: override` = the
  operator's 1050000, everything else `reference:openrouter`) and
  `google/google/gemini-2.5-flash` (all `reference:openrouter`, ctx 1048576);
  `openai/openai/gpt-4o` carries the full architecture incl. `tokenizer: GPT` and
  `pricing: null`; `/v1/models/openai/openai/gpt-4o/endpoints` → 1 endpoint with
  `ctx=128000 status=0`; unknown addresses → 404 on both routes. The dashboard
  port `:11437` now returns the **same document** as the API port (12 providers,
  244 enriched models) — the round-3 duplication fix confirmed in production.
  Service health after the restart: log clean of errors, port listening,
  `/api/status` reports the loaded model, and a live 16-token completion returned
  `finish_reason: length` with usage accounting intact.
- **Performance (measured, because the payload grows a lot).** Direct handler
  timing, best-of-N, A/B against enrichment disabled by patching
  `attach_parity_metadata` to a no-op: `/v1/models` **97.6 ms / 381,914 bytes**
  enriched vs **94.5 ms** unenriched — the whole parity layer costs
  **+3.1 ms (~3%)**; the pre-existing ~95 ms is other work (local-model
  resolution, context). `/api/cloud/catalog` is **13.4 ms / ~284 KB** (10.5 KB of
  bare addresses before, so 27× the bytes for the dashboard's richer payload; the
  dashboard calls it on load and on the refresh button, not on a poll).
  Two measurement traps worth remembering: a `TestClient` request costs ~50-80 ms
  of anyio thread-portal overhead that swamps the real handler cost — an earlier
  HTTP-level comparison wrongly suggested an ~80 ms regression that does not
  exist. And 382 KB across 288 models is ~1.3 KB/model against OpenRouter's own
  ~2.8 KB/model for 466 entries, so the size is inherent to the feature and
  Guardian is still the leaner of the two.
- **Production damage found and repaired — cloud catalog disk cache.** A
  subagent's ad-hoc script built a `CloudModelCatalog` on the **default** cache
  path (its own scratch provider registry, no `cache_file` override), refreshed
  a single provider, and `_persist_cache` rewrote the whole document from that
  instance's nearly-empty `_catalogs`. It recurred during the session — ten
  providers / 308 models collapsed to one or two providers, and further rounds
  left an `openrouter` entry carrying a scratch registry's single model and a
  mismatched endpoint signature (`|/models` vs the configured `|/models/user`),
  which the reader drops — OpenRouter contributed 0 models until repaired. The
  running service was never affected (in-memory catalog
  intact); each time the disk cache was restored with a real
  `POST /api/cloud/catalog/refresh`. `_persist_cache` is now **purely additive**
  and never prunes: pruning is unnecessary because `_load_disk_cache` already
  ignores entries that are no longer enabled or whose stored `source` no longer
  matches the config. Regression coverage in
  `tests/unit/test_cloud_catalog_metadata.py`. Residual risk recorded below.
- **Residual risk (not fixed, deliberately):** the last writer still wins for a
  provider *both* processes know under the same name. A scratch process with
  scratch settings can therefore still overwrite that one provider's entry with
  a mismatched `source` (harmless beyond a failed cold start, since the reader
  drops it and the next real fetch repairs it). The alternative rule — never
  overwrite on a `source` mismatch — would let a stale entry be resurrected
  after the operator changes `catalog_url` back, which is the worse failure.
  Mitigation is process discipline: ad-hoc scripts must pass an explicit
  `cache_file` under `/tmp` and never write under the repo's `data/`.
- **Pre-existing flakes in the pre-restart gate (independent evidence, not
  caused by this work):**
  (a) `tests/unit/test_lifespan_does_not_wait_for_startup_check` fails on a clean
  `main` checkout and passes isolated;
  (b) `tests/unit/test_capture_wal_writer.py::TestWALWriterLegacyMigration::test_legacy_active_seq_persisted`
  leans on `asyncio.sleep(0.2)` as a flush deadline and failed once under load
  while passing 54/54 in isolation — worth converting to a bounded
  wait-until-flushed loop;
  (c) **order-dependent test isolation**: `app/main.py` calls `load_dotenv`
  (present at `HEAD`, untouched here), which puts real API keys into
  `os.environ`. Running `pytest tests/unit/test_main.py tests/unit/test_server.py`
  therefore fails `test_v1_post_cloud_model_without_api_key_returns_503` — that
  test expects an *unconfigured* provider, and the import of `app.main` has just
  configured it. Reversed order passes (142 passed), as does the test alone and
  as does the full suite. Only subset runs in that specific order are affected,
  but it is a trap worth knowing before blaming a change.

## 2026-10-04 — PR #28 review follow-up — DSH agent (gpt-6.1-sol)

- Scope: review on head `3b3a31c`, two blocking PR-Piet findings and one
  uncertain signature finding; six existing CodeQL log-injection threads.
- Confirmed and fixed: an empty health tracker labeled absent, disabled or
  unconfigured failover providers healthy. Only the unsupported healthy claim
  is now suppressed; candidates remain listed, and explicit degraded,
  rate-limited and authentication-error signals remain intact. Fifteen
  provider-state/health/authentication regression cases pin this distinction.
- Confirmed and fixed: display-name derivation stripped the brand from bare
  two-segment addresses. Bare and full OpenAI addresses now derive the same
  name, and `failover/free` retains its prefix. Existing `split_identity`
  behavior and advertised-name precedence are preserved.
- Refuted with real-class regression: `CloudModelCatalog.get_model_overrides`
  accepts `(identity, provider_name="")`, so both existing call forms work.
  No speculative TypeError retry was added; temporary test paths avoid live
  runtime caches.
- CodeQL findings addressed with a shared diagnostic-only control-character
  sanitizer and length limit. Regression tests cover identifiers, exceptions,
  HTTP error details and failed collaborator paths without mutating requests.
- Verification: 178 targeted tests passed; both child diffs were reviewed by
  the parent. First full gate: one known lifespan timing failure, 1712 passed.
  The failing test passed in isolation; the subsequent complete gate passed
  all checks with 1713 tests passed and 20 deselected. Ruff and diff checks
  passed. No production restart or deliberate live-cache mutation.
- Re-review on `4766567` (operator `/review` as `m0nk111`): two new findings,
  both reproduced red-first. The endpoints call passed its own request-time
  ``created`` into the presentation layer, whose caller-first priority buried
  the upstream timestamp forever (spec §3 row says upstream → reference →
  request time); the existing test missed it because the test stub orders
  upstream first. Fixed by omitting the argument; a second ``or
  int(time.time())`` in response assembly ate a legitimate ``created: 0``,
  replaced with an explicit ``is not None`` check. 186 parity-adjacent tests
  pass; full gate green. The `/v1/models` path is untouched: spec §6
  deliberately keeps the discovery entry's own ``created``.
- The first four deep `/review` runs on `5de2200` failed with no verdict:
  tier-1's model returned empty content with `finish_reason: length` on the
  ~9,800-line diff (documented on the PR). A later retry succeeded (0
  blocking). Its non-blocking finding was verified real and fixed: the
  reference-context join used the pure `split_identity`, which strips the
  brand from the two-segment `{provider}/{upstream_model}` addresses built in
  the cloud-attempt and failover-candidate paths — for providers whose own
  `/v1/models` advertises no context (openai, google, nvidia) the
  cross-provider fill silently missed and the route fell back to
  DEFAULT_CONTEXT_WINDOW. Now uses the shared `identity_key` with the known
  provider at all three call sites; red-first tests cover the seam and the
  end-to-end cloud-attempt path (128000 instead of the 131072 fallback).
- Review on `1fd56bd`: one blocking doc finding (API_REFERENCE example showed
  `metadata_sources` value `upstream`, which the presentation layer never
  records) — fixed doc-only, hunk-staged because the working tree carries
  unrelated in-progress edits from another stream. Next review round (still on
  the unreviewed `5de2200` diff, three duplicate thread instances of the same
  reference finding) led to two more verified fixes on `4df297c`'s predecessor:
  (a) the endpoints cold-start fallback could fabricate an endpoint for a model
  absent from every fetched catalog — guarded now with a new
  `CloudModelCatalog.is_provider_catalog_known` fetch-state signal; (b)
  `_as_model_data` omitted `metadata_sources` when empty, violating §5's
  always-present rule ({} never omitted) that `/v1/models` already follows —
  two tests re-pinned. CI green on the doc commit.
- Review on `791a11e`: one robustness finding verified real —
  `admin_api._build_catalog_entry` documented fail-open but left the first
  registry call unguarded, so one bad model 500'd the whole
  `/api/cloud/catalog` and the dashboard catalog stayed on "Loading…". The
  registry build is now wrapped fail-open into the documented fallback entry,
  with a red-first dashboard test asserting the other models still render.
- Next review round on `bad28ae`: one minor log-injection gap — the
  context-enrichment failure log in the same helper still passed `full_id` and
  the exception raw, inconsistent with the PR's own `clean_log_value`
  hardening. Fixed with the shared guard and a caplog regression test.
- Review via the operator's `/review2` (formal review posted on `aeec8f0`): one
  non-blocking XSS finding verified worse than UNCERTAIN — in a real browser
  the legacy address pill's inline `onclick="copyToClipboard('${escapeHtml(id)}')"`
  executed an injected id, and the copied value was even truncated at the
  injected quote: escapeHtml cannot protect a JS-string context because the
  HTML parser decodes entities in the attribute before the JS engine parses
  the string. Fixed by moving the id into `data-model-copy` on the pill and
  delegating clicks on the static `#model-cards` container to the same
  `handleModelCatalogClick` the catalog grid uses (guarded against
  double-binding). Browser red/green evidence captured with the QA hook and a
  canary `alert`; committed guard: `tests/unit/test_dashboard_ui_safety.py`
  (no `${` in any inline `onclick`; delegated copy wiring present).

## 2026-10-21 — Flash-Next (qwen3.8-flash) cutover completed (agent dsh-flip-main)

- Executed the Flash-Next pipeline end-to-end; verified cold start via gateway:
  144 s end-to-end, 5.72 tok/s decode, correct output. Full details + deviations:
  `docs/FLASH_NEXT_INTEGRATION_SPEC.md` §10.
- Cross-repo change (caretaker-llamacpp): added best-effort `health_polls` YAML
  knob (default 120 s aborted the ~145 s load twice; 400 now in
  `models.local.settings.yaml`); 55 targeted tests pass. Open handoff there:
  `/ensure` blocks the control-API event loop during loads — needs
  `anyio.to_thread` (spec §10.5).
- Guardian config-only fix: `failover.remote_ensure_timeout_seconds` 120 → 420
  (hot-reloaded); covers the caretaker ensure client timeout.
- Binary pin: `30-flashnext-backend.conf` drop-in (qwen4exp build-latest).
  Rollback order: remove drop-in + daemon-reload FIRST, then request
  `qwen3.8-ymq`. Turbo4 entries unlaunchable while pinned; `qwen3.5-9b-q8kv`
  is the dual-binary fallback.
- Measurement caveat: a concurrent CUDA build (sm_120a) skewed early tok/s
  readings (1.28-1.86); quiet-host figure is 5.72.

## 2026-10-25 — guardian loop ingericht (nightly, 04:00 UTC)

- **Wat:** dagelijkse autonome ontwikkelrun ("guardian loop") i.p.v. ad-hoc
  sessies. Trigger = dsh Automation task
  `schedule-9ddb2f08-3237-4b56-bb6c-69b4f0dd137c` (daily `04:00:00`, zone
  `UTC`) gebonden aan loop-sessie `session-290d375d-726c-4871-9820-5105c9b2d80e`
  in workspace `/home/flip/guardian-llmprovider-gateway`. Procedure:
  `docs/GUARDIAN_LOOP.md`; rapportage als comment op issue #30.
- **Autonomie (operator-besluit):** alles behalve merge. Geen merge, geen
  approve, geen push naar `main`, geen force-push, geen issue-sluiting, geen
  herstart van Guardian of enige systemd-unit (de loop draait zelf dóór
  Guardian), geen andere repo's. Caretaker valt binnen scope.
- **Waarom geen systemd-timer:** de dsh Automation-task overleeft host-restarts,
  is zichtbaar/bestuurbaar in de GUI en levert een follow-up message in de
  eigen sessie; een timer zou een tweede, onzichtbare sessie opzetten.
- **Verified (niet aangenomen):** levering end-to-end getest met een
  wegwerp-reminder (`after_seconds` 120) → `deliveryHistory.deliveredAt`
  gevuld, sessie-antwoord `LOOP-DELIVERY-OK`, daarna verwijderd. Alleen de
  dagelijkse taak resteert.
- **Valkuil voor de volgende sessie:** de werkboom van de operator is vaak
  dirty (nu: `config/global.settings.yaml`, `docs/FLASH_NEXT_INTEGRATION_SPEC.md`).
  De loop stopt daar niet op — hij noteert de dirty paden, raakt ze nooit aan
  en staget alleen expliciete paden (nooit `git add -A`/`commit -a`/`stash`).
- **Preset-les:** de schedule-tools (`schedule_create` e.d.) zitten alleen in
  de presets `standard`, `ptc` en `cordis`; het custom preset "Context Regime"
  mount ze niet. Een reminder maken kan alleen vanuit een sessie op zo'n
  preset — de Automation-tasks-pagina heeft bewust géén aanmaakformulier.

## 2026-11-13 — Economical Copilot bridge reliability (isolated implementation)

- **Owner / objective:** session-290d375d, github-copilot/openai/gpt-6.1-sol; operator requested four bridge improvements with minimum request cost. Issues #103/#104/#105; isolated branch `feat/copilot-bridge-reliability`, production checkout and services untouched.
- **Measured route:** configured Guardian Copilot inference uses LiteLLM on4000 then copilot-api on4141; dynamic adapter on4142 is separate. Discovery does not authorize onboarding every model. This implementation deliberately leaves Guardian's provider base URL and selected model allowlist unchanged.
- **Dependency findings:** installed LiteLLM1.103.2 drops normal `prompt_cache_retention`, erases upstream rate-limit headers, replays Responses/messages connection errors inside AsyncHTTPHandler.post despite retry knobs, and omits supplied client in asynchronous Chat→Responses translation. Mock-only tests missed these. Dedicated guarded operations reuse upstream translators, fix one-send transport, carry validated request-local Retry-After, and explicitly close underlying HTTP responses where messages iterators lack close.
- **Lifecycle / safety:** comment-only heartbeat, upstream idle deadline, failure SSE without success DONE, shielded bounded disconnect cleanup; inference itself now watches disconnect before response headers. Structural bad payloads are rejected before generation. Remote messages images cannot use LiteLLM's unrelated module-global media-fetch client; inline data images remain supported.
- **Catalog:** per-row validation/duplicate exclusion and revocation without rollback; safe status counters, valid empty snapshot, bounded usable age. Missing capabilities are not fabricated; known boolean/effort restrictions are validated/enforced.
- **Evidence at checkpoint:** initial full suite2686 passed20 deselected; subsequent focused suite168 passed after transport/disconnect corrections, syntax/pyflakes/whitespace clean. Final actual-runtime check and independent review still in progress; latest final counts belong in PR. No actual provider inference, dependency upgrade, route switch, secret mutation or restart. Cost savings/cache-hit rate unmeasured; only request/metadata preservation can be asserted offline.
- **Next:** finish socket-denied actual-runtime protocol/usage checks, re-run full suite at final head, publish PR and exact `/review`; carry PR follow-up in the existing authorized Guardian loop rather than creating an unsolicited schedule. Do not mark merged, deployed or merge-ready until actual review/check gates finish.

### 2026-11-13T01:56Z — PR106 review remediation

- **Formal review:** head a45348a, PR-Piet review5884896586 requested two catalog fixes and suggested SDK destination/test coverage checks. Four isolated pre-fix regressions verified recursion rollback and falsely-current retained snapshot. Per-entry copy recursion now becomes invalid-row; stale diagnostics reflect failed refresh while age-based usability retains grace.
- **SDK follow-up:** strict actual URL/header checks independently proved embeddings retained the default SDK destination and placeholder key. Explicit configured base URL/key fixes that. Testing429 then exposed LiteLLM embedding's `max_retries or DEFAULT_MAX_RETRIES` turning0 into2 and mutating shared SDK retry config. Embeddings now use the scoped zero-retry SDK endpoint directly, avoiding this falsey-default path and cross-request mutation. Runtime checks assert exact configured destination/auth, successful messages tools/cache usage, embedding float/base64 and all error single-attempt cases.
- **Capability test:** use a valid function-tool schema and assert the capability-specific rejection; malformed input no longer gives a false positive.
- **Verification at remediation checkpoint:**206 focused tests pass; extended actual LiteLLM1.103.2 checker passes with real sockets/DNS forbidden. Full suite running before one coherent push and new exact `/review`. No deployed changes or actual provider inference; billing/cache-hit ratio remain unmeasured.

### 2026-11-13T02:07Z — Retry-After date normalization edge case

- Second PR-Piet review5884987473 confirms all four prior findings resolved and reports one new date-overflow defect: parsed year9999 negative-offset HTTP date overflows during UTC normalization outside the validation try block. A pre-fix unit regression reproduced OverflowError.
- Date parsing, timezone conversion and locale-independent HTTP formatting now share guarded validation. Invalid dates are dropped instead of crashing the mapped429/503 response. Added boundary date cases and both chat/embedding HTTP regressions;212 focused tests pass. Actual socket-denied runtime checks now assert429/503 overflow behavior across chat/Responses/messages with singleHTTP and no invalid Retry-After. Full suite and next exact-head review remain before completion.

### 2026-11-13T02:27Z — Clock and history compatibility review fixes

- Third formal review5885097690 confirms date fix and identifies wall-clock freshness rollback, nullable token/stream options and refusal-only assistant history rejection. Catalog now separates injected wall/monotonic clocks; only successful refresh records monotonic age anchor, with no wall fallback. Rollback/forward-jump, failure-grace and recovery regressions pass; changing diagnostic timestamp alone does not authorize an uninitialized snapshot.
- Optional max_tokens/max_completion_tokens/stream_options null values are accepted as unspecified while actual values remain validated. Assistant refusal text with null content is accepted immutable; protocol-local copies encode it as a Responses refusal item or messages assistant text because the existing vendor translators otherwise drop the turn. Native chat remains unchanged. Exact Unicode/newline text and caller history are preserved in actual socket-denied runtime tests.
- Focused266 tests pass; actual configured-URL/auth protocol checker includes nullable options and refusal replay for all three completion protocols, each oneHTTP. Final full suite and review of the coherent remediation head are the remaining verification gates; production state remains untouched.

### 2026-11-13T02:48Z — Direct-task cancellation during stream close

- PR-Piet review5885247996 confirms clock/compatibility fixes and identifies direct asyncio.Task.cancel after EOF during suspended close. AnyIO shielding alone does not protect against raw task cancellation; earlier closed flag prevented remaining cleanup management. Pre-fix ASGI2.4 regression reproduced a hung/unobserved close.
- One independent cleanup task now owns its deadline, joins and callbacks; duplicate/repeated cancellation joins that same cleanup under asyncio+AnyIO shielding and propagates cancellation afterward. Result/iterator and preheader orphan cleanup share the mechanism. A cancellation checkpoint before DONE prevents a canceled AnyIO scope from appearing as successful EOF when send is synchronous.
- Focused274 tests pass; no public interface change, no additional model calls or production modifications. Full suite and next exact-head independent review remain required.

### 2026-11-13T03:02Z — Nullable completion flags

- Review5885370991 confirms cleanup fix and identifies null n/stream flags incorrectly rejected. Nine pre-fix protocol/flag combinations return400; now null flags are omitted from inference kwargs while actual n!=1/nonboolstream remain rejected. Caller body is not mutated. Focused284 checks and actual socket-denied configured-URL/auth protocol checker pass.
- Full suite initially stopped on unrelated asynchronous WAL request_completed timing test after363 passes; isolated retry passed. Complete rerun collected before final push. No out-of-scope capture/WAL code edits; existing issue/PR101 owns that test-race work. Final current-head review still required.

### 2026-11-13T03:13Z — Transport close ownership and nullable controls

- Review5885447048 confirms nullable flags and identifies the same raw-task cancellation boundary in pre-result HTTP cleanup, plus nullable cache-retention/reasoning controls. Transport now reuses independently owned `_Cleanup`/`_finish_tasks`, closes captured HTTP responses concurrently within one deadline, and observes failing/hung children without masking the upstream status. Tests use real httpx.Response/AsyncByteStream: is_closed alone was insufficient because cancellation could mark the response closed while its byte stream remained unclosed.
- Optional chat kwargs with None are omitted before provider dispatch; capability/cache validation checks actual supplied values only. Nine additional nullable cache/key/reasoning cases and combined actual-runtime null controls preserve default behavior with oneHTTP.
- Focused306 tests pass including13new transport cancellation tests; no public setting/API or production mutation. Full suite, final runtime checker and next exact-head review still determine completion.

### 2026-11-13T03:27Z — HTTPX automatic close boundary

- Review5885533567 confirms pre-result transport cleanup/null controls and identifies earlier SDK automatic nonstream close: HTTPX marks response closed before its physical byte-streamclose finishes. Later response.aclose becomes a no-op after canceled send. Response hook now wraps the owned HTTP byte stream before HTTPX reads/closes, preserves byte iteration and joins one independently owned physical close/deadline. Real MockTransport POST/nonstream and streamEOF/raw/repeated/AnyIO/disconnect tests reproduce/pin this boundary, not only direct hook invocation.
- Nullable tools are accepted as unspecified; non-null tool schemas remain validated. Focused320 tests pass including24transport lifecycle tests and47stream tests. Full suite/runtime and review of the coherent head remain; real provider/billing/activation not exercised.
## 2026-11-13 — Local coverage policy confirmed and CI install errors unmasked

- **Owner:** DSH loop lead, openrouter/z-ai/glm-5.3-flash. The operator explicitly chose to keep the local80% coverage gate without Codecov in GuardianPR96 and caretakerPR23. Issues/PR descriptions are aligned to that decision; earlier agent comments sent through m0nk111 and commit titles alone are not authorization evidence.
- **Guardian change:** preserve `--cov=app --cov-report=term-missing --cov-fail-under=80`, use repository-pinned dependencies and make installation errors visible/fatal rather than `2>/dev/null || echo skip`. Two regression tests validate the local/no-upload/marker/pin contract and synthetic install exit23 propagation without installing anything.
- **Evidence boundary:** previous head1294db2 CI measured82.08% with2553 passed20 deselected. The existing production venv lacks pytest-cov, so a direct local coverage attempt failed at option parsing; no package was installed and no new coverage percentage is claimed. Final CI must measure the new head. The pinned pre-restart gate and ordinary tests validate code separately; no restart/deployment was performed.
- **Related corrections:** caretaker's actual `--cov=caretaker` gate measured81.57%, not the previously quoted93% from `--cov=.`. Its workflow already fails installs honestly; only its coverage documentation needed reconciliation.
- **Loop progress:** PR101's24h window and exact-head review/check gates passed; fresh pinned gate2553 passed, then one squash merge26707cf at2026-11-13T10:27:37Z. PR106 remains inside its24h window ending no earlier than2026-11-14T03:35:53Z. G2-01 remains blocked on operator deployment/G1 exit; production dirty files preserved.

## 2026-11-30 — Media archived with its segment; 3 corrupt segments in the archive

- **Owner:** DSH subagent `media-archive-impl` (implementing model `deepseek-v4.1-flash-1017`), PR `feat/archive-media-with-segments`. Operator decision 2026-11-30: media must move with the capture segment that references it, **explicitly no symlinks** (rejected by the operator).
- **Why:** `image_media.path` is relative to the capture root, so an archived segment whose media stayed in `data/capture` points into a tree that is supposed to shed it. Measured 2026-11-30: `media/` holds 21,944 files / 9.0 GB; 10,633 files / 4.42 GB are referenced by the 168 local segments; 11,311 files / 4.47 GB only by the 1,631 archived ones; 0 dangling references.
- **Reference shape (verified against a live local segment):** `{"type": "image_media", "image_media": {"path": "media/<request_id>_<idx>.<ext>", "sha256": "<hex>", "mime_type": "image/png", "size_bytes": N, "width": W, "height": H}}`. Names are request-scoped, not content-addressed, so no hash dedupe is available — two segments sharing one file is possible and must be handled (copy once, delete once).
- **`zlib.error` is not an `OSError`.** A gzip read wrapped in `except OSError` lets a damaged stream escape as a crash. Read-only sweep 2026-11-30: **0 of 168 local segments unreadable, but 3 of 1,631 archived segments are corrupt** — `guardian_capture_1787760146_6.jsonl.gz` (EOFError, truncated), `guardian_capture_1788030276_71.jsonl.gz` (`zlib.error: invalid block type`), `guardian_capture_1788259275_128.jsonl.gz` (EOFError, truncated). Their media references are unknowable without repair, so the backfill leaves their files local and reports them; the files were not modified.
- **The active WAL is plain JSONL, not gzip.** `guardian_capture_current.jsonl` is uncompressed and can reference media, so every local-reference scan has to dispatch on the suffix — treating it as gzip makes the one certainly-live file unreadable and (in the archiver) withholds every media delete forever.
- **Cost of the local reference set:** a full scan of the 168 local segments (6.77 GB gzip) takes ~159 s with a line-level marker prefilter and ~85 s with the chunked substring probe; it runs only when a frozen segment actually references media, against a 6 h `TimeoutStartSec`.

## 2026-12-01 — Scheduler stop authority made explicit (issue #147)

- **Owner:** DSH subagent `sched147-impl` (implementing model `deepseek-v4.1-flash-1017`), branch `fix/scheduler-stop-authority`. Operator decision 2026-12-01: `caramba-backend` and `agent-forge` are dead projects and may be archived.
- **Measured defect (2026-12-01):** neither unit exists in systemd's unit load path at all — a read-only scan of `/etc/systemd/system`, `/run/systemd/system{,/{generator,.early,.late,transient}}`, `/usr/local/lib/systemd/system`, `/usr/lib/systemd/system` (and the `/lib` symlink) finds no `caramba-backend.service` or `agent-forge.service`. The scheduler nevertheless fired two `sudo systemctl stop` calls per weekday between 04:00 and 11:00 UTC and swallowed the failure. `systemctl is-enabled` reported `not-found` for both (operator check).
- **Fix shape:** `services_to_stop: []` in the repository config (host service names are host-local, never a repo fact) plus a new `services_control.enabled` switch that defaults to **false**. With it off the scheduler runs no systemd command at all and logs one refusal line per window transition. A value that is not a YAML boolean raises `ValueError` at startup instead of being read as false.
- **Skip instead of a doomed call:** every configured name is resolved against `systemd.unit(5)`'s unit load path by a read-only path scan (no shell, no privilege). `found` → act; `masked` (symlink to `/dev/null`) and `not-found` → a `WARNING` naming the unit and the reason, no call. `UnitPath=` overrides in `/etc/systemd/system.conf` are not modelled — that degrades to `not-found`, i.e. a skip.
- **No new false positive for #150:** the new refusal/skip lines deliberately avoid every entry in `scripts/smoke_boot.py`'s `BACKEND_CONTACT_MARKERS` (which includes the bare word `systemctl`), and a test pins that against the real marker tuple. The two announcement lines keep their exact text; dropping them from the marker list stays #150's fix.
- **Log-verb correction:** the stop path emitted `Successfully stoped` (never `Successfully stopped`), so smoke_boot's documented `Successfully stopped` marker could never match a real stop. Verbs now come from one `_ACTION_FORMS` table, so both `Successfully stopped` and `Successfully started` are emitted (and matched) on real actions only.
- **Tests:** `tests/unit/test_scheduler_maintenance.py` (44 tests) — zero-invocation assertions on the injected executor, stop/start argv pinned, missing/masked/invalid names skipped, empty list quiet, malformed values rejected, injectable window clock, and an end-to-end run of the real repo config on a Monday 06:00. No test spawns a process: `subprocess.run`/`Popen`/`check_output`/`check_call`/`call` are tripwired with a `BaseException` (an `Exception` would be swallowed by `manage_service`'s own handler). Mutation check: removing the switch guard turns 5 tests red.
- **Not verified:** no live boot inside the window and no `systemctl` was run at all (hard constraint), so the "no `sudo systemctl` in the journal" claim rests on the unit tests plus the argv assertion, not on a real boot.
- **Review remediation (PR #161, PR Piet `CHANGES_REQUESTED` on `316bb79c`, model `github-copilot/openai/gpt-6.1-sol`):** two findings, both verified against the code and fixed. (1) *Template instances:* `worker@blue.service` with only `worker@.service` on disk is a real unit to systemd (`systemd.unit(5)`, "Instantiated units"), but the literal-filename lookup called it `not-found`. `template_unit_name()` now supplies the `name@.suffix` fallback, tries the literal file first, and the instance name is what gets acted on. (2) *Symlink cycles:* `Path.resolve()` answered `RuntimeError` up to Python 3.12 (measured: 3.14 returns the loop path instead of raising), and the lookup runs outside `manage_service`'s handler, so it escaped `asyncio.to_thread` and killed the scheduler loop. Both exceptions are now caught in `_probe_unit_file()` and reported as an `unreadable` skip. 6 new tests (50 total); mutation checks re-run on the new head: authority guard → 3 failed, existence skip → 5 failed, restored byte-identical (`sha256 a89a37e8…`) and green again.

## 2026-12-01 — Graceful drain, layer 1 (restart no longer drops admitted work)

- **Owner:** DSH subagent `drain-impl` (implementing model `deepseek-v4.1-flash-1017`), branch `feat/graceful-drain`. Operator decision 2026-12-01: a restart must hold what it already admitted — shed queued work with `503` + `Retry-After`, finish in-flight work inside a configurable window. Layers 2 (socket activation) and 3 (nginx 503) are explicitly out of scope.
- **Why:** DSH retries `TRANSPORT`/`SERVER`/`STREAM_CLOSED`, but every retry is another billed generation and a mid-stream retry discards the tokens already generated. Design + measurements: `docs/decisions/graceful-drain-layer-1.md`; config: `CONFIG_SCHEMA.md` §14 (`shutdown.drain_timeout_seconds: 25`, `shutdown.retry_after_seconds: 5`).
- **Measured (throwaway instance, smoke-boot recipe, six boots):** cold start 1.504 s min / 1.521 s median / 2.149 s max to HTTP-ready; SIGTERM→exit 0.415–0.523 s. That is the gap `Retry-After: 5` is sized from and the floor for the layer-2 hold window.
- **Measured drain:** a 3 s in-flight request completes with status 200 and its full body after SIGTERM; a request queued behind it gets `503 shutting_down` + `Retry-After` and never reaches the backend (fake backend logged one call). With `drain_timeout_seconds: 1`, a 6 s SSE stream is cut after 5 delivered chunks and logged `✂️ … cutting SSE response`; a plain request cut before its first byte instead gets a well-formed `503` + `Retry-After` with `reason: "drain_timeout"`. Capture's WAL writer stops after the drain window, and the WAL file held its record.
- **Design note (evidence over plan):** Guardian does **not** install its own SIGTERM handler — `uvicorn.Server` owns the signal, and its handler only flips `Server.should_exit`; `app/main.py` polls that flag every 50 ms and starts the drain. The process still exits by signal (`rc=-15`), which is the contract `scripts/smoke_boot.py` encodes. What was *wrong* in the old path: `timeout_graceful_shutdown` was unset (unbounded wait), a queued request could still take a slot and start new backend work during shutdown, and systemd's default 90 s `TimeoutStopSec` turned a deep queue into SIGKILL with no log line.
- **Tests:** `tests/unit/test_graceful_drain.py` (16 tests, fake backend, tmp paths). `docs/G0_ENDPOINT_AUTH_MATRIX.md` re-pinned (48 rows) because route line numbers moved. Smoke-boot markers all avoided.
- **Not verified:** no production restart (out of scope) and no multi-worker model; a cloud stream longer than the window is cut by design.
- **Review remediation (round 2, four `[verified-bug]` findings, all reproduced first):** (1) the shutdown watcher no longer writes `should_exit` on the other uvicorn listener — pre-arming turned uvicorn's re-raised SIGINT into `force_exit`, which skips `lifespan.shutdown()` (no WAL flush, no pid cleanup) on every Ctrl-C; both listener orders are now tested. (2) A tracked request with no queue entry was ended with `task.cancel()`, which uvicorn's `run_asgi` turns into a generic 500 when no response started; the gate now answers `503 shutting_down` + `Retry-After` itself and still cuts a body already on the wire. (3) `scope["path"]` is percent-decoded request data and could forge a log line with `%0d%0a`; path and method now go through `app/log_safety.clean_log_value` (exemption matching keeps the raw value). (4) A ~400-digit YAML integer raised `OverflowError` from `float()` in the shutdown loader and blocked startup; it is now caught with the other unusable values. Each fix has a regression test and a mutation check; branch merged with `main` `95f05a3` (one conflict-free merge commit, no force-push).
- **Review remediation (round 3, one `[verified-bug]`):** cancelling the drain gate's child task without awaiting it left the downstream app's async `finally` cleanup (capture dispatch, upstream close, queue bookkeeping) running detached while the middleware untracked the request, so the drain could close and stop the capture WAL underneath it. The gate now cancels **and awaits** the child on every exit path, and the last-resort force-cancel in `_terminate` waits one bounded grace period before abandoning a task; uvicorn's backstop became `drain + 3 x grace + 5 s` (36 s shipped). Mutation (await removed) turns the new outer-cancellation test red; removing the bounded force-cancel wait turns the other new test red.
- **Review remediation (round 4, one `[verified-bug]`):** the last-resort phase cancelled and awaited stragglers one at a time with a fresh grace each, so it cost `N x 2 s` — a bounded stop that grows with N. It now cancels the whole batch and waits once with a single deadline (measured with 4 stragglers x 0.5 s cleanup: 1.02 s fixed vs 2.53 s serial; mutation = serial grace restored turns the new timing test red). uvicorn's backstop was re-derived, not copied: the coordinator's worst case is `drain_timeout + 3` N-independent grace phases, so `+ 3 x grace + 5 s` (36 s) is correct, and the WAL stop (<=10 s) runs after it — whole stop ~46 s worst case, inside the 90 s `TimeoutStopSec`.

## 2026-12-01 — Archive wedge via the margin, and an install block that shipped unrendered templates (issue #153)

- **Owner:** DSH subagent `issue153-impl` (implementing model `deepseek-v4.1-flash-1017`), branch `fix/archive-wedge-and-install-docs`. Both items are review findings recorded on `#153` after PR `#151` merged with 0 blocking.
- **Measured defect 1 (`scripts/archive_capture.py`, the space guard):** the guard was `needed = pending + margin_bytes` unconditionally, so a rerun after a kill between the copy and the delete step planned **0 bytes** and still demanded the full 1 GiB margin. Measured on a tmp fixture (3 cold segments, all 3 already verified in the archive, free space injected 1 byte below the margin): `origin/main` exits **2** and leaves all 6 source files; the branch exits **0**, deletes them and records `result=ok`.
- **Fix shape 1:** `required_margin(pending, margin_bytes)` returns `0` when nothing is pending and `margin_bytes` otherwise, so a zero-write plan is never refused while every non-empty plan keeps the exact, equally strict `pending + margin`. `scripts/backfill_archived_media.py` already guarded with `if pending:` — the archiver was the outlier, not the convention.
- **Measured defect 2 (`docs/INSTALL.md`):** the copy-paste block ran `sudo install -m 644` on the **raw** `deploy/systemd/guardian-capture-archive.{service,timer}`; the rendering requirement came only in the paragraph *after* it. Followed verbatim it installs `User=@RUN_USER@`; `systemd-analyze verify` on that copy says `Unit configuration has fatal error, unit will not be started`.
- **Fix shape 2:** the block now renders into a private `mktemp -d` staging dir (a literal `str.replace`, no `sed` — see round 2), runs a `grep -n '@[A-Z_]*@'` gate that refuses to install a surviving placeholder (the same check `scripts/install.sh` already runs over `deploy-rendered/`), and only then calls `install` — order is the point, not wording. On a rendered copy `systemd-analyze verify` exits 0 with no output.
- **Review remediation (PR #163, PR Piet `CHANGES_REQUESTED` on `a37613b7`, model `github-copilot/openai/gpt-6.1-sol`):** one `[verified-bug]`, and it was valid — the block staged into fixed `/tmp/guardian-capture-archive.*` paths, which another user on a shared host can pre-create as a symlink or swap between the placeholder check and `sudo install`, installing an attacker-supplied unit (a service may name `User=root`). Fixed with `WORK="$(mktemp -d)"` (measured: `drwx------ flip`) and all privileged commands inside the success branch only. Re-testing under `set -euo pipefail` also exposed that a bare `grep`/`case $?` gate aborts an errexit script, so the status is captured with `grep … || rc=$?`; four branches were then driven explicitly — clean render installs and removes the staging dir, a surviving placeholder refuses, a vanished staged file (grep rc 2) refuses, a failed render refuses, and only the first installs anything.
- **Round 2 (same PR, `[verified-bug]` on `docs/INSTALL.md:290`):** `sed` replacement metacharacters. Measured: with `INSTALL_DIR=/srv/R&D/guardian` the old block rendered `ExecStart=/srv/R@INSTALL_DIR@D/guardian/venv/bin/python` (`&` expands to the whole match) and a path containing `|` killed the `s|…|…|` expression outright (`sed: unknown option to 's'`). The placeholder gate caught the first case — which is exactly why the defect stays silent for an operator who greps nothing. A shell-side `esc()` was the suggested fix, but measurement showed it needs **three** escaping layers (unit-file `\`/`%%`, sed `\`/`\&`/`\|`, and the shell's own double-quote backslash rules), and two attempts still produced `pct\%off`, four backslashes where the unit needs two, and leaked `\$`/`\"`/`` \` `` into the unit — i.e. the same silent-breakage class. The renderer now substitutes literally (`str.replace` over values passed in the environment, never interpolated into a command string); the unit-file doubling it initially carried is superseded by the guard in round 3.  Measured then, with `systemd-analyze verify` on each rendered copy: plain, `&`, `|`, `%`, `$` and a combined `R&D%x|z$q` path all rendered byte-correct and verified exit 0, while a backslash and a space stayed unsupported by systemd and the templates — which is what round 3 turned into an explicit refusal.
- **Round 3 (same PR, `[verified-bug]` `Unit quoting` on `docs/INSTALL.md:302`):** a path containing `"` rendered clean, passed the placeholder gate, and stayed command-line syntax in the **unquoted** `ExecStart` template — so the block installed and enabled a unit systemd misparses. That made the pattern explicit: no arbitrary path can be carried into an unquoted template, and each round found one more character (`&`, `|`, `%`, `\`, space, `"`). The renderer no longer tries to escape: a `refuse_unsafe()` guard rejects anything outside `[A-Za-z0-9/._+-]` for both `INSTALL_DIR` and `RUN_USER`, with a message naming the offending character and the reason (unquoted templates), before `mktemp` creates anything. Measured: `&`, `|`, `%`, `\`, space, `"`, `$` each exit 1 with the message and install nothing; a plain path still installs and verifies exit 0. The now-dead unit-file doubling (`\`→`\\`, `%`→`%%`) was deleted with it. **Known limitation, not a fix:** the real answer is quoting inside `deploy/systemd/*` (`ExecStart="…"` with systemd's `\"`/`\\`), a separate change; until then a non-plain path is refused.
- **Process failure, reported precisely:** the first test harness (the path matrix) let **four** privileged calls through its neutralisation, not one: `sudo systemctl daemon-reload` and `sudo systemctl enable --now guardian-capture-archive.timer`, twice each, at 18:28:24 and 18:28:25 UTC (PWD `…/srv/normal/guardian` and `…/srv/pct%off/guardian`). Effect: none — no unit file appeared in `/etc/systemd/system`, no `timers.target.wants` symlink, `enable` failed with "Unit file … does not exist", and `daemon-reload` reloaded an unchanged unit set. Cause: my own sed transformation fell into exactly the `&`/`|` trap under discussion; the harness was then rewritten in Python with a hard guard that refuses to run while any `sudo`/`systemctl` line survives in the generated script.
- **Tests:** `tests/unit/test_archive_capture.py` +3 (the `required_margin` rule, the zero-write run that proceeds and deletes, and the non-empty plan that still refuses one byte short of `pending + margin`); archiver suite 92 passed, full suite 3730 passed / 20 deselected. Mutation check: restoring `margin = self.margin_bytes` turns exactly the new zero-write test red and nothing else.
- **Not verified:** the timer is still not installed and nothing is deployed — no unit file exists in `/etc/systemd/system`, no `wants` symlink, and `systemd-analyze verify` ran on tmp copies only. Four privileged `systemctl` calls did leak from a test harness (see the process note above) with no effect on the host; that is a failure, not a footnote. No `CHANGELOG.md` entry: the last 103 commits to `main` did not touch it either.

## 2026-12-02 — The backfill's discard could delete the only verified copy (issue #157)

- **Owner:** DSH subagent `issue157-impl` (implementing model `deepseek-v4.1-flash-1017`), branch `fix/backfill-discard-safety` in a `/tmp` worktree.
- **Measured defect (`scripts/backfill_archived_media.py:839`):** after a failed copy `_copy_and_verify` called `_discard_unverified(target)`, and that helper unlinked the target **unconditionally** while its docstring promised to remove only a file that "does not hash to its reference". The two disagree exactly when the target is a good copy: backfill plans a MOVE → the hourly archiver copies the same file, verifies it and deletes the local source → the backfill's copy fails (its source is gone) → the target, now the only copy, is deleted while the run reports a copy error. Demonstrated at process level on a tmp tree (`/dev/shm`, real CLI, a stub `rsync` playing the archiver's side): `origin/main` ends with the archive copy **GONE** and the local source **GONE**; the branch keeps it and prints "it is the only copy".
- **Fix shape 1 (discard):** the unlink now needs three facts measured immediately before it — the target is a regular file, its own SHA-256 differs from the digest the reference records, and the local source is still present *and still hashes to that digest* (re-measured: "verified at plan time" is a fact about the past). A good target is kept even when the copy failed; a target that is provably bad but has no proven source is kept for inspection and reported. The legitimate repair path (broken target + proven good source — the ENOSPC stub from an interrupted copy) still removes it, so the next run is not wedged.
- **Fix shape 2 (one lock):** the tools took separate lock files (`<archive>/.archive.lock` and `.backfill.lock`), so a run of each was refused by neither. The backfill now imports the archiver's `LOCK_NAME` and its own `.backfill.lock` is deleted — one resource, one lock, no second mechanism. The archiver keeps its exit-0 skip on a busy lock (a timer must not wedge or go red on a transient holder; the next iteration retries); the operator-driven backfill **refuses** (exit 2) instead of reporting "already running — nothing to do" for a run that did nothing. Demonstrated with a real second process holding the lock: pre-fix the backfill moves media despite it, the branch exits 2, the archiver skips (exit 0, no audit line) while a control run with no lock archives normally.
- **Mirror check (archiver): no equivalent shape.** Its only destination unlink is its own `SHA256SUMS` temp file; the copy and verify failure paths leave the destination alone and withhold every deletion, and its source unlinks are gated on `_dest_hashes` (verification proof) plus `_deletable` (still a regular file directly in the source). Nothing changed there beyond the shared-lock wording.
- **Tests:** `tests/unit/test_archive_capture.py` +10 (six proof/no-proof combinations, the end-to-end "good target + source vanished + failed copy" scenario including the self-healing next run, the one-lock assertion, both sides of the shared lock); 102 passed, full suite 3740 passed / 20 deselected. Before/after: all 10 fail against `origin/main`'s scripts (the scenario test on "the only surviving copy must never be deleted"). Mutation check: unconditional unlink restored → 5 red; source re-check dropped (`source_verified = True`) → 3 red; restored byte-identical (`sha256 1d6852cc…`).
- **Not verified:** the race was **simulated, not reproduced with two live tools** — the archiver's side of the data-loss demo is a stub `rsync`, and the lock evidence covers exclusion, not a replayed interleaving. Nothing ran against `data/capture` or `/mnt/barracuda2`. No `CHANGELOG.md` entry (the recent capture PRs did not add one either).

## 2026-12-04 — Capture media names were reusable, so a rewrite stranded a record's hash (issue #169)

- **Owner:** DSH subagent `media-name-fix` (implementing model `deepseek-v4.1-flash-1017`), branch `fix/unique-media-names` in a `/tmp` worktree.
- **Defect (`app/capture/media.py:121-131`):** the media file name was `f"{request_id}_{idx}{ext}"` and the write opened with `O_TRUNC`, so a second payload under the same `(request_id, idx)` silently replaced the first while the earlier segment kept its `sha256`/`size_bytes` forever. `idx` is the block index **within a message**, so the collision needed no replay at all: two images at the same block index of different messages in one request already shared one file. Measured on the live corpus (issue #169): 5 171 of 11 311 archived-reference media files do not hash to their reference; the file behind the first proved case (`media/ffe535a6-…_1.png`) is 1 062 435 B today against the 522 438 B its 2026-09-01 segment records.
- **Fix shape:** the name is now a content address — `media/<request_id>_<idx>_<sha256><ext>` (`media_file_name` is the single implementation; the digest is the one the record carries). Identical bytes reuse the stored file without rewriting it, an interrupted write (a strict prefix) is completed, and a different payload at the target is refused with `{"error": "write_conflict"}` instead of being truncated. The two producers (OpenAI `image_url`, Anthropic `image`) now share `_store_image`, so their error references cannot drift.
- **Readers unchanged:** `safe_media_name` validates structurally (one component under `media/`, `A-Za-z0-9._+-`), never by shape, so the 1 691 archived segments with `<request_id>_<idx>.<ext>` keep resolving; only the docstrings in `scripts/archive_capture.py` changed. The contract and the honest statement about the overwritten 5 171 files live in `docs/schema.md` §"Media files — the path contract".
- **Review remediation (round 2, PR #171, PR Piet `CHANGES_REQUESTED` on `64bce08f`, model `github-copilot/openai/gpt-6.1-sol`):** one `[verified-bug]`, and it was valid — the existence read was `lstat`-then-`open`, so a symlink swapped in between *was* followed by the new read even though the write path carries `O_NOFOLLOW` (a link to an endlessly readable device being the unbounded-allocation case). It now opens the path **once** with `O_RDONLY|O_NOFOLLOW|O_NONBLOCK` and works only on that descriptor: `fstat` must report a regular file, a file larger than the payload is refused from its size without being read, and the comparison streams in fixed 1 MiB chunks (`PAYLOAD_COMPARE_CHUNK`) against the payload already in memory, so growth mid-read is refused at the byte where it stops being a prefix and the read's own allocation is O(chunk). Measured: with `O_NOFOLLOW` removed the swap simulation and the symlink test both go red, the log showing the link's target being read; restored, both pass. New tests: the swap simulation (a stale `lstat` describing the regular file that used to be there), a payload larger than two chunks reused through the chunked comparison, and a file that grows during the read.
- **Review remediation (round 3, PR #171, PR Piet `CHANGES_REQUESTED` on `64ad0e5`, model `github-copilot/openai/gpt-6.1-sol`):** one `[verified-bug]`, and the same family again — the *write* side. `_apply_file_mode` opened the target `O_WRONLY` after a separate check, so a FIFO swapped in between made that open wait for a reader forever: media extraction hung instead of failing open. Rather than patch the third instance, the module was swept — exactly **one** `os.open` now exists (`_open_regular_file`), it always adds `O_NOFOLLOW` + `O_NONBLOCK`, and it demands `S_ISREG` from `fstat`; the whole payload decision (reuse byte-identical content / complete an interrupted write / refuse different bytes) plus the write happens on that single descriptor (`_open_payload_target` returns `new` / `same` / `prefix`). `_classify_existing_payload` and `_apply_file_mode` are gone, and creation is `O_CREAT|O_EXCL` so a file this writer did not create is never truncated blind. Measured: with `O_NONBLOCK` removed, the FIFO helper test blocks and a SIGALRM guard aborts it after 5 s (`HungOpen`, deliberately **not** a `TimeoutError` — that subclasses `OSError`, capture treats every `OSError` as a fail-open write failure, and the first mutation run therefore reported the blocking test as *green*). Adjacent finding, left alone: `app/capture/wal_writer.py:654` opens the active WAL with `O_WRONLY|O_CREAT|O_APPEND` (no `O_NOFOLLOW`/`O_NONBLOCK`) and chmods the path afterwards — the same pre-existing shape, outside this PR's delta, its own change.
- **Review remediation (round 4, PR #171, PR Piet `CHANGES_REQUESTED` on `89ffa53`, model `github-copilot/openai/gpt-6.1-sol`):** one `[verified-bug]` and a real one — a prefix race. Two writers of *identical* bytes under one `(request_id, idx)` reach one file (the name is the digest); A creates it half-written, B classifies it as a prefix and used to `ftruncate(0)` + rewrite, so B could discard A's just-completed bytes and, if B then failed, invalidate the reference A had already returned. Fix: **resume at the verified prefix offset, never truncate.** `_classify_open_payload`/`"new"|"same"|"prefix"` became `_verified_prefix_length` + `_open_payload_target(...) -> (fd, verified)`, and the writer only ever writes `raw[verified:]` with `os.pwrite` (positional, so the offset cannot drift); a complete file is reused with no write at all. Truncation is gone from the module — creation is `O_CREAT|O_EXCL`, so the only file that could need it is one this call created empty. Slot audit of five interleavings, each a test: (1) two threads, same payload → one file, both references identical, content complete; (2) A completes the file mid-race and B's write then fails → file untouched, B records `write_failed` (the mutation restoring `ftruncate` turns exactly this one red); (3) A crashes at a third → B's write makes the reference resolve and repairs the drifted mode; (4) different/tampered bytes at the name → `write_conflict`, file untouched (oversized, shorter-mismatch and same-length-mismatch branches each covered); (5) reuse of a complete file with a manipulated mode → mode repaired, and a `pwrite` spy that raises `AssertionError` proves no payload byte is written. Explicitly **not** fixed without locking: a *foreign* process (not one of ours) truncating or appending inside the same file — the file only ever grows under Guardian's own writers, and `fstat`/prefix verification catches what it can, but a hostile co-writer to `data/capture/media` is outside the single-writer contract. No lock or atomic rename is needed for Guardian's own concurrent writers, and none was added.
- **Tests:** `tests/unit/test_capture_media.py` +11 (name contract, two payloads under one `(request_id, idx)`, two images at one block index in one request, identical bytes reusing the file by inode/mtime, a foreign file refused, an interrupted write repaired, an old-name file untouched, plus the #49 mode/symlink cases re-pointed at the content address), `tests/unit/test_archive_capture.py` +3 (both shapes through `safe_media_name`/`manifest_entry_name`, one segment carrying both archived end to end, a content-addressed file backfilled), and two fixtures that hard-coded `…_0.png` now take the writer's name. Mutation, measured: restoring only the pre-#169 name (guard kept) turns 10 writer tests red; restoring the pre-#169 writer exactly (name + blind truncation) turns 8 red, including both payload-loss tests; deleting only the existence check turns 3 red.
- **Not verified / not in scope:** the 5 171 files cannot be recovered — the bytes are gone; #169 stops new ones joining that set and changes nothing about the archiver's policy of exiting non-zero when it meets one (that policy question is still the operator's, per the #169 comment). Nothing ran against `data/capture` or `/mnt/barracuda2`; no service was restarted and nothing is deployed.

## 2026-12-09 — A strata model was activated on llama's caretaker route (guardian #190 follow-up)

- **Owner:** DSH subagent `guardian-ensure-engine` (implementing model `deepseek-v4.1-flash-1017`), branch `fix/ensure-engine-route` in `.agents/worktrees/ensure-engine-route` from `c62a9bf`.
- **Measured defect (production host, 2026-12-09 00:35Z):** `POST /v1/chat/completions {"model":"ai-kvm2-local/qwen/qwen4-35b-a3b@strata"}` answered 503 with caretaker's `409 model_engine_not_served` / `serve_route: /strata/ensure`: the suffix was parsed and the hop was right, but the activation call still went to caretaker's llama `/ensure`. The bare name 503'd for the same reason, because the catalogue's `default_engine` was never adopted (`_LAUNCH_SOURCED_FIELDS` carried `engines` from #190, not `default_engine`).
- **Deployment finding (it cost a wrong diagnosis):** the production checkout `/home/flip/guardian-llmprovider-gateway` is at detached HEAD `8a6549f` — before #190 — and `app/gateway/engine_routing.py` does not exist there. The service restarted at 00:52:25Z (pid 2723967) from that checkout, so from that moment `/v1/models` cannot advertise any `@engine` id. "No suffix after a restart" is a deploy-at-an-old-SHA fact, not a missing adoption field: `engines` IS in `_LAUNCH_SOURCED_FIELDS` since 84f88a5 (`git log -S '"engines"' -- app/local_inference/model_registry.py` shows only that commit), and the new discovery test passes on the pre-change head. Deploying `main` (>= c62a9bf) is a prerequisite for the engine-id goal.
- **Fix shape:** one resolution (`engine_routing.resolved_engine`: explicit suffix, else the catalogue's `default_engine` / only variant / flat `kind`, gated on a configured `engine_urls` entry) decides both the upstream hop and the caretaker route (`caretaker_ensure_path`: llama -> `/ensure`, else `/<engine>/ensure`; never a fallback chain, which would activate two engines). `default_engine` is now an adopted launch field. The engine surface's own 200 shape is understood (`model`; `profile_source: "unknown"` for an engine caretaker adopted), and the llama-only post-ensure identity probe and adoption poll are skipped for non-llama engines — they read the llama process, so on the strata path they are blind or false-positive.
- **Tests:** `tests/unit/test_engine_activation_routing.py` +16; full suite 3979 passed / 20 deselected; `ruff check app scripts tests` clean; two existing engine tests updated because a single-variant entry now resolves to that variant (caretaker's rule). On the old head 13 of the 16 new tests fail.
- **Not verified:** no live call was made (no engine start, no GPU). A strata COLD start can still outlast the 5 s control timeout: the adopt-poll only probes llama, so that path fails closed after the window (a retry hits the warm engine). And the engine's own `/v1/models` reports `qwen4-35b-a3b-ud-q4_k_xl` while Guardian forwards `qwen4-35b-a3b`; whether the engine validates the body `model` is unmeasured and unchanged by this PR.

## 2026-12-09 — A failed or cancelled engine swap licensed a second release (guardian #194 review)

- **Owner:** DSH subagent `swap-stale-conflicts` (implementing model `deepseek-v4.1-flash-1017`), branch `fix/engine-swap-start-conflict` in `.agents/worktrees/engine-swap` from `2371c45`.
- **Measured defect (reviewer `[verified-bug]` on #194, `caretaker_runtime.py:930-980`):** `_swap_engine` advanced the per-engine swap generation only on SUCCESS. Two requests observe the same `strata_start_conflict`; the winner releases the warm profile and its cold ensure times out (5 s client budget against a cold start) while the daemon keeps starting it. The waiter's staleness test (`generation > observed`) therefore still reads "current" and it issues a SECOND destructive release against that start. Cancellation leaves the same gap: the release already reached the daemon and nothing came back to prove what state the engine ended in.
- **Fix shape:** the attempt (release + ONE retried ensure) is wrapped in `try/finally` INSIDE the per-engine lock, and the generation advances in the `finally` — so success, typed failure, an unexpected exception and `asyncio.CancelledError` all invalidate the conflicts observed before the attempt. `finally` instead of `except` clauses because `CancelledError` is a `BaseException` that no exception list sees, and one bookkeeping path is enough. The counter keeps its single meaning (the stale-evidence epoch read before the first ensure, fail-safe direction only): no second counter, no widening into a loaded/up flag, no change to the one-release/one-retry rule. The join path is deliberately outside the `finally`: it performs no release, so invalidating there would only turn a recoverable conflict into a spurious typed failure.
- **Second finding, same review cycle (the earlier of the two reviews posted at `2371c45`, `caretaker_client.py:354`):** the start-conflict test was a frozenset membership check on `body.get("error")`, so an error body carrying an object or array in `error` (`{"error": {"message": "unavailable"}}`) raised `TypeError: unhashable type` before any status handling — outside the typed `CaretakerError` contract, including the `503 → CaretakerModelLoadFailed` mapping that keeps a failed load from ever becoming a destructive release. Fixed with the review's own suggested shape (`isinstance(..., str)` first, then the membership test), with 5 tests: object/array/number/null on the 503 carrier and object on the 409 carrier. RED on `2371c45`: 3 failed / 2 passed (both unhashable cases raise `TypeError` at `caretaker_client.py:354`); GREEN here.
- **Tests:** `tests/unit/test_engine_swap.py` +3, asserted on the recorded call sequence rather than the status code. (1) The reviewer's concurrent-timeout race: A times out at `stage=ensure` while the daemon's start keeps running, B joins it — exactly ONE `/strata/release` in the whole race; on `2371c45` the same test finds a second `release` at index 5, with `released_models == [WARM_MODEL, REQUESTED_MODEL]` (the in-flight start unloaded). (2) Cancellation mid-swap: B joins the surviving start instead of releasing. (3) An unexpected non-caretaker exception from the release: B fails typed and releases nothing. On `2371c45`: 3 failed / 13 passed; on this head: 16 passed.
- **Not verified:** hermetic `httpx.MockTransport` only — no engine, no GPU, no live caretaker call. That a gateway-side HTTP timeout does not stop caretaker's own start is modelled in the fake from caretaker's documented behaviour, not re-measured here. The 5 s client timeout versus a cold start remains the readiness work tracked in #192.

## 2026-12-24 — A queued streaming request was silent until a slot arrived (guardian #221)

- **Owner:** DSH subagent `queue-visibility-221` (implementing model `deepseek-v4.1-flash-1214`), branch `queue-visibility-221` in `.agents/worktrees/queue-visibility-221` from `394e71f`.
- **Measured defect (repro):** with the single slot held by a blocker, `POST /v1/chat/completions {"stream": true}` did not return a response object at all for the duration of the queue wait — the handler awaited `_begin_queued_request` before constructing the `StreamingResponse`, so no headers and no events reached the client. A client idle timeout that counts events (e.g. `pi-ai` at 300 s) aborts; Guardian logs `Cancelled while queued (client_disconnected)`.
- **Fix shape:** a streaming local route now runs its post-admission work in a task and races a queue-wait signal against completion. A request that acquires its slot without waiting takes the original code path unchanged (status codes, headers, capture, live row). A request that genuinely waits returns an SSE response immediately and emits, while queued: a normal `data:` `queue` event `{"type": "queue", "request_id", "position", "reason", "waiting_s"}` on wait start and whenever position/reason changes (`reason`: `slot_busy | owner_active | ahead_in_queue | draining | unknown`), and an event-shaped keepalive at the existing heartbeat interval (OpenAI empty delta, Anthropic `event: ping`, Responses `response.in_progress`). Both stop when the slot is granted; the `: guardian-keepalive` comment stays for intermediaries.
- **Reporting:** `keepalives_emitted` now includes the queue-phase events in the existing `stream closed …` summary (`keepalives_pre_counted` on `iter_sse_lines_with_watchdog`); a stream that ends while queued logs its own summary with `end_reason=client_disconnect | cancelled | exception` and `queue_events_emitted`. A late failure after an early SSE start is delivered as an in-stream `error` event (HTTP status was already committed); a request that never waited keeps the ordinary HTTP error status.
- **Files:** `app/proxy/queue.py` (`wait_for_turn` optional events, `queue_wait_state`, `wait_reason`), `app/gateway/streaming.py` (event builders, `QueueWaitEventSink`, shared summary log, pre-counted keepalives), `app/gateway/queue_helpers.py` (sink attach/read, cancellation cleanup), `app/gateway/routing.py` (local path extracted to `_serve_local_inference`, dispatch/relay). `app/proxy/server.py` needed no change.
- **Tests:** new `tests/unit/test_queue_visibility.py` (+10: queue wait events/stop-on-running/position change/reason vocabulary, pinned SSE JSON/keepalive shapes, pre-counted summary, real-route queued stream with queue event + keepalive within the interval, immediate-slot fast path unchanged, disconnect while queued cancels with `client_disconnected` and reports `end_reason=client_disconnect`). Full suite: `4586 passed, 20 deselected`; `ruff check .` clean.
- **Review remediation (round 2, PR #256, review 6499816789, reviewer model `github-copilot/openai/gpt-6.1-sol`):** all seven non-blocking findings addressed. OpenAI keepalive and queue events now carry a full `chat.completion.chunk` (or `text_completion`) envelope, with `choices: []` on queue events so SDK-style parsers accept them; keepalive events continue after slot grant through model setup/upstream connect until the first real upstream line (relay Phase 2); late-error branches (HTTPException, `_GuardianRequestCancelled`, plain Response, generic Exception) are covered by tests; the ticket's slow-upstream instrument was added at both route level and against the real `iter_sse_lines_with_watchdog` and passes (each event reaches the client before the next is read/produced); timing thresholds were widened with CI headroom; the plain-Response end reason now receives the message so a late `client_disconnected` logs `client_disconnect`; and the `X-Queue-Wait-Ms` docs now state that a queued early SSE response carries `X-Request-Id` only. Tests: `tests/unit/test_queue_visibility.py` 22 passed; full suite `4598 passed, 20 deselected`; `ruff check .` clean.
- **Review remediation (round 3, PR #256, review 6499976411, reviewer model `github-copilot/openai/gpt-6.1-sol`):** both non-blocking findings addressed. The `/v1/responses` queued keepalive is now a valid Responses stream event (`event: response.in_progress` with an incrementing `sequence_number` and a minimal in-progress `response` object: `id`, `object: "response"`, `created_at`, `status: "in_progress"`, `model`, `output: []`, `error: null`, `usage: null`), and the queue-state event is suppressed on `/v1/responses` (strict Responses parsers reject unknown event types; position/reason stay available via `/v1/queue/status`), with tests pinning both the builder and a real-route Responses stream. Ollama was **not** wired into the early-open path: its streaming protocol is NDJSON rather than SSE and lives in two separate `app/local_inference/ollama.py` handlers, so it is not a small extension of the SSE relay; docs now state that Ollama `/api/chat` and `/api/generate` streaming requests still block until a slot is granted. Tests: `tests/unit/test_queue_visibility.py` 24 passed; full suite `4600 passed, 20 deselected`; `ruff check .` clean.
- **Review remediation (round 4, PR #256, review 6500121761, reviewer model `github-copilot/openai/gpt-6.1-sol`):** blocking capacity leak fixed. The relay now retains the inner `OwnedStreamingResponse` and, on every exit where it was obtained from the continuation but not relayed, runs its own close path (`_close_body(status)`: body-iterator close + `_release_stream_ownership`, which releases the engine slot, finalizes the queue entry, finishes the live row and closes upstream resources). Reproduced first: three regression tests failed pre-fix with `queue.active_count == 1` after closing the early response — at a Phase-1 queue-event yield, at a Phase-2 keepalive yield while the continuation completed, and with the body never started (`_close_body(499)`). Also: `/v1/responses` late failures now emit a valid Responses `event: error` (`type`, `code`, `message`, `param`, `sequence_number` continuing the stream's monotonic sequence numbers) instead of the generic OpenAI `data: {"error": ...}` shape, pinned by builder and route-level queue-timeout tests; and the `keepalives_pre_counted` callable/`int()` conversion in `iter_sse_lines_with_watchdog` now sits inside a diagnostics try/except (a raising counter falls back to the iterator's own count and never breaks the shared cloud/Ollama stream). Tests: `tests/unit/test_queue_visibility.py` 30 passed; full suite `4606 passed, 20 deselected`; `ruff check .` clean.
- **Review remediation (round 5, PR #256, review 6500253581, reviewer model `github-copilot/openai/gpt-6.1-sol`):** both non-blocking findings addressed. Mid-generation silence: `iter_sse_lines_with_watchdog` now takes an optional `keepalive_path` (and Responses `sequence_number` callback); after the first real upstream line, each silent heartbeat emits the protocol-shaped event — a full empty OpenAI chunk, Anthropic `event: ping`, or Responses `event: response.in_progress` continuing the sink's sequence numbers — with the SSE comment retained alongside on OpenAI/Responses for intermediaries, while a flowing upstream gets no injected keepalives. The local `/v1/*` route passes its path plus queued keepalive/queue-event counters; the queued relay's pre-first-upstream keepalive window remains separate and unchanged. Early-close summary: `stream_passthrough` explicitly closes its inner watchdog iterator in `finally`, the iterator reports its summary through an `on_summary_logged` callback on the queue sink, and the relay logs its own summary (with `end_reason`, `keepalives_emitted`, `queue_events_emitted`) whenever the relayed inner stream never logged — so a pre-first-chunk close always emits exactly one `stream closed` record. Tests: `tests/unit/test_queue_visibility.py` 35 passed (mid-stream OpenAI/Responses/Anthropic keepalives, flowing-upstream no-injection, pre-first-chunk summary); full suite `4611 passed, 20 deselected`; `ruff check .` clean. Scope note: the event-shaped silence keepalive is wired for the local `/v1/*` streaming routes; the shared iterator keeps comment-only behavior for cloud/Ollama callers that do not pass `keepalive_path`.
- **Review remediation (round 6, PR #256, review 6500453574, reviewer model `github-copilot/openai/gpt-6.1-sol`):** both non-blocking findings addressed. Responses numbering/shape: investigated and confirmed local llama.cpp Responses upstream (and Guardian's bridge) deliberately omits `sequence_number`, while a cloud OpenAI Responses upstream numbers from 0. Chosen fix: the local `/v1/responses` route now owns one monotonic `sequence_number` counter that continues the queued-phase sink counter and rewrites every Responses `data:` event's `sequence_number` (injected and upstream, adding it when the upstream omits it), so neither an unnumbered local upstream nor a 0-numbered upstream can produce duplicate/restarting numbers; trade-off: upstream Responses data lines are reserialized to carry the assigned number. Injected `response.in_progress` (and the local bridge skeleton `_stream_skeleton_response`) now carry the full strict-schema field set — `metadata`, `temperature`, `tools`, `parallel_tool_calls`, `text`, `tool_choice`, `top_p`, `truncation`, `background`, `top_logprobs`, `completed_at`, `incomplete_details`, etc. Tests pin the full object shape, the monotonic numbering across injected + upstream events, and a 0-numbered upstream renumbered after injected queued keepalives. Vacuous `assert caplog.records is not None` assertions were replaced with single-summary assertions (`end_reason=client_disconnect`, `queue_events_emitted=1`, `keepalives_emitted`) in all three early-exit tests. Tests: `tests/unit/test_queue_visibility.py` 36 passed; full suite `4612 passed, 20 deselected`; `ruff check .` clean.
- **Review remediation (round 7, PR #256, review 6500560139, reviewer model `github-copilot/openai/gpt-6.1-sol`):** both non-blocking findings addressed. Slot leak on cancel during cleanup: `_serve_local_inference`'s finally now shields the `_stop_background_task` await, catches `CancelledError`, completes the release bookkeeping on every path, lets an already-built streaming response be returned to its owner/relay close path (which releases slot/queue/live/resources), and re-raises cancellation for non-streaming/unwinding paths; `_dispatch_local_inference`'s cancel-except also closes any Response returned from a cancelled continuation. Regression test patches `_stop_background_task` to block on the first call, cancels the continuation from the relay `_abort` while it sits in that finally, and asserts the slot (`model_manager.active_requests`), queue entry, and summary are finalized. Responses keepalive identity/order: the first queued Responses keepalive is now a `response.created` event (then `response.in_progress`); the local route rewrites every emitted Responses event's `response.id` (and embedded `item_id`s) to the stream's canonical `resp_<request_id>`, records the upstream id when dropping the duplicate upstream `response.created` (which is consumed for capture but not forwarded), and keeps the monotonic sequence space gap-free (dropped created allocates no sequence number). Tests pin created-before-in_progress, one created event, canonical ids on response/items, no upstream id leakage, monotonic numbering, and a 0-numbered upstream renumbered after injected events. Tests: `tests/unit/test_queue_visibility.py` 37 passed; full suite `4613 passed, 20 deselected`; `ruff check .` clean.
- **Review remediation (round 8, PR #256, review 6500693239, reviewer model `github-copilot/openai/gpt-6.1-sol`):** all three non-blocking findings addressed. Output item ids: the Responses id rewriter now walks the whole event payload recursively and rewrites every `id`, `item_id`, `call_id` and `response_id` value that embeds a known upstream response id — including `response.completed.response.output[*].id` and nested function-call ids; the regression test uses a populated `output` array (`message` + `function_call`) with embedded upstream ids and asserts client-visible ids agree with no upstream id leakage. Orphan created event line: when the queued phase already emitted `response.created`, both the upstream SSE `event: response.created` line and its duplicate `data:` line are suppressed together (test asserts no event frame lacks data and exactly one created event). Cleanup error: a failing `_stop_background_task` is now logged (`Local inference cleanup failed for request …`) and never re-raised over an already-built response — the pending return still delivers the streaming response to the relay close path, and non-stream release bookkeeping already ran; regression test raises from the first `_stop_background_task` call and asserts slot/queue release and one summary. Tests: `tests/unit/test_queue_visibility.py` 38 passed; full suite `4614 passed, 20 deselected`; `ruff check .` clean.
- **Review remediation (round 9, PR #256, review 6500785777, reviewer model `github-copilot/openai/gpt-6.1-sol`):** blocking keepalive starvation fixed in `InferenceQueue.wait_for_turn`. The wait now remembers the monotonic time of the last emitted queue state/keepalive event (updated on both), derives the wait timeout from `heartbeat_s - elapsed` rather than restarting from a fresh `heartbeat_s` on every `_signal_change()` wake-up, emits a keepalive before waiting when the deadline already passed, and also emits after a wake-up when the deadline passed during the wait. Regression test: request A waits behind a long generation while another client's submit/cancel churn wakes the wait every 0.04 s (`heartbeat_interval_s=0.15`, no position/reason change, so no queue-state events) → A still receives ≥3 keepalives with max gap <0.4 s. Tests: `tests/unit/test_queue_visibility.py` 39 passed; full suite `4615 passed, 20 deselected`; `ruff check .` clean.
- **Review remediation (round 10, PR #256, review 6500969030, reviewer model `github-copilot/openai/gpt-6.1-sol`):** non-blocking empty-choices `IndexError` fixed. OpenAI queue events now carry one empty choice — `[{"index": 0, "delta": {}, "finish_reason": null}]` on chat/completions and `[{"text": "", "index": 0, "finish_reason": null}]` on completions — the same `choices[0]` shape as keepalives, with the queue fields still present so the event remains identifiable; an SDK loop doing `chunk.choices[0].delta.content` no longer raises on the queue event. Anthropic keeps the bare typed queue payload (no `choices` indexing) and Responses still suppresses the queue event, so both are safe. Tests updated to pin the single-choice envelope and to identify keepalives by `QUEUE_EVENT_MARKER` exclusion rather than by choice shape; docs updated (`choices: []` examples/text replaced). Tests: `tests/unit/test_queue_visibility.py` 39 passed; full suite `4615 passed, 20 deselected`; `ruff check .` clean.
- **Not verified:** no live engine, no restart, no deploy; Ollama `/api/chat` and `/api/generate` streaming queue waits still use the old blocking path (out of this change's scope, same queue helper applies there as a follow-up).

## 2026-12-25 — Copilot bridge drops unsupported sampling params on GPT reasoning Responses routes (#257)

- **Owner:** DSH subagent `copilot-temperature-257` (implementing model `deepseek-v4.1-flash-1214`), branch `copilot-temperature-257` in `.agents/worktrees/copilot-temperature-257` from `26eb41c`.
- **Measured defect (repro, first seen 2026-12-24 22:23Z from the gamedev Sol task; live again 2026-12-25 06:04Z):** `POST http://127.0.0.1:4142/v1/chat/completions` with `{"model":"openai/gpt-6.1-sol","messages":[{"role":"user","content":"hi"}],"temperature":0,"max_tokens":5}` returned `400` `unsupported_parameter` with `param: "temperature"`; same for `openai/gpt-6-astra`. The same body without `temperature` passed validation and reached the upstream (`402` quota_exceeded while the account's monthly Copilot quota is exhausted until 2027-01-01 00:00 UTC).
- **Cause:** the bridge calls `LitellmOperations._responses_completion`, which builds the `aresponses` request with LiteLLM's `transform_request`. `OpenAIResponsesAPIConfig.map_openai_params` raises `UnsupportedParamsError` for GPT-5/GPT-6 reasoning-series names when `temperature != 1` while reasoning is active (and for `top_p` unless reasoning effort resolves to `none`); with `drop_params=True` it pops them instead. The bridge never passed `drop_params`, and the custom transport's `parameters` whitelist (`api_base`, `api_key`, `timeout`, `num_retries`, `max_retries`, `fallbacks`) would have swallowed it into `options`, where it never reaches `aresponses`'s `kwargs.get("drop_params")`.
- **Fix shape:** `drop_params` is added to the `parameters`/litellm_params tuple in `_responses_completion` (LiteLLM merges litellm_params into the request via `**sanitized_litellm_params`); `chat()` passes `drop_params=True` only for catalog models with `protocol == "responses"`. Chat- and messages-protocol routes keep the strict named-parameter `400`; unknown top-level fields and embeddings are untouched. `docs/COPILOT_BRIDGE.md` "Errors and request options" now states the Responses-wire exception explicitly.
- **Tests:** `tests/unit/test_copilot_bridge.py` +3 (Responses model `temperature=0` carries `drop_params=True`, non-stream and stream; chat and messages routes do not carry it; existing named-parameter tests unchanged), `tests/unit/test_copilot_transport.py` +2 (a fake LiteLLM boundary shows `drop_params` in `litellm_params` and `aresponses` kwargs, and absent when not requested). Focused copilot suites passed; full suite and `ruff check` results recorded in the PR. Mutation check: dropping `drop_params` from the bridge call turns the new Responses tests red.
- **Not verified:** no live bridge call and no restart/deploy of `guardian-copilot-bridge.service` (separate unit, operator-gated); the account's Copilot quota is exhausted until 2027-01-01, so upstream acceptance of a stripped request is unobserved. `litellm` is not installed in the gateway venv, so the transport test pins the request shape against a minimal fake of the transform/aresponses boundary; the actual `map_openai_params` drop logic was read in the installed LiteLLM 1.103.2 (`/home/flip/.venvs/copilot-bridge`), not executed here.
