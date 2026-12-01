"""Bounded graceful shutdown (drain) for Guardian's inference surface.

Why this exists
---------------

A Guardian restart used to drop in-flight and queued work.  DSH retries a model
request on ``TRANSPORT``/``SERVER``/``STREAM_CLOSED``, but **every retry is
another billed generation**, and a retry of a stream that died mid-flight throws
away every token already generated.  Holding the work and finishing it is
strictly cheaper than failing it and letting the client pay twice.

What a drain does, in the order it matters
-----------------------------------------

1. **Stop accepting new work.**  :class:`DrainGateMiddleware` answers every new
   request with the typed ``503 shutting_down`` + ``Retry-After`` before the
   router sees it, and the inference queue refuses submissions
   (:class:`app.proxy.queue.QueueDraining`) so no path can sneak a request into
   the queue while the listeners are closing.
2. **Shed queued-but-not-started work.**  A request waiting in the admission
   queue has produced nothing, so failing it costs the client nothing at all —
   and ``Retry-After`` tells the client exactly how long to wait instead of
   guessing.  This is the cheap half of the win: with the queue empty, a restart
   is almost free.
3. **Let already-admitted in-flight work finish** within a bounded window
   (``shutdown.drain_timeout_seconds``).  A non-streaming response is held until
   its last byte; an SSE stream keeps streaming.
4. **Terminate what is still running when the window expires**, logging one line
   per request, and distinguishing a cut stream from a finished one.  Ordered
   work is cancelled through the queue first (so the response path still records
   its own capture event), and hard-cancelled as a last resort.

An SSE stream that has already begun cannot be paused: its only options are
"finish" or "break".  The drain prefers finishing; when the window expires
mid-stream the log says so explicitly (``drain window expired — cutting``).

Where the trigger comes from (and what it deliberately is not)
-------------------------------------------------------------

Guardian does **not** install its own SIGTERM handler.  ``uvicorn.Server`` owns
the signal: its handler sets ``Server.should_exit``, and the two uvicorn servers
``app/main.py`` runs (proxy + dashboard) hand the signal to each other through
``capture_signals``' restore-and-re-raise.  Re-registering the signal here would
mean fighting that chain for a gain of milliseconds.  Instead
``app/main.py`` polls ``should_exit`` every 50 ms and calls :meth:`begin`, which
is why the drain is observable from a plain ``Server.should_exit = True`` too —
that is also what makes it testable without sending a signal to the test
process.

Single process, deliberately.  The coordinator lives in this process' memory
like every other G1-03 counter; a restart starts from a clean ``idle`` state.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from app.log_safety import clean_log_value

logger = logging.getLogger("Guardian")

# ── Shipped defaults (mirrored by ``config/global.settings.yaml``) ─────
#
# drain_timeout_seconds: 25 s.  The measured cold start of a throwaway
# instance is 1.50 s min / 1.52 s median / 2.15 s max (smoke-boot harness, six
# boots, 2026-12-01), so holding work for 25 s costs a restart far more than the
# cold start itself — the number is sized by *what is worth holding*: the peak
# local generation in docs/G0_BASELINE.md is ~7 s, so 25 s covers a normal local
# request with ~3.5x margin, while the whole stop still fits inside the 90 s
# systemd ``TimeoutStopSec`` default (25 s window + 2 s grace + the WAL writer's
# own 10 s stop budget << 90 s).  A cloud stream longer than that is cut and
# logged; that is the deliberate trade-off, not an oversight.
DEFAULT_DRAIN_TIMEOUT_S = 25.0

# Ceiling: the window plus the termination grace plus the capture writer's stop
# budget must stay clear of systemd's 90 s ``TimeoutStopSec`` — a drain that
# outlives it turns a graceful stop into SIGKILL, which loses the very WAL tail
# this feature exists to protect.
MAX_DRAIN_TIMEOUT_S = 60.0

# retry_after_seconds: 5.  Ready-again latency after a SIGTERM is
# SIGTERM->exit (0.42-0.52 s measured) + cold start (1.50-2.15 s measured), i.e.
# under 2.7 s worst case; 5 s leaves the client a listener that is already
# serving instead of one that is still binding.
DEFAULT_RETRY_AFTER_S = 5.0

#: A terminated request gets this long to unwind on its own (the queue's cancel
#: event is honoured by the SSE iterator and by every in-flight await) before its
#: task is cancelled outright.  Not a config value: it is the difference between
#: "let capture finish its record" and "stop now", and both halves are internal.
TERMINATION_GRACE_S = 2.0

#: Poll interval of the in-flight window.  The drain is a shutdown path measured
#: in seconds, so polling is simpler than an event that must be re-created per
#: waiter, and 50 ms of latency costs nothing.
DRAIN_POLL_INTERVAL_S = 0.05

#: Cancel reason recorded on requests that were still *queued* when the drain
#: began (they never reached a backend, so they are shed, not interrupted).
DRAIN_QUEUED_REASON = "shutdown"

#: Cancel reason recorded on requests terminated because the window expired.
DRAIN_TERMINATED_REASON = "drain_timeout"

#: Reasons that mean "shutdown, retry later" rather than "your request was
#: cancelled" — the HTTP layer turns these into ``503`` + ``Retry-After``.
DRAIN_REASONS = frozenset({DRAIN_QUEUED_REASON, DRAIN_TERMINATED_REASON})

STATE_IDLE = "idle"
STATE_DRAINING = "draining"
STATE_CLOSED = "closed"

#: The gate's token for the request being served, so a helper deep inside the
#: request (the queue admission path) can bind its queue id to the tracked
#: request.  Set by :class:`DrainGateMiddleware`, read by
#: :meth:`ShutdownCoordinator.bind_queue_request_id`.
_CURRENT_TOKEN: ContextVar[int | None] = ContextVar("guardian_drain_token", default=None)

#: Endpoints that keep answering during a drain.  A liveness probe and the
#: metrics scrape are not inference work, and refusing them would turn "the
#: gateway is restarting" into "the gateway is down" for the monitor that is
#: supposed to see the difference.
DRAIN_EXEMPT_PATHS = frozenset({"/healthz", "/metrics"})


def draining_detail(
    *,
    retry_after_s: float,
    reason: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Body of the stable ``503 shutting_down`` (single source for both paths).

    ``reason`` names *why* the request was refused — ``shutdown`` for a request
    shed from the queue, ``drain_timeout`` for one terminated at the window's
    edge — and is absent on the middleware path (the request never started).
    """
    if reason == DRAIN_TERMINATED_REASON:
        message = (
            "Guardian is shutting down for a restart and the drain window "
            f"expired before this request finished; it was terminated. Retry "
            f"after {int(retry_after_s)}s."
        )
    else:
        message = (
            "Guardian is shutting down for a restart; this request was not "
            f"started. Retry after {int(retry_after_s)}s."
        )
    detail: dict[str, Any] = {
        "error": "shutting_down",
        "message": message,
        "retry_after_s": int(retry_after_s),
    }
    if reason is not None:
        detail["reason"] = reason
    if request_id is not None:
        detail["request_id"] = request_id
    return detail


@dataclass
class TrackedRequest:
    """One request that reached the app and has not returned yet."""

    token: int
    path: str
    started_at: float
    task: asyncio.Task | None = field(default=None, repr=False)
    streaming: bool = False
    #: The inference-queue request id, bound once the queue admitted the
    #: request (``bind_queue_request_id``).  Only used to name a terminated
    #: request in the log.
    queue_request_id: str | None = None
    #: Set by the drain when the window expired.  The gate watches it, cancels
    #: the request's own work and — when no response had started — answers
    #: ``503 shutting_down`` itself.  Cancelling the task from here instead would
    #: be turned into a generic 500 by uvicorn's ``run_asgi``.
    terminate_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)

    def snapshot(self, now: float) -> dict[str, Any]:
        return {
            "path": self.path,
            "elapsed_s": round(max(now - self.started_at, 0.0), 3),
            "streaming": self.streaming,
        }


class ShutdownCoordinator:
    """Tracks admitted work and bounds how long shutdown waits for it.

    ``begin()`` is idempotent and is the only entry point that changes state; it
    must be called from the event loop (it starts the window task).  Every other
    method is loop-affine too: the tracker is written by request tasks and read
    by the window task inside the same loop.
    """

    def __init__(
        self,
        *,
        drain_timeout_s: float | None = DEFAULT_DRAIN_TIMEOUT_S,
        retry_after_s: float = DEFAULT_RETRY_AFTER_S,
        terminate_grace_s: float = TERMINATION_GRACE_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.drain_timeout_s = float(
            DEFAULT_DRAIN_TIMEOUT_S if drain_timeout_s is None else drain_timeout_s
        )
        self.retry_after_s = float(retry_after_s)
        self.terminate_grace_s = float(terminate_grace_s)
        self._clock = clock
        self._state = STATE_IDLE
        self._reason = ""
        self._started_at: float | None = None
        self._queue = None
        self._requests: dict[int, TrackedRequest] = {}
        self._next_token = 1
        self._window_task: asyncio.Task | None = None
        self._closed: asyncio.Event | None = None
        self._shed_count = 0
        self._finished_count = 0
        self._terminated_count = 0
        self._force_cancelled_count = 0
        #: Set while the window's edge is being enforced: work that unwinds from
        #: here on was terminated by us, and counting it as "finished" would
        #: misreport the drain.
        self._in_termination = False

    # ── State ──────────────────────────────────────────────────────────

    @property
    def state(self) -> str:
        return self._state

    @property
    def draining(self) -> bool:
        """True from the moment a drain begins — whether or not it has closed."""
        return self._state != STATE_IDLE

    @property
    def closed(self) -> bool:
        return self._state == STATE_CLOSED

    @property
    def reason(self) -> str:
        return self._reason

    @property
    def deadline(self) -> float | None:
        if self._started_at is None:
            return None
        return self._started_at + self.drain_timeout_s

    def in_flight(self) -> list[dict[str, Any]]:
        now = self._clock()
        return [tracked.snapshot(now) for tracked in self._requests.values()]

    def tracked(self, token: int) -> TrackedRequest | None:
        """Return the tracked request for *token* (the gate keeps the handle)."""
        return self._requests.get(token)

    def live_work_count(self) -> int:
        """Tracked requests plus whatever the queue still reports as running.

        Both are needed: the middleware tracker covers every request that
        reached the app (cloud forwards, speech hops, dashboard calls), while the
        queue is the authority on GPU work.  Counting only the tracker would let
        a queue that was not wired to the gate hold the drain open forever.
        """
        queue_active = 0
        if self._queue is not None:
            try:
                queue_active = int(getattr(self._queue, "active_count", 0) or 0)
            except Exception:  # noqa: BLE001 — observability, never a gate
                queue_active = 0
        return len(self._requests) + queue_active

    def snapshot(self) -> dict[str, Any]:
        """Observability payload (dashboard / log line); never raises."""
        now = self._clock()
        deadline = self.deadline
        return {
            "state": self._state,
            "reason": self._reason,
            "drain_timeout_s": self.drain_timeout_s,
            "retry_after_s": self.retry_after_s,
            "in_flight": len(self._requests),
            "in_flight_streaming": sum(1 for t in self._requests.values() if t.streaming),
            "remaining_s": round(max(deadline - now, 0.0), 3) if deadline else None,
            "shed_queued": self._shed_count,
            "finished_in_window": self._finished_count,
            "terminated": self._terminated_count,
            "force_cancelled": self._force_cancelled_count,
        }

    def reset(self) -> None:
        """Return to ``idle`` (tests, and a coordinator re-created after reuse)."""
        self._state = STATE_IDLE
        self._reason = ""
        self._started_at = None
        self._requests.clear()
        self._window_task = None
        self._closed = None
        self._shed_count = 0
        self._finished_count = 0
        self._terminated_count = 0
        self._force_cancelled_count = 0
        self._in_termination = False

    # ── Wiring ─────────────────────────────────────────────────────────

    def attach_queue(self, queue: Any) -> None:
        """Attach the inference queue so queued work can be shed at drain time.

        Duck-typed on purpose: ``app/proxy/queue.py`` owns the queue, this module
        owns the policy, and neither imports the other (the queue only needs the
        reason strings it is handed).
        """
        self._queue = queue

    # ── Request tracking (driven by DrainGateMiddleware) ───────────────

    def track(self, *, path: str = "", task: asyncio.Task | None = None) -> int:
        """Register one admitted request; returns its token."""
        token = self._next_token
        self._next_token += 1
        self._requests[token] = TrackedRequest(
            token=token, path=path, started_at=self._clock(), task=task
        )
        return token

    def untrack(self, token: int) -> None:
        """Forget one request; a request that outlives the window is not counted twice."""
        tracked = self._requests.pop(token, None)
        if (
            tracked is not None
            and self._state == STATE_DRAINING
            and not self._in_termination
        ):
            # Finished inside the window: that is the outcome the drain wants.
            self._finished_count += 1

    def mark_streaming(self, token: int) -> None:
        """Record that *token*'s response body has started streaming.

        Only used for the operator's distinction between "finished" and "cut in
        the middle" — it never changes what the drain does.
        """
        tracked = self._requests.get(token)
        if tracked is not None:
            tracked.streaming = True

    def bind_queue_request_id(self, request_id: str) -> bool:
        """Bind the inference-queue request id to the request being served.

        Called by the queue admission helper, which runs inside the request the
        gate registered — the binding is what lets the drain name a terminated
        request once (queue id + streaming flag) instead of twice.  Returns
        whether a tracked request was found; a miss is harmless (the queue's own
        log line still names the request).
        """
        token = _CURRENT_TOKEN.get()
        if token is None:
            return False
        tracked = self._requests.get(token)
        if tracked is None:
            return False
        tracked.queue_request_id = request_id
        return True

    # ── The drain itself ───────────────────────────────────────────────

    def begin(self, reason: str = "shutdown") -> bool:
        """Start the drain.  Idempotent; returns whether *this* call started it.

        Must be called from the event loop: it sheds the queue synchronously and
        schedules the bounded window as one background task.  Nothing here waits,
        so it is safe to call from a poller that noticed ``Server.should_exit``.
        """
        if self._state != STATE_IDLE:
            return False
        self._state = STATE_DRAINING
        self._reason = reason
        self._started_at = self._clock()
        self._closed = asyncio.Event()
        shed = self._shed_queue()
        logger.warning(
            "🛑 shutdown drain started (%s): %d in-flight request(s) get %.1fs to "
            "finish; %d queued request(s) shed with 503 + Retry-After %ss",
            reason,
            len(self._requests),
            self.drain_timeout_s,
            shed,
            int(self.retry_after_s),
        )
        self._window_task = asyncio.create_task(
            self._run_window(), name="guardian-drain-window"
        )
        return True

    def _has_live_work(self) -> bool:
        return self.live_work_count() > 0

    def _shed_queue(self) -> int:
        """Cancel every request that is still waiting for a slot."""
        if self._queue is None:
            return 0
        try:
            shed = self._queue.begin_drain(reason=DRAIN_QUEUED_REASON)
        except Exception:  # noqa: BLE001 — a broken queue must not abort the drain
            logger.exception("shutdown drain could not shed the queued requests")
            return 0
        self._shed_count = int(shed or 0)
        return self._shed_count

    async def wait_closed(self) -> None:
        """Wait until the drain has finished (immediately when never started).

        Bounded by construction: the window task always sets the closed event in
        a ``finally``, whatever happens inside it.
        """
        if self._closed is None:
            return
        await self._closed.wait()

    async def _run_window(self) -> None:
        """Hold until every in-flight request finished, or the window expires."""
        try:
            deadline = self.deadline or self._clock()
            while self._has_live_work():
                remaining = deadline - self._clock()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(DRAIN_POLL_INTERVAL_S, remaining))
            if self._has_live_work():
                await self._terminate()
        except asyncio.CancelledError:  # pragma: no cover - nothing cancels it
            raise
        except Exception:  # noqa: BLE001 — shutdown must never be blocked by this
            logger.exception("shutdown drain window failed; continuing shutdown")
        finally:
            self._state = STATE_CLOSED
            if self._closed is not None:
                self._closed.set()
            logger.info(
                "✅ shutdown drain finished (%s): %d request(s) unwound inside "
                "the window, %d terminated at the edge, %d force-cancelled, "
                "%d shed while queued",
                self._reason,
                self._finished_count,
                self._terminated_count,
                self._force_cancelled_count,
                self._shed_count,
            )

    async def _terminate(self) -> None:
        """Terminate whatever is still running at the window's edge."""
        self._in_termination = True
        now = self._clock()

        # 1. One log line per request we still know about.  A response body that
        # already started streaming cannot be paused (its headers are on the
        # wire), so it is called out separately: an operator must be able to
        # tell a cut stream from a request that simply ended.
        for tracked in list(self._requests.values()):
            elapsed = max(now - tracked.started_at, 0.0)
            if tracked.streaming:
                logger.warning(
                    "✂️ drain window of %.0fs expired mid-stream — cutting SSE "
                    "response (request=%s, path=%s, streamed for %.1fs)",
                    self.drain_timeout_s,
                    (tracked.queue_request_id or "?")[:8],
                    tracked.path,
                    elapsed,
                )
            else:
                logger.warning(
                    "⏱️ drain window of %.0fs expired — terminating request "
                    "(request=%s, path=%s, running for %.1fs)",
                    self.drain_timeout_s,
                    (tracked.queue_request_id or "?")[:8],
                    tracked.path,
                    elapsed,
                )

        # 2. Running GPU work is cancelled through the queue first: setting its
        # cancel event lets the response path unwind on its own and still record
        # its capture event (and its 503 view of the request).
        at_edge = len(self._requests)
        cancelled = self._cancel_active_queue_requests()
        self._terminated_count = max(at_edge, len(cancelled))
        if cancelled:
            # Give the cancel event one grace period to unwind: a stream's
            # iterator, an in-flight backend await and every queue watcher
            # observe the event, and their ``finally`` blocks still run.
            await self._wait_for_requests(self.terminate_grace_s)

        # 3. Whatever is left did not observe the queue cancel (a cloud forward, a
        # speech hop, a stuck backend).  Ask the gate to end it: the middleware
        # cancels the request's own work and, when no response had started,
        # answers `503 shutting_down` + Retry-After itself.  (Cancelling the task
        # from here instead is caught by uvicorn's `run_asgi` as a BaseException
        # and turned into a generic 500.)
        remaining = list(self._requests.values())
        for tracked in remaining:
            tracked.terminate_event.set()
        if remaining:
            await self._wait_for_requests(self.terminate_grace_s)

        # 4. Last resort: something ignored the terminate signal entirely.
        #    Cancel the whole batch FIRST, then wait once with a single deadline.
        #    Waiting per task would give every straggler its own grace period, so
        #    a bounded stop would become N x grace — which is exactly the slow-stop
        #    -then-SIGKILL failure this drain exists to remove.  The wait still
        #    runs, because a cancelled task that unwinds properly finishes its
        #    ``finally`` blocks and the drain must not report "nothing left"
        #    before that; only a task that survives even this is abandoned.
        stragglers = [
            tracked
            for tracked in self._requests.values()
            if tracked.task is not None and not tracked.task.done()
        ]
        for tracked in stragglers:
            self._force_cancelled_count += 1
            logger.warning(
                "⏹️ force-cancelling request %s (path=%s) — it did not unwind "
                "within %.1fs of the drain window",
                (tracked.queue_request_id or "?")[:8],
                tracked.path,
                self.terminate_grace_s,
            )
            tracked.task.cancel()
        if stragglers:
            await asyncio.wait(
                {tracked.task for tracked in stragglers},
                timeout=self.terminate_grace_s,
            )
        # The task's own ``finally`` calls untrack(); drop the rest here too so a
        # task that was already gone cannot keep the drain open.
        for tracked in list(self._requests.values()):
            self._requests.pop(tracked.token, None)
        if stragglers:
            await asyncio.sleep(0)

    def _cancel_active_queue_requests(self) -> list[dict[str, Any]]:
        """Cancel every *running* queue entry; returns their snapshots."""
        if self._queue is None:
            return []
        try:
            return list(self._queue.cancel_active(
                reason=DRAIN_TERMINATED_REASON,
                detail="the gateway is restarting; the drain window expired",
            ) or [])
        except Exception:  # noqa: BLE001 — log and fall back to task cancellation
            logger.exception("shutdown drain could not cancel the running queue requests")
            return []

    async def _wait_for_requests(self, timeout_s: float) -> None:
        """Poll until no request is tracked any more, or *timeout_s* elapses."""
        deadline = self._clock() + max(timeout_s, 0.0)
        while self._requests:
            remaining = deadline - self._clock()
            if remaining <= 0:
                return
            await asyncio.sleep(min(DRAIN_POLL_INTERVAL_S, remaining))


# ── Process-wide coordinator ─────────────────────────────────────────

_COORDINATOR: ShutdownCoordinator | None = None


def get_coordinator() -> ShutdownCoordinator:
    """Return the process-wide coordinator, building it from config on first use.

    The config is read here (not at import) so ``app/config_loader`` — which
    imports the proxy's rate limiter — can be imported lazily and this module
    stays free of proxy imports (no cycle with ``admission``/``queue``).
    """
    global _COORDINATOR
    if _COORDINATOR is None:
        from app.config_loader import load_shutdown_config

        cfg = load_shutdown_config()
        _COORDINATOR = ShutdownCoordinator(
            drain_timeout_s=cfg["drain_timeout_seconds"],
            retry_after_s=cfg["retry_after_seconds"],
        )
    return _COORDINATOR


def set_coordinator(coordinator: ShutdownCoordinator | None) -> None:
    """Install (or clear) the process-wide coordinator — startup wiring and tests."""
    global _COORDINATOR
    _COORDINATOR = coordinator


# ── ASGI middleware: refuse new work, track admitted work ────────────


def _is_event_stream(headers: list[tuple[bytes, bytes]]) -> bool:
    for name, value in headers:
        if name.lower() == b"content-type":
            return value.lower().startswith(b"text/event-stream")
    return False


async def _send_drain_response(
    send: Callable[[dict[str, Any]], Any],
    coordinator: ShutdownCoordinator,
    *,
    reason: str | None = None,
) -> None:
    """Answer a request the drain refuses or terminates: 503 + Retry-After.

    ``reason`` is ``None`` for a request that arrived after the drain began (it
    never started) and ``drain_timeout`` for one the drain terminated before its
    response had started — the client needs to know the difference between "your
    request was not run" and "your request was cut".
    """
    body = json.dumps(
        {
            "detail": draining_detail(
                retry_after_s=coordinator.retry_after_s, reason=reason
            )
        },
        sort_keys=True,
    ).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"retry-after", str(int(coordinator.retry_after_s)).encode("ascii")),
        (b"content-length", str(len(body)).encode("ascii")),
        # The listener is going away: do not let the client reuse the socket.
        (b"connection", b"close"),
    ]
    await send({"type": "http.response.start", "status": 503, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


class DrainGateMiddleware:
    """Refuse new work during a drain, and register the work that is admitted.

    Pure ASGI, not ``BaseHTTPMiddleware``: the gate must see every request before
    the router, add no body buffering of its own, and hand the coordinator the
    request's own asyncio task so a request that outlives the drain window can be
    terminated.

    Installed on the proxy surface only (``app/proxy/server.py``): the dashboard
    listener serves read-only views and is not where work is admitted.
    """

    def __init__(
        self,
        app: Any,
        *,
        coordinator: ShutdownCoordinator | None = None,
        exempt_paths: frozenset[str] = DRAIN_EXEMPT_PATHS,
    ) -> None:
        self.app = app
        self._coordinator = coordinator
        self._exempt_paths = frozenset(exempt_paths)

    @property
    def coordinator(self) -> ShutdownCoordinator:
        return self._coordinator if self._coordinator is not None else get_coordinator()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        coordinator = self.coordinator
        # The path is attacker-controlled: the ASGI server percent-decodes it, so
        # it can contain real CR/LF and forge a second line in guardian.log.  The
        # refusal check and the exemption match use the raw value; everything
        # logged or stored goes through the repo's log-injection sanitizer first
        # (app/log_safety.clean_log_value — the sanitizer CodeQL models).
        raw_path = scope.get("path") or ""
        log_path = clean_log_value(raw_path, limit=200)
        method = clean_log_value(scope.get("method") or "?", limit=16)
        if coordinator.draining and raw_path not in self._exempt_paths:
            logger.info(
                "🚧 refusing %s %s during shutdown drain (503 + Retry-After %ss)",
                method,
                log_path,
                int(coordinator.retry_after_s),
            )
            await _send_drain_response(send, coordinator)
            return

        token = coordinator.track(path=log_path, task=asyncio.current_task())
        tracked = coordinator.tracked(token)
        response_started = False

        async def tracked_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
                if _is_event_stream(message.get("headers") or []):
                    coordinator.mark_streaming(token)
            elif message.get("type") == "http.response.body" and message.get("more_body"):
                coordinator.mark_streaming(token)
            await send(message)

        context_token = _CURRENT_TOKEN.set(token)
        if tracked is None:  # pragma: no cover - track() just created it
            try:
                await self.app(scope, receive, tracked_send)
            finally:
                _CURRENT_TOKEN.reset(context_token)
                coordinator.untrack(token)
            return

        # The app runs as its own task so a drain-induced termination can end it
        # *and* still answer the client.  Cancelling the request task from the
        # drain would be caught by uvicorn's ``run_asgi`` as ``BaseException`` and
        # answered with a generic 500 when no response had started.
        app_task = asyncio.create_task(self.app(scope, receive, tracked_send))
        tracked.task = app_task
        terminate_task = asyncio.create_task(tracked.terminate_event.wait())
        try:
            await asyncio.wait(
                {app_task, terminate_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if tracked.terminate_event.is_set() and not app_task.done():
                # The drain window expired while this request was still running.
                # Stop its work, then answer on its behalf — a response already on
                # the wire can only be cut, which the caller logged separately.
                app_task.cancel()
                with suppress(asyncio.CancelledError):
                    await app_task
                if not response_started:
                    await _send_drain_response(
                        send, coordinator, reason=DRAIN_TERMINATED_REASON
                    )
                return
            # Nothing to add: the app's own result or exception propagates exactly
            # as it did when it ran inline (uvicorn handles the 500 case).
            await app_task
        finally:
            terminate_task.cancel()
            with suppress(asyncio.CancelledError):
                await terminate_task
            # Never untrack a request whose own cleanup is still running.  This
            # middleware can be cancelled from the outside (the listener shutting
            # down, the connection task being killed), and the downstream app's
            # ``finally`` blocks — capture dispatch, upstream close, queue
            # bookkeeping — are async: cancelling the child and walking away would
            # let the drain see an idle process and stop the capture WAL while
            # that cleanup was still in flight.  ``done()`` is only true once the
            # coroutine (finally blocks included) has finished, so awaiting here
            # is what makes the drain's "nothing left" honest on every exit path.
            if not app_task.done():
                app_task.cancel()
                try:
                    await app_task
                except asyncio.CancelledError:
                    pass
                except Exception:  # noqa: BLE001 — the propagating exception wins
                    logger.debug(
                        "request task raised while it was being stopped", exc_info=True
                    )
            _CURRENT_TOKEN.reset(context_token)
            coordinator.untrack(token)