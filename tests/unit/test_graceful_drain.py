"""Graceful shutdown (layer 1): drain, queue shedding, 503 + Retry-After.

What these tests pin, one requirement at a time:

1. **An in-flight request finishes.**  The drain never cuts work that can still
   finish inside the window, and the response it produced is delivered intact.
2. **A queued request is shed, not dropped.**  It produced nothing, so it is
   answered with ``503 shutting_down`` + ``Retry-After`` *before* it ever
   acquires a slot — no backend work is started for it.
3. **The window is honoured.**  A request that outlives
   ``shutdown.drain_timeout_seconds`` is terminated, with one log line per
   request, and an SSE stream cut mid-flight is logged distinctly from a normal
   end.
4. **Capture stops last.**  The capture writer's ``stop()`` runs after the drain
   closes, so the last WAL record is written before the process leaves.
5. **Nothing changes in normal operation.**  With no drain, a request passes
   through unaffected and the queue behaves exactly as before.

The backend is faked throughout: these tests never open a socket.
"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import time
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
import yaml
from fastapi import FastAPI
from starlette.middleware import Middleware

from app.gateway import queue_helpers
from app.proxy import admission as admission_mod
from app.proxy import drain as drain_mod
from app.proxy.queue import (
    InferenceQueue,
    QueueDraining,
    QueueRequestCancelled,
    QUEUE_DRAIN_REASON,
)

pytestmark = pytest.mark.asyncio


# ── Helpers ────────────────────────────────────────────────────────────


class _NoReceive:
    """A request double without a receive channel (see _consume_disconnect)."""

    def __init__(self) -> None:
        self.client = SimpleNamespace(host="127.0.0.1")


def _fresh_coordinator(**kwargs) -> drain_mod.ShutdownCoordinator:
    """A coordinator installed process-wide, torn down by ``coordinator``."""
    defaults = {"drain_timeout_s": 5.0, "retry_after_s": 5.0, "terminate_grace_s": 0.2}
    defaults.update(kwargs)
    return drain_mod.ShutdownCoordinator(**defaults)


@pytest.fixture
def coordinator():
    """Install a fresh coordinator for the test and clear it afterwards."""
    created = _fresh_coordinator()
    drain_mod.set_coordinator(created)
    admission_mod.reset_cache()
    yield created
    drain_mod.set_coordinator(None)


@pytest.fixture
def lifespan_module():
    """Run a test against ``app.proxy.lifespan`` without leaking its globals.

    ``lifespan.init()`` injects process-wide module globals (the pid-file
    helpers, the capture controller, the queue).  A test that injects its own
    fakes must put them back, or every later lifespan test in the session writes
    its PID file into this test's temp dir.
    """
    from app.proxy import lifespan as lifespan_mod

    saved = {
        name: value
        for name, value in vars(lifespan_mod).items()
        if name.startswith("_") and not name.startswith("__")
    }
    try:
        yield lifespan_mod
    finally:
        for name, value in saved.items():
            setattr(lifespan_mod, name, value)
        for name in [
            key for key in vars(lifespan_mod)
            if key.startswith("_") and not key.startswith("__") and key not in saved
        ]:
            delattr(lifespan_mod, name)


@pytest.fixture
def fast_queue(coordinator) -> InferenceQueue:
    """A one-slot queue wired to the coordinator, like ``server.py`` builds it."""
    queue = InferenceQueue(max_concurrent=1, queue_timeout=60.0, max_queue_depth=8)
    coordinator.attach_queue(queue)
    return queue


def _app_with_gate(inner_app, coordinator: drain_mod.ShutdownCoordinator) -> FastAPI:
    """A tiny app carrying the real drain gate (as a Middleware entry)."""
    app = FastAPI()
    app.mount("/inner", inner_app)
    app.user_middleware.insert(0, Middleware(drain_mod.DrainGateMiddleware))
    return app


def _asgi_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://guardian.test"
    )


async def _wait_until(predicate, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


# ── 1. An admitted in-flight request finishes inside the window ─────────


async def test_in_flight_request_finishes_with_status_intact(coordinator):
    """A request already running when the drain begins is held, not cut."""
    release = asyncio.Event()
    from fastapi.responses import JSONResponse

    async def slow_body():
        return JSONResponse({"answer": "42", "text": "x" * 4096}, status_code=200)

    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def slow_handler():
        await release.wait()
        return await slow_body()

    app.user_middleware.insert(0, Middleware(drain_mod.DrainGateMiddleware))

    async with _asgi_client(app) as client:
        request_task = asyncio.create_task(
            client.post("/v1/chat/completions", json={"model": "m"})
        )
        assert await _wait_until(lambda: coordinator.in_flight())
        assert coordinator.begin("test") is True
        # The drain is running but the request is still admitted.
        assert not request_task.done()
        release.set()
        response = await asyncio.wait_for(request_task, timeout=5.0)

    assert response.status_code == 200
    assert response.json() == {"answer": "42", "text": "x" * 4096}
    await asyncio.wait_for(coordinator.wait_closed(), timeout=5.0)
    assert coordinator.closed
    snapshot = coordinator.snapshot()
    assert snapshot["finished_in_window"] == 1
    assert snapshot["terminated"] == 0
    assert snapshot["force_cancelled"] == 0


async def test_drain_lets_a_queue_backed_request_complete(coordinator, fast_queue):
    """A request that owns the GPU slot keeps owning it through the drain."""
    request_id = fast_queue.submit("client-a", "model-x", owner_id="owner-a")
    await fast_queue.wait_for_turn(request_id)
    assert fast_queue.active_count == 1

    coordinator.begin("test")
    # Running work is untouched by the shed: only *waiting* entries are shed.
    assert fast_queue.active_count == 1
    assert fast_queue.get_request_status(request_id)["status"] == "running"
    fast_queue.finish(request_id, outcome="completed")
    await asyncio.wait_for(coordinator.wait_closed(), timeout=5.0)


# ── 2. Queued work is shed with 503 + Retry-After, never sent upstream ──


async def test_queued_request_is_shed_with_503_and_retry_after(coordinator, fast_queue):
    """The waiting request gets 503 shutting_down; no backend work is started."""
    holder = fast_queue.submit("client-a", "model-x", owner_id="owner-a")
    await fast_queue.wait_for_turn(holder)

    queue_helpers.init(
        fast_queue,
        lambda request, client_id: "owner-b",
        lambda request, **kwargs: None,
        5.0,
    )
    waiter = asyncio.create_task(
        queue_helpers.begin_queued_request(_NoReceive(), "client-b", "model-x")
    )
    assert await _wait_until(lambda: fast_queue.waiting_count == 1)

    coordinator.begin("test")
    with pytest.raises(queue_helpers.GuardianRequestCancelled) as excinfo:
        await asyncio.wait_for(waiter, timeout=5.0)
    assert excinfo.value.reason == QUEUE_DRAIN_REASON

    # The routing layer turns that cancellation into the client-facing error.
    http_error = queue_helpers.request_cancel_http_exception(
        excinfo.value.request_id, excinfo.value.reason
    )
    assert http_error.status_code == 503
    assert http_error.headers == {"Retry-After": str(int(coordinator.retry_after_s))}
    assert http_error.detail["error"] == "shutting_down"
    assert http_error.detail["reason"] == QUEUE_DRAIN_REASON
    assert http_error.detail["retry_after_s"] == int(coordinator.retry_after_s)

    # Nothing was started for it: the slot still belongs to the holder only.
    assert fast_queue.active_count == 1
    assert fast_queue.waiting_count == 0
    fast_queue.finish(holder, outcome="completed")
    await asyncio.wait_for(coordinator.wait_closed(), timeout=5.0)


async def test_queue_refuses_submissions_once_draining(fast_queue):
    """A submission after the drain began never registers an entry."""
    fast_queue.begin_drain()
    with pytest.raises(QueueDraining):
        fast_queue.submit("client-a", "model-x", owner_id="owner-a")
    assert fast_queue.waiting_count == 0
    assert fast_queue.active_count == 0


async def test_waiting_entry_never_acquires_a_slot_after_drain(fast_queue):
    """The racing case: submitted, then the drain begins before the slot frees."""
    holder = fast_queue.submit("client-a", "model-x", owner_id="owner-a")
    await fast_queue.wait_for_turn(holder)
    waiter = fast_queue.submit("client-b", "model-x", owner_id="owner-b")
    wait_task = asyncio.create_task(fast_queue.wait_for_turn(waiter))

    fast_queue.begin_drain()
    with pytest.raises(QueueRequestCancelled) as excinfo:
        await asyncio.wait_for(wait_task, timeout=5.0)
    assert excinfo.value.reason == QUEUE_DRAIN_REASON

    # Freeing the slot must not hand it to the shed request.
    fast_queue.finish(holder, outcome="completed")
    await asyncio.sleep(0.05)
    assert fast_queue.active_count == 0
    assert fast_queue.get_request_status(waiter)["status"] == "cancelled"


async def test_gate_refuses_new_requests_but_keeps_liveness(coordinator):
    """New work during the drain: 503 + Retry-After, before the router runs."""
    reached = {"n": 0}

    async def inner(scope, receive, send):
        reached["n"] += 1
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    app = _app_with_gate(inner, coordinator)
    coordinator.begin("test")

    async with _asgi_client(app) as client:
        refused = await client.post("/inner/v1/chat/completions", json={})
        liveness = await client.get("/healthz")

    assert refused.status_code == 503
    assert refused.headers["retry-after"] == str(int(coordinator.retry_after_s))
    assert refused.json()["detail"]["error"] == "shutting_down"
    assert refused.json()["detail"]["retry_after_s"] == int(coordinator.retry_after_s)
    # The refused request never reached the inner app (no backend work).
    assert reached["n"] == 0
    # A liveness probe is not inference work: it still answers.
    assert liveness.status_code in (200, 404)
    await asyncio.wait_for(coordinator.wait_closed(), timeout=5.0)


# ── 3. The window is honoured and the cut is logged per request ─────────


async def test_request_exceeding_the_window_is_terminated_and_logged(caplog):
    """A request that outlives the window is terminated, one line per request."""
    coordinator = _fresh_coordinator(drain_timeout_s=0.2, terminate_grace_s=0.2)
    drain_mod.set_coordinator(coordinator)
    try:
        never = asyncio.Event()

        async def stuck():
            await never.wait()

        task = asyncio.create_task(stuck())
        token = coordinator.track(path="/v1/chat/completions", task=task)
        with caplog.at_level(logging.WARNING, logger="Guardian"):
            started = time.monotonic()
            coordinator.begin("test")
            await asyncio.wait_for(coordinator.wait_closed(), timeout=10.0)
            elapsed = time.monotonic() - started

        assert elapsed < 5.0, "the drain window must be bounded"
        assert task.cancelled() or task.done()
        assert coordinator.snapshot()["terminated"] + coordinator.snapshot()["force_cancelled"] >= 1
        assert coordinator.state == drain_mod.STATE_CLOSED
        messages = [record.getMessage() for record in caplog.records]
        assert any("drain window of" in message for message in messages), messages
        assert any("/v1/chat/completions" in message for message in messages), messages
        # The token was dropped so a straggler cannot hold the drain open.
        assert coordinator.in_flight() == []
        assert token not in coordinator._requests
    finally:
        drain_mod.set_coordinator(None)


async def test_stream_cut_at_the_window_is_logged_distinctly(caplog):
    """A cut SSE stream is named as such; a plain request is not."""
    coordinator = _fresh_coordinator(drain_timeout_s=0.1, terminate_grace_s=0.1)
    drain_mod.set_coordinator(coordinator)
    try:
        never = asyncio.Event()

        async def stuck():
            await never.wait()

        stream_task = asyncio.create_task(stuck())
        plain_task = asyncio.create_task(stuck())
        stream_token = coordinator.track(path="/v1/chat/completions", task=stream_task)
        coordinator.mark_streaming(stream_token)
        coordinator.track(path="/v1/completions", task=plain_task)

        with caplog.at_level(logging.WARNING, logger="Guardian"):
            coordinator.begin("test")
            await asyncio.wait_for(coordinator.wait_closed(), timeout=10.0)

        messages = [record.getMessage() for record in caplog.records]
        cut = [m for m in messages if "mid-stream" in m]
        assert len(cut) == 1, messages
        assert "cutting SSE response" in cut[0]
        plain = [m for m in messages if "drain window of" in m and "mid-stream" not in m]
        assert plain, messages
        assert all("mid-stream" not in message for message in plain)
    finally:
        drain_mod.set_coordinator(None)


async def test_termination_goes_through_the_queue_first(coordinator, fast_queue):
    """A running queue request is cancelled via its cancel event, not killed."""
    request_id = fast_queue.submit("client-a", "model-x", owner_id="owner-a")
    await fast_queue.wait_for_turn(request_id)
    cancel_event = fast_queue.get_cancel_event(request_id)

    # Shrink the window so the termination path runs immediately.
    coordinator.drain_timeout_s = 0.1
    coordinator.terminate_grace_s = 0.1
    coordinator.begin("test")
    observed = asyncio.create_task(cancel_event.wait())
    assert await asyncio.wait_for(observed, timeout=5.0) is True
    assert fast_queue.get_request_status(request_id)["cancel_reason"] == drain_mod.DRAIN_TERMINATED_REASON
    fast_queue.finish(request_id, outcome="cancelled")
    await asyncio.wait_for(coordinator.wait_closed(), timeout=5.0)


async def test_wait_closed_is_immediate_when_no_drain_ran():
    coordinator = _fresh_coordinator()
    started = time.monotonic()
    await asyncio.wait_for(coordinator.wait_closed(), timeout=1.0)
    assert time.monotonic() - started < 0.5
    assert coordinator.state == drain_mod.STATE_IDLE


async def test_begin_is_idempotent(coordinator, fast_queue):
    assert coordinator.begin("first") is True
    assert coordinator.begin("second") is False
    assert coordinator.reason == "first"
    assert fast_queue.draining is True
    await asyncio.wait_for(coordinator.wait_closed(), timeout=5.0)


# ── 4. Capture stops last (lifespan ordering) ──────────────────────────


async def test_capture_writer_stops_after_the_drain_closes(tmp_path, lifespan_module):
    """`stop_writer()` runs after the drain window closed — never before."""
    lifespan_mod = lifespan_module

    # Capture standalone (schema, policies, ...) is irrelevant here: record the
    # stop and the coordinator's state at that moment.
    observed: dict[str, object] = {}

    class _CaptureController:
        config = SimpleNamespace(is_active=False, instance_id="test")
        stopped = False

        def initialize_writer(self) -> None:
            return None

        async def start_writer(self) -> None:
            return None

        async def stop_writer(self) -> None:
            self.stopped = True
            observed["drain_closed"] = coordinator.closed
            observed["state"] = coordinator.state

    coordinator = _fresh_coordinator(drain_timeout_s=5.0, terminate_grace_s=0.1)

    async def _noop_async(*args, **kwargs):
        return None

    async def _noop_check(generation, target_model):
        return None

    lifespan_mod.init(
        proxy_port=0,
        pid_file="guardian.pid",
        get_pid_file_path=lambda: tmp_path / "guardian.pid",
        get_pid_file_status=lambda: {"pid": None, "alive": False},
        get_proxy_listener_info=lambda: None,
        wait_for_proxy_listener_release=_noop_async,
        is_guardian_uvicorn_listener=lambda listener: False,
        stop_stale_guardian_listener=_noop_async,
        reset_startup_check_status=lambda **kwargs: 1,
        mark_startup_check_status=lambda *args, **kwargs: None,
        operation_state_for_phase=lambda phase: "startup_check",
        run_startup_check_in_background=_noop_check,
        set_startup_check_task=lambda task: None,
        cancel_startup_check_task=lambda: None,
        model_manager=SimpleNamespace(
            pinned_model="m", current_model="m", idle_unload_minutes=None
        ),
        capture_controller=_CaptureController(),
        inference_queue=SimpleNamespace(active_count=0, waiting_count=0),
        shutdown_coordinator=coordinator,
        caretaker_client=None,
        cloud_catalog=None,
        reference_catalog=None,
    )

    order: list[str] = []

    async def in_flight():
        try:
            await asyncio.sleep(0.05)
            order.append("request-finished")
        finally:
            coordinator.untrack(token)

    coordinator.begin("test")
    token = coordinator.track(path="/v1/chat/completions", task=asyncio.current_task())
    task = asyncio.create_task(in_flight())
    order.append("drain-started")

    async with lifespan_mod.run_lifespan(SimpleNamespace()):
        pass

    order.append("capture-stopped")
    assert observed["drain_closed"] is True, (
        "capture stop_writer() ran before the drain window closed"
    )
    assert observed["state"] == drain_mod.STATE_CLOSED
    assert task.done()
    assert order.index("request-finished") < order.index("capture-stopped")


# ── 5. Normal operation is unaffected ─────────────────────────────────


async def test_normal_request_is_unaffected_by_the_coordinator(coordinator):
    """No drain: the gate is transparent and the request passes through."""
    calls = {"n": 0}

    async def inner(scope, receive, send):
        calls["n"] += 1
        body = json.dumps({"ok": True}).encode()
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"application/json")],
        })
        await send({"type": "http.response.body", "body": body})

    app = _app_with_gate(inner, coordinator)
    async with _asgi_client(app) as client:
        response = await client.post("/inner/v1/chat/completions", json={"a": 1})

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert calls["n"] == 1
    # Tracked and released: the coordinator is still idle and holds no requests.
    assert coordinator.state == drain_mod.STATE_IDLE
    assert coordinator.in_flight() == []


async def test_normal_queue_delivery_is_unaffected(fast_queue):
    """Not draining: submit -> slot -> finish, exactly as before."""
    request_id = fast_queue.submit("client-a", "model-x", owner_id="owner-a")
    await asyncio.wait_for(fast_queue.wait_for_turn(request_id), timeout=2.0)
    assert fast_queue.get_request_status(request_id)["status"] == "running"
    fast_queue.finish(request_id, outcome="completed")
    assert fast_queue.get_request_status(request_id)["status"] == "completed"
    assert fast_queue.get_status()["draining"] is False


async def test_streaming_response_is_tracked_as_streaming(coordinator):
    """The gate marks an SSE response as streaming (used only for the log line)."""
    from fastapi.responses import StreamingResponse

    app = FastAPI()

    @app.get("/stream")
    async def stream():
        async def body():
            yield b"data: one\n\n"
            await asyncio.sleep(0.02)
            yield b"data: two\n\n"

        return StreamingResponse(body(), media_type="text/event-stream")

    app.user_middleware.insert(0, Middleware(drain_mod.DrainGateMiddleware))

    seen: dict[str, bool] = {}

    async def watch():
        await _wait_until(lambda: coordinator.in_flight() and coordinator.in_flight()[0]["streaming"])
        seen["streaming"] = bool(coordinator.in_flight() and coordinator.in_flight()[0]["streaming"])

    async with _asgi_client(app) as client:
        watcher = asyncio.create_task(watch())
        response = await client.get("/stream")
        await asyncio.wait_for(watcher, timeout=2.0)

    assert response.status_code == 200
    assert seen.get("streaming") is True
    assert coordinator.in_flight() == []

async def test_terminated_queue_request_is_named_once_with_its_stream_state(
    coordinator, fast_queue, caplog
):
    """The queue id binds to the tracked request; the log line says mid-stream.

    Without the binding the drain could only log the queue's own line (no
    streaming flag) or a second path-only line — an operator could not tell a
    cut stream from a request that ended normally.
    """
    token = coordinator.track(path="/v1/chat/completions", task=None)
    coordinator.mark_streaming(token)
    context_token = drain_mod._CURRENT_TOKEN.set(token)
    try:
        assert coordinator.bind_queue_request_id(
            "abcdef12-3456-7890-abcd-ef1234567890"
        ) is True
    finally:
        drain_mod._CURRENT_TOKEN.reset(context_token)

    request_id = fast_queue.submit(
        "client-a",
        "model-x",
        request_id="abcdef12-3456-7890-abcd-ef1234567890",
        owner_id="owner-a",
    )
    await fast_queue.wait_for_turn(request_id)

    coordinator.drain_timeout_s = 0.05
    coordinator.terminate_grace_s = 0.05
    with caplog.at_level(logging.WARNING, logger="Guardian"):
        coordinator.begin("test")
        await asyncio.wait_for(coordinator.wait_closed(), timeout=5.0)

    messages = [record.getMessage() for record in caplog.records]
    cut = [message for message in messages if "mid-stream" in message]
    assert cut, messages
    assert "abcdef12" in cut[0], cut[0]
    plain = [m for m in messages if "drain window of" in m and "mid-stream" not in m]
    assert not plain, messages


# ── Signal coordination: never pre-arm uvicorn's listeners ─────────────


async def _noop_asgi_app(scope, receive, send):  # pragma: no cover - never called
    return None


async def test_pre_arming_a_uvicorn_listener_would_force_exit_on_its_re_raised_sigint():
    """Why the watcher may observe `should_exit` but never set it.

    uvicorn's ``handle_exit`` reads "should_exit is already true and the signal is
    SIGINT" as the operator's SECOND Ctrl-C and sets ``force_exit``.
    ``Server.shutdown()`` then skips ``lifespan.shutdown()`` — the capture WAL
    flush and the pid-file cleanup would be lost.  Pre-arming the second listener
    turns uvicorn's own restore-and-re-raise into exactly that second delivery
    (verified against uvicorn 0.40.0, the pinned version).
    """
    config = uvicorn.Config(app=_noop_asgi_app, log_level="critical")

    pre_armed = uvicorn.Server(config)
    pre_armed.should_exit = True  # what the watcher used to do to the other listener
    pre_armed.handle_exit(signal.SIGINT, None)
    assert pre_armed.force_exit is True

    untouched = uvicorn.Server(config)
    untouched.handle_exit(signal.SIGINT, None)
    assert untouched.should_exit is True
    assert untouched.force_exit is False

    # SIGTERM is not force-quit on a second delivery; the pre-arming damage is
    # specific to SIGINT, which is why the old code looked harmless under
    # `systemctl restart` and only broke Ctrl-C.
    term = uvicorn.Server(config)
    term.should_exit = True
    term.handle_exit(signal.SIGTERM, None)
    assert term.force_exit is False


@pytest.mark.parametrize("first_listener", ["proxy", "ui"])
async def test_watcher_starts_the_drain_without_pre_arming_either_listener(
    coordinator, first_listener
):
    """Either listener may notice the stop first; neither is pre-armed.

    Both completion orders are exercised explicitly: whichever listener got the
    signal stops first and uvicorn re-raises it for the other one.  Pre-arming
    the other one here would change that chain (see the test above).
    """
    from app.main import GuardianService

    proxy = SimpleNamespace(should_exit=False)
    ui = SimpleNamespace(should_exit=False)
    service = SimpleNamespace(
        proxy_server=proxy, ui_server=ui, shutdown_coordinator=coordinator
    )
    watcher = asyncio.create_task(GuardianService._watch_for_shutdown(service))
    await asyncio.sleep(0.02)

    signalled, other = (proxy, ui) if first_listener == "proxy" else (ui, proxy)
    signalled.should_exit = True  # uvicorn's own handle_exit does exactly this

    assert await _wait_until(lambda: coordinator.draining), "the watcher missed the stop"
    assert other.should_exit is False, (
        f"the watcher pre-armed the other listener ({first_listener} order) — "
        "that turns its re-raised SIGINT into force_exit"
    )
    assert signalled.should_exit is True
    await asyncio.wait_for(coordinator.wait_closed(), timeout=5.0)
    await asyncio.wait_for(watcher, timeout=5.0)


# ── A terminated request answers 503, not uvicorn's generic 500 ────────


async def test_terminated_request_without_a_queue_entry_gets_503(coordinator):
    """The real response route: no queue entry, window expires, client gets 503.

    Cancelling the request task (the old behaviour) is caught by uvicorn's
    ``run_asgi`` as ``BaseException`` and answered with a generic 500 when no
    response had started.  The gate answers on the request's behalf instead.
    """
    app = FastAPI()
    reached = {"n": 0}

    @app.post("/v1/chat/completions")
    async def never_finishes():
        reached["n"] += 1
        await asyncio.Event().wait()  # a cloud forward / speech hop that hangs

    app.user_middleware.insert(0, Middleware(drain_mod.DrainGateMiddleware))
    coordinator.drain_timeout_s = 0.05
    coordinator.terminate_grace_s = 0.05

    async with _asgi_client(app) as client:
        request_task = asyncio.create_task(
            client.post("/v1/chat/completions", json={"model": "m"})
        )
        assert await _wait_until(lambda: coordinator.in_flight())
        coordinator.begin("test")
        response = await asyncio.wait_for(request_task, timeout=10.0)

    assert reached["n"] == 1, "the request never ran"
    assert response.status_code == 503, (
        f"a terminated request must answer 503 shutting_down, got {response.status_code}"
    )
    assert response.headers["retry-after"] == str(int(coordinator.retry_after_s))
    detail = response.json()["detail"]
    assert detail["error"] == "shutting_down"
    assert detail["reason"] == drain_mod.DRAIN_TERMINATED_REASON
    await asyncio.wait_for(coordinator.wait_closed(), timeout=5.0)
    assert coordinator.snapshot()["terminated"] == 1


async def test_stream_that_already_started_is_cut_not_re_statused(coordinator, caplog):
    """A body already on the wire can only be cut: no 503 is invented mid-stream.

    Driven through the gate with a manual ASGI ``send`` (httpx's ASGITransport
    buffers the whole body, so it cannot show a response that is mid-flight).
    """
    chunk_sent = asyncio.Event()
    sent: list[dict] = []
    never = asyncio.Event()

    async def streaming_app(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send({"type": "http.response.body", "body": b"data: one\n\n", "more_body": True})
        chunk_sent.set()
        await never.wait()  # the backend stream never ends

    app = drain_mod.DrainGateMiddleware(streaming_app, coordinator=coordinator)
    coordinator.drain_timeout_s = 0.05
    coordinator.terminate_grace_s = 0.2

    async def send(message):
        sent.append(message)

    async def receive():  # pragma: no cover - the gate never reads the body
        await never.wait()

    with caplog.at_level(logging.WARNING, logger="Guardian"):
        task = asyncio.create_task(
            app(
                {"type": "http", "method": "GET", "path": "/stream", "headers": []},
                receive,
                send,
            )
        )
        await asyncio.wait_for(chunk_sent.wait(), timeout=5.0)
        assert coordinator.in_flight()[0]["streaming"] is True
        coordinator.begin("test")
        await asyncio.wait_for(task, timeout=10.0)

    starts = [message for message in sent if message["type"] == "http.response.start"]
    assert len(starts) == 1, "a second response start was attempted mid-stream"
    assert starts[0]["status"] == 200
    assert not any(
        message["type"] == "http.response.body" and b"shutting_down" in message.get("body", b"")
        for message in sent
    )
    messages = [record.getMessage() for record in caplog.records]
    assert any("mid-stream" in message for message in messages), messages
    await asyncio.wait_for(coordinator.wait_closed(), timeout=5.0)


# ── The request path cannot forge a log line ──────────────────────────


async def test_drain_refusal_log_escapes_line_breaks_in_the_path(coordinator, caplog):
    """An unauthenticated CR/LF path must not inject a line into guardian.log."""
    reached = {"n": 0}

    async def inner(scope, receive, send):  # pragma: no cover - must not run
        reached["n"] += 1

    app = _app_with_gate(inner, coordinator)
    coordinator.begin("test")
    forged = "/v1/x%0d%0aINFO:Guardian:FORGED-RECORD"
    with caplog.at_level(logging.INFO, logger="Guardian"):
        async with _asgi_client(app) as client:
            response = await client.get(forged)

    assert response.status_code == 503
    assert reached["n"] == 0  # refused before the router
    logged = [record.getMessage() for record in caplog.records if "FORGED-RECORD" in record.getMessage()]
    assert logged, "the refusal was not logged at all"
    for message in logged:
        assert "\r" not in message and "\n" not in message, repr(message)
    await asyncio.wait_for(coordinator.wait_closed(), timeout=5.0)


async def test_termination_log_escapes_line_breaks_in_the_path(coordinator, caplog):
    """The tracked (termination) line is sanitized too."""
    # Raw ASGI, not a FastAPI route: a `{path:path}` pattern compiles to `.*`,
    # and `.` does not match a newline, so a CR/LF path would 404 before the
    # request is ever tracked.
    async def never_finishes(scope, receive, send):
        await asyncio.Event().wait()

    app = drain_mod.DrainGateMiddleware(never_finishes, coordinator=coordinator)
    coordinator.drain_timeout_s = 0.05
    coordinator.terminate_grace_s = 0.05
    forged = "/v1/x%0d%0aINFO:Guardian:FORGED-TRACKED"

    async with _asgi_client(app) as client:
        request_task = asyncio.create_task(client.get(forged))
        assert await _wait_until(lambda: coordinator.in_flight())
        # The stored path is already clean (it is what the log line prints).
        assert "\r" not in coordinator.in_flight()[0]["path"]
        assert "\n" not in coordinator.in_flight()[0]["path"]
        with caplog.at_level(logging.WARNING, logger="Guardian"):
            coordinator.begin("test")
            await asyncio.wait_for(request_task, timeout=10.0)

    messages = [record.getMessage() for record in caplog.records if "FORGED-TRACKED" in record.getMessage()]
    assert messages, "the termination was not logged"
    for message in messages:
        assert "\r" not in message and "\n" not in message, repr(message)
    await asyncio.wait_for(coordinator.wait_closed(), timeout=5.0)


# ── A request's own cleanup runs before the drain may close ────────────


async def test_outer_cancellation_waits_for_the_request_cleanup_before_untracking(
    coordinator,
):
    """Cancelling the middleware must not orphan the downstream app's cleanup.

    The listener shutting down (or the connection task being killed) cancels the
    outer ASGI task.  The request's own ``finally`` blocks are async — capture
    dispatch, upstream close, queue bookkeeping — so the middleware has to await
    the child before it untracks, or the drain sees an idle process and stops the
    capture WAL while that cleanup is still running.
    """
    cleanup_started = asyncio.Event()
    cleanup_release = asyncio.Event()
    order: list[str] = []

    async def app_with_blocked_cleanup(scope, receive, send):
        try:
            await asyncio.Event().wait()  # a request that is in flight
        finally:
            cleanup_started.set()
            await cleanup_release.wait()  # a slow, async cleanup
            order.append("cleanup-finished")

    middleware = drain_mod.DrainGateMiddleware(
        app_with_blocked_cleanup, coordinator=coordinator
    )

    async def send(message):  # pragma: no cover - nothing is sent in this test
        return None

    async def receive():  # pragma: no cover
        await asyncio.Event().wait()

    outer = asyncio.create_task(
        middleware(
            {"type": "http", "method": "POST", "path": "/v1/chat/completions", "headers": []},
            receive,
            send,
        )
    )
    assert await _wait_until(lambda: coordinator.in_flight())
    coordinator.begin("test")

    outer.cancel()
    await asyncio.wait_for(cleanup_started.wait(), timeout=5.0)
    await asyncio.sleep(0.1)  # give an unawaited child every chance to be orphaned

    assert not outer.done(), (
        "the middleware returned while the request's cleanup was still running"
    )
    assert coordinator.in_flight(), (
        "the request was untracked while its cleanup was still running"
    )
    assert coordinator.closed is False, (
        "the drain closed while a request cleanup was still running — capture "
        "could have been stopped underneath it"
    )

    cleanup_release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(outer, timeout=5.0)
    assert order == ["cleanup-finished"]
    assert coordinator.in_flight() == []
    await asyncio.wait_for(coordinator.wait_closed(), timeout=5.0)


async def test_force_cancel_still_waits_for_the_cleanup_to_finish(coordinator):
    """The last-resort force-cancel is bounded, not fire-and-forget."""
    cleanup_finished = asyncio.Event()

    async def ignores_terminate():
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.1)  # async cleanup after the cancellation
            cleanup_finished.set()

    coordinator.track(path="/v1/chat/completions", task=asyncio.create_task(ignores_terminate()))
    coordinator.drain_timeout_s = 0.02
    coordinator.terminate_grace_s = 0.5  # long enough for the cleanup below

    coordinator.begin("test")
    await asyncio.wait_for(coordinator.wait_closed(), timeout=10.0)

    assert cleanup_finished.is_set(), (
        "the drain reported itself closed while the request's cleanup was still running"
    )
    assert coordinator.snapshot()["force_cancelled"] == 1


async def test_force_cancel_uses_one_grace_for_all_stragglers(coordinator):
    """N stragglers cost one grace, not N x grace.

    Each task ignores the terminate signal and then spends its own async cleanup
    after the cancellation. Waiting per task would make the last phase take
    ``N x grace``; one cancel round plus one deadline keeps the stop bounded, and
    a bounded stop is the whole point of this feature.
    """
    cleanup_finished: list[int] = []
    stragglers = 4
    cleanup_s = 0.5
    grace_s = 0.5

    def make_stuck(index: int):
        async def stuck():
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(cleanup_s)  # async cleanup after the cancel
                cleanup_finished.append(index)

        return stuck

    for index in range(stragglers):
        coordinator.track(
            path=f"/v1/chat/completions#{index}",
            task=asyncio.create_task(make_stuck(index)()),
        )

    coordinator.drain_timeout_s = 0.02
    coordinator.terminate_grace_s = grace_s

    started = time.monotonic()
    coordinator.begin("test")
    await asyncio.wait_for(coordinator.wait_closed(), timeout=20.0)
    elapsed = time.monotonic() - started

    # Every cleanup still got to finish (the batch wait is real) …
    assert sorted(cleanup_finished) == list(range(stragglers))
    assert coordinator.snapshot()["force_cancelled"] == stragglers
    # … within roughly one grace, not stragglers x grace.
    serial_floor = stragglers * cleanup_s
    assert elapsed < serial_floor, (
        f"the last phase took {elapsed:.2f}s for {stragglers} stragglers: serial "
        f"grace periods ({serial_floor:.2f}s) instead of one deadline"
    )


# ── A malformed (overflowing) config value cannot block startup ────────


async def test_huge_integer_shutdown_values_fall_back_instead_of_blocking_startup(monkeypatch):
    """A ~400-digit YAML integer must take the bounded default, not raise.

    ``float()`` raises ``OverflowError`` for such an int, and ``app/proxy/server.py``
    builds the coordinator eagerly — an escaped exception blocks startup instead
    of applying the documented fallback.
    """
    from app import config_loader

    huge = yaml.safe_load("value: " + "9" * 400)["value"]
    assert isinstance(huge, int)

    cfg = config_loader.load_shutdown_config(
        {"shutdown": {"drain_timeout_seconds": huge, "retry_after_seconds": huge}}
    )
    assert cfg == {
        "drain_timeout_seconds": drain_mod.DEFAULT_DRAIN_TIMEOUT_S,
        "retry_after_seconds": drain_mod.DEFAULT_RETRY_AFTER_S,
    }

    # The eager coordinator construction at import time must survive it too.
    monkeypatch.setitem(
        config_loader.CONFIG,
        "shutdown",
        {"drain_timeout_seconds": huge, "retry_after_seconds": huge},
    )
    drain_mod.set_coordinator(None)
    try:
        coordinator = drain_mod.get_coordinator()
        assert coordinator.drain_timeout_s == drain_mod.DEFAULT_DRAIN_TIMEOUT_S
        assert coordinator.retry_after_s == drain_mod.DEFAULT_RETRY_AFTER_S
    finally:
        drain_mod.set_coordinator(None)
