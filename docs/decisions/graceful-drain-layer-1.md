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
   `503 shutting_down` when the body has not started). Anything the queue does
   not cover is ended **by the gate**, not by a bare task cancel: the middleware
   stops the request's own work and, when no response had started, answers
   `503 shutting_down` + `Retry-After` itself. That distinction is load-bearing —
   uvicorn's `run_asgi` catches `BaseException` (which includes
   `asyncio.CancelledError`) and answers a **generic 500** when the response had
   not started, so cancelling from the drain would hand the client exactly the
   wrong error. An SSE stream that already began cannot be paused or re-statused:
   it is cut and **logged distinctly** (`✂️ … cutting SSE response`), so an
   operator can tell a cut stream from a finished one. The request path itself is
   sanitized with `app.log_safety.clean_log_value` before it reaches a log line —
   it is percent-decoded request data and can carry CR/LF.
5. **Capture stops last.** `app/proxy/lifespan.py` now awaits the drain before
   `capture_controller.stop_writer()`, so the last WAL record is written before
   the process leaves. (uvicorn already ran the lifespan shutdown after its
   connection drain; the ordering is now explicit in code and pinned by a test
   instead of being implied by uvicorn's task bookkeeping.)

## 3. What layer 1 deliberately does not do

* **No signal handler of our own, and no writing of uvicorn's flags.** uvicorn
  owns SIGTERM/SIGINT; the process still exits by signal, exactly as
  `scripts/smoke_boot.py` and the operator's muscle memory expect. `app/main.py`
  only *observes* `Server.should_exit` (50 ms poll) and starts the drain from
  there. It deliberately does **not** set `should_exit` on the other listener to
  "help" them stop together: uvicorn's `handle_exit` reads "already exiting and
  the signal is SIGINT" as the operator's *second* Ctrl-C and sets `force_exit`,
  and `Server.shutdown()` then skips `lifespan.shutdown()` — i.e. no capture WAL
  flush and no pid-file cleanup on every Ctrl-C. Pre-arming the second listener
  turns uvicorn's own restore-and-re-raise into exactly that second delivery.
  The second listener still stops, the way it always did.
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
  well-formed answer; only a body already on the wire can only be cut. Requests
  with no queue entry at all (cloud forwards, speech hops) get the same `503`
  from the gate.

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
| either listener may notice the stop, and neither is pre-armed (both orders) | `test_watcher_starts_the_drain_without_pre_arming_either_listener[proxy]`, `[…ui]`, `test_pre_arming_a_uvicorn_listener_would_force_exit_on_its_re_raised_sigint` |
| a terminated request answers `503`, not uvicorn's generic `500` | `test_terminated_request_without_a_queue_entry_gets_503` |
| a body already streaming is cut, never re-statused | `test_stream_that_already_started_is_cut_not_re_statused` |
| the request path cannot forge a log line | `test_drain_refusal_log_escapes_line_breaks_in_the_path`, `test_termination_log_escapes_line_breaks_in_the_path` |
| an overflowing config value falls back instead of blocking startup | `test_huge_integer_shutdown_values_fall_back_instead_of_blocking_startup` |
| a cancelled request's own cleanup finishes before the drain may close | `test_outer_cancellation_waits_for_the_request_cleanup_before_untracking`, `test_force_cancel_still_waits_for_the_cleanup_to_finish` |
| the last phase costs one deadline, not one per straggler | `test_force_cancel_uses_one_grace_for_all_stragglers` |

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

## 7. Review remediation (rounds 2, 3 and 4)

All four were reproduced before fixing, and each fix has a regression test plus a
mutation check (fix removed → red → restored byte-identical → green).

1. **Signal coordination (`app/main.py`).** The watcher used to set
   `should_exit` on *both* listeners. On SIGINT that is a regression: uvicorn's
   re-raised signal then hits a listener that is already exiting, `handle_exit`
   reads it as a second Ctrl-C, sets `force_exit`, and `Server.shutdown()` skips
   `lifespan.shutdown()` — losing the capture WAL flush and the pid cleanup. The
   watcher now only observes. Mutation (pre-arm restored): both parametrised
   watcher tests red.
2. **Cancellation response (`app/proxy/drain.py`).** A tracked request with no
   queue entry was ended with a bare `task.cancel()`; uvicorn's `run_asgi` turns
   that into a generic **500** when no response had started. The gate now ends
   such a request itself and answers `503 shutting_down` + `Retry-After`; a body
   already on the wire is still cut. Mutation (bare cancel restored): the 503
   test and the mid-stream test red.
3. **Log injection (`app/proxy/drain.py`).** `scope["path"]` is percent-decoded
   by the ASGI server, so `%0d%0a` in a URL reaches the log as real CR/LF and can
   forge a record while the gate is reachable — unauthenticated. Path and method
   now pass `app.log_safety.clean_log_value` before they are logged or stored;
   the exemption match still uses the raw value. Mutation (raw path restored):
   both log-injection tests red.
4. **Numeric overflow (`app/config_loader.py`).** A ~400-digit YAML integer
   raises `OverflowError` from `float()`, which the loader did not catch; because
   `app/proxy/server.py` builds the coordinator eagerly, that blocked startup
   instead of taking the documented bounded default. `OverflowError` is now
   caught with the other unusable-value cases and `math.isfinite` replaced the
   hand-rolled non-finite check. Mutation (OverflowError removed): the huge-int
   test red.

5. **Detached cleanup (`app/proxy/drain.py`, round 3).** Cancelling the gate's
   child task and returning without awaiting it left the downstream app's async
   `finally` blocks (capture dispatch, upstream close, queue bookkeeping) running
   *detached* while the middleware untracked the request — so the drain could
   report "nothing left" and stop the capture WAL underneath that cleanup. That
   is the same window this feature exists to close, in the cancellation
   direction. The child is now cancelled and awaited on **every** exit path, and
   the last-resort force-cancel in `_terminate` likewise waits one bounded grace
   period for the cancellation to unwind before it abandons a task. Because the
   coordinator now has up to three bounded wait phases, uvicorn's backstop
   `timeout_graceful_shutdown` is `drain_timeout_seconds + 3 x grace + 5 s`
   (36 s with the shipped values, still far below the 90 s `TimeoutStopSec`).
   Mutation (await removed): the outer-cancellation test red; mutation (bounded
   wait removed from the force-cancel): the force-cancel cleanup test red.

6. **Serial grace (`app/proxy/drain.py`, round 4).** The last-resort phase
   cancelled and awaited stragglers **one at a time, each with a fresh grace
   period**, so the phase took `N × 2 s` instead of one grace — a bounded stop
   that grows with the number of stragglers is not bounded, and the lifespan
   waiting on the coordinator could push the capture shutdown past the stop
   budget (slow stop → SIGKILL → no log line: the failure this drain removes).
   The batch is now cancelled first and awaited **once with a single deadline**.
   Measured with four stragglers (0.5 s cleanup each): **1.02 s** with the fix
   versus **2.53 s** serial. The uvicorn backstop was re-derived rather than
   copied: the coordinator's worst case is the window plus exactly three
   N-independent wait phases, so `drain_timeout_seconds + 3 × grace + 5 s`
   (36 s shipped) is correct — it was the *per-task* wait that could exceed it,
   and that is what this fix removes. The capture writer's own stop (≤10 s) runs
   after that wait inside the lifespan shutdown, keeping the whole stop around
   46 s worst case, well under the 90 s `TimeoutStopSec`.

