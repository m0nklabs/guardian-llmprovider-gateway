# Graceful drain, layer 1 — hold admitted work through a restart

| Field | Value |
| --- | --- |
| **Status** | Accepted, layer 1 implemented (PR: feat/graceful-drain) |
| **Decided** | 2026-12-01 |
| **Supersedes** | none |
| **Superseded by** | none |
| **Operator decision** | A Guardian restart must not drop work it already admitted: shed what never started with `503` + `Retry-After`, finish what did, and bound the wait with a configurable window. Layers 2 (systemd socket activation) and 3 (nginx `503` on the plain-HTTP upstream path) are **out of scope** here. |
| **Code** | `app/proxy/drain.py`, `app/proxy/queue.py`, `app/proxy/admission.py`, `app/gateway/queue_helpers.py`, `app/proxy/lifespan.py`, `app/main.py` |
| **Config** | [`CONFIG_SCHEMA.md` §14](../CONFIG_SCHEMA.md) — `shutdown.drain_timeout_seconds` (25 s), `shutdown.retry_after_seconds` (5 s) |

## 1. Context — what a restart used to cost

A restart drops in-flight and queued work. The client library DSH retries model
requests on `TRANSPORT`, `SERVER` and `STREAM_CLOSED` (verified in
`@deepseek-ai/dsh-llm-retry` and `dsh-llm/lib/types/error.js`), so the request
usually *succeeds* on the second attempt — but:

* **every retry is another billed generation.** On a cloud model the retried
  prompt is billed again from scratch;
* **a mid-stream retry throws away every token already generated** by the killed
  stream. The user pays twice and waits twice;
* and the client cannot tell "dying process, wait 3 s and retry" from "broken
  route, retry with backoff", so it guesses.

Holding the work and finishing it is strictly cheaper than failing it and letting
the client pay for a retry.

What actually happened on SIGTERM, measured on a throwaway instance
(`scripts/smoke_boot.py` recipe, 2026-12-01) before this change:

1. `uvicorn` owns the signal. Its handler only flips `Server.should_exit`; the
   two servers `app/main.py` runs (proxy + dashboard) hand the signal to each
   other through `capture_signals`' restore-and-re-raise. The log shows two
   `Shutting down` blocks and the process exits **by signal** (`rc=-15`) — the
   `scripts/smoke_boot.py` contract.
2. `timeout_graceful_shutdown` was **unset**, so uvicorn waited for connections
   forever. The queue made it worse: when the running request finished, the
   *next queued* request acquired the slot and started **new backend work** on a
   process that was already shutting down. With `queue.max_concurrent: 1` and a
   deep queue the stop takes queue-length × generation-time, bounded only by
   `queue.queue_timeout_seconds` (1800 s).
3. The systemd unit (`deploy/systemd/guardian-llmprovider-gateway.service`) sets
   no `TimeoutStopSec`, so **systemd SIGKILLs the process 90 s after SIGTERM**.
   A long queue therefore ended in SIGKILL: in-flight generation cut with no log
   line, capture records not flushed, clients left with a dropped connection —
   exactly the case DSH retries and pays for.

## 2. What layer 1 does

On a stop request, in this order:

1. **Stop accepting new work.** `DrainGateMiddleware` (pure ASGI, installed on
   the proxy surface inside CORS and outside the router) answers every new
   request with `503 shutting_down` + `Retry-After`; the inference queue also
   refuses submissions (`QueueDraining`), so no path can sneak a request in
   while the listeners are closing. `/healthz` and `/metrics` stay exempt —
   refusing a liveness probe would turn "restarting" into "down" for the
   monitor.
2. **Shed queued-but-not-started work.** A request waiting for a slot has
   produced nothing, so failing it costs the client nothing: it is cancelled
   with reason `shutdown` and answered `503 shutting_down` + `Retry-After`,
   **before** it can acquire a slot. This is the cheap half of the win — with
   the queue empty, a restart is almost free.
3. **Let admitted in-flight work finish** within `shutdown.drain_timeout_seconds`
   (25 s). A non-streaming response is held until its last byte is delivered with
   its original status.
4. **Terminate what is still running at the window's edge**, one log line per
   request. Queue-backed work is cancelled through the queue first (its cancel
   event makes the SSE iterator and every `await_or_cancel_request` watcher
   unwind, so the response path still writes its own capture record and answers
   `503 shutting_down` when the body has not started); anything that ignores that
   is force-cancelled. An SSE stream that already began cannot be paused, so it
   is **logged distinctly** (`✂️ … cutting SSE response`) — an operator can tell
   a cut stream from a finished one.
5. **Capture stops last.** `app/proxy/lifespan.py` now awaits the drain before
   `capture_controller.stop_writer()`, so the last WAL record is written before
   the process leaves. (uvicorn already ran the lifespan shutdown after its
   connection drain; the ordering is now explicit in code and pinned by a test
   instead of being implied by uvicorn's task bookkeeping.)

## 3. What layer 1 deliberately does not do

* **No signal handler of our own.** `uvicorn.Server` owns SIGTERM/SIGINT; the
  process still exits by signal, exactly as `scripts/smoke_boot.py` and the
  operator's muscle memory expect. `app/main.py` polls `Server.should_exit`
  every 50 ms and starts the drain from there — no handler ordering to fight, and
  the trigger is observable (and testable) without signalling the test process.
* **No listener survival.** When the process exits the socket closes; a client
  that connects during the gap is refused by the kernel. Layer 2 (systemd socket
  activation) is what makes the listener outlive the restart; layer 3 (nginx
  `503 Retry-After` on the plain-HTTP upstream path) covers clients that arrive
  through nginx. Neither is implemented here.
* **No queue persistence**, no "resume where the last process left off", and no
  change to `queue.max_concurrent`.
* **No nginx or systemd unit change** of any kind.

## 4. Measurements (2026-12-01, throwaway instances)

### 4.1 Cold start — how long the gap actually is

`scripts/smoke_boot.py` recipe unchanged (temp root, free ports,
`GUARDIAN_STARTUP_ADOPT_ONLY=1`, `services_to_stop` blanked, no production port),
six boots. Time from `Popen` to the proxy port answering:

| Run | TCP accept | HTTP 200 on `/healthz` |
| --- | --- | --- |
| 1 | 2.140 s | 2.149 s |
| 2 | 1.487 s | 1.504 s |
| 3 | 1.487 s | 1.507 s |
| 4 | 1.505 s | 1.509 s |
| 5 | 1.524 s | 1.533 s |
| 6 | 1.596 s | 1.607 s |

**min 1.504 s / median 1.521 s / max 2.149 s** (HTTP-ready). SIGTERM→exit on an
idle instance: 0.415–0.523 s. So the restart gap a client experiences is **under
2.7 s worst case**, which is what `shutdown.retry_after_seconds: 5` is sized
from. That number is also the floor for the layer-2 hold window.

### 4.2 The drain itself — slow in-flight request + queued request

Throwaway instance, fake backend on a free loopback port (`slow-3` answers after
3 s), `queue.max_concurrent: 1`. One request in flight, one queued behind it,
SIGTERM ~1.4 s into the first:

```
🛑 shutdown drain started (server should_exit): 2 in-flight request(s) get 25.0s to finish; 1 queued request(s) shed with 503 + Retry-After 5s
🚧 [2015db12] Shed from the queue for shutdown (client: drain-demo, waited 0.8s)
🚧 request refused during shutdown drain (reason=shutdown); the process is restarting — retry after 5s
✅ shutdown drain finished (server should_exit): 2 request(s) unwound inside the window, 0 terminated at the edge, 0 force-cancelled, 1 shed while queued
INFO:Guardian.Capture.WAL:Capture WAL writer stopped (files_written=1, bytes_written=740, write_failures=0)
```

* in-flight request: **HTTP 200**, full body (401-char completion), 3.03 s — it
  finished inside the window and the status was intact;
* queued request: **HTTP 503**, `Retry-After: <5>`,
  `{"error": "shutting_down", "reason": "shutdown"}`, in 0.84 s, and the fake
  backend logged exactly **one** call — the shed request never reached it;
* the drain finished **before** the capture writer stopped, and the WAL file
  contained the record (`request_cancelled`, the shed request) — no record was
  lost on the way out.

### 4.3 The window's edge — a plain request and an SSE stream

`shutdown.drain_timeout_seconds: 1`, a 6 s request and (separately) a 6 s SSE
stream, SIGTERM 1.5 s in:

```
🛑 shutdown drain started (server should_exit): 1 in-flight request(s) get 1.0s to finish; 0 queued request(s) shed with 503 + Retry-After 5s
INFO:Queue:🛑 [646c6615] Cancellation requested while running (drain_timeout)
✂️ drain window of 1s expired mid-stream — cutting SSE response (request=646c6615, path=/v1/chat/completions, streamed for 2.5s)
✅ shutdown drain finished (server should_exit): 0 request(s) unwound inside the window, 1 terminated at the edge, 0 force-cancelled, 0 shed while queued
```

* the SSE client had already received 5 chunks (status 200) and observed the
  stream close **without** `[DONE]` — a cut stream, logged as such;
* the same shape on a *plain* request ends differently and better: the body had
  not started, so the client received `HTTP 503`, `Retry-After: 5` and
  `{"error": "shutting_down", "reason": "drain_timeout", "request_id": ...}` in
  2.51 s. Work that never started, or is cut before the first byte, still gets a
  well-formed answer; only a body already on the wire can only be cut.

## 5. Tests

`tests/unit/test_graceful_drain.py` (16 tests, fakes for the backend, tmp paths
only, no socket opened):

| Requirement | Test |
| --- | --- |
| an in-flight request finishes, status + body intact | `test_in_flight_request_finishes_with_status_intact`, `test_drain_lets_a_queue_backed_request_complete` |
| queued request → `503` + `Retry-After`, never reaches a backend | `test_queued_request_is_shed_with_503_and_retry_after`, `test_queue_refuses_submissions_once_draining`, `test_waiting_entry_never_acquires_a_slot_after_drain`, `test_gate_refuses_new_requests_but_keeps_liveness` |
| the window is honoured, per-request termination, cut stream logged distinctly | `test_request_exceeding_the_window_is_terminated_and_logged`, `test_stream_cut_at_the_window_is_logged_distinctly`, `test_termination_goes_through_the_queue_first`, `test_terminated_queue_request_is_named_once_with_its_stream_state` |
| capture `stop()` runs before exit | `test_capture_writer_stops_after_the_drain_closes` |
| normal operation unaffected | `test_normal_request_is_unaffected_by_the_coordinator`, `test_normal_queue_delivery_is_unaffected`, `test_streaming_response_is_tracked_as_streaming` |
| idempotence and the no-drain path | `test_begin_is_idempotent`, `test_wait_closed_is_immediate_when_no_drain_ran` |

`scripts/smoke_boot.py` still passes (its `BACKEND_CONTACT_MARKERS` do not match
any new log line; the graceful-shutdown marker is still written), and its
endpoint-matrix guard was re-pinned after the line numbers moved.

Mutation check: removing the drain (dropping the queue shed and the window in
`ShutdownCoordinator.begin`) turns the queue-shed and window tests red; see the
pull request for the recorded output.

## 6. Known limits / could not verify

* **No live production restart was performed** (out of scope by instruction).
  Every number above comes from a throwaway instance beside production.
* **Multi-worker deployments are not modelled**: the coordinator is
  single-process state (like every G1-03 counter).
* **A cloud stream longer than the window is cut.** That is the trade-off, not a
  bug; the log line names it.
* **`Retry-After` is advisory**: a client that retries immediately lands in the
  kernel gap (closed socket) until layer 2 lands. It gets a `TRANSPORT` retry, not
  a hang.
* uvicorn's own `timeout_graceful_shutdown` remains as a backstop
  (`drain_timeout_seconds + 2 s grace + 5 s`); if *it* fires, its line
  (`Cancel N running task(s), timeout graceful shutdown exceeded`) names a count
  rather than a request.