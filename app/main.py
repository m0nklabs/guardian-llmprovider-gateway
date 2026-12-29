import asyncio
import ipaddress
import json
import logging
import os
import pathlib
import sys
import time

import uvicorn

# Load .env file early — before any module that reads environment variables
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

_ENV_FILE = pathlib.Path(__file__).parent.parent / ".env"
if _ENV_FILE.exists():
    _ENV_FILE.chmod(0o600)
load_dotenv(_ENV_FILE)

from app.config_loader import REALTIME_MAX_MESSAGE_BYTES_LIMIT
from app.gateway import admin_api as _admin_api
from app.proxy import admission as _admission
from app.proxy import drain as _drain
from app.proxy.auth import (
    _token_fingerprint,
    generate_api_key,
    load_api_keys,
    verify_api_key,
)
from app.proxy.server import (
    app as proxy_app,
)
from app.proxy.server import (
    cloud_rate_limiter,
    get_gpu_metrics,
    get_model_size,
    inference_queue,
    provider_registry,
)
from app.proxy.server import (
    state as proxy_state,
)
from app.scheduler.manager import (
    SchedulerManager,
)

# Configure logging
_LOG_FILE = pathlib.Path("guardian.log")
_LOG_FILE.touch(exist_ok=True)
_LOG_FILE.chmod(0o600)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(_LOG_FILE),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger("Guardian")

#: How often the shutdown watcher asks uvicorn whether a stop was requested.
#: See ``GuardianService._watch_for_shutdown`` for why this is a poll and not a
#: signal handler; 50 ms keeps the shed of queued work effectively immediate.
SHUTDOWN_POLL_INTERVAL_S = 0.05

# G1-02: no provider credential may reach the log at any level. The filter
# scrubs registered secrets (config/env-derived) and Bearer/api-key shapes from
# every record that reaches a handler.
from app.log_safety import (  # noqa: E402 - after basicConfig by design
    install_secret_redaction,
    register_configured_secrets,
)

install_secret_redaction()
register_configured_secrets()


def _configure_static_mount(application: FastAPI, static_dir: pathlib.Path) -> None:
    if static_dir.is_dir():
        application.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
        return

    logger.warning("Static UI directory %s is missing; skipping /static mount", static_dir)


# Main App (UI + API)
app = FastAPI()

# G1-03 admission: the same request-body bound as the proxy surface, so an
# oversized upload cannot bypass it by arriving on :11437.
_admission.install_body_limit(app)

# Serve UI
_configure_static_mount(app, pathlib.Path("app/ui/static"))

@app.get("/")
async def read_index():
    return FileResponse("app/ui/index.html")

@app.get("/favicon.ico")
async def favicon():
    # Return empty 1x1 GIF to suppress 404
    from fastapi.responses import Response
    return Response(content=b'\x47\x49\x46\x38\x39\x61\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff\x21\xf9\x04\x01\x00\x00\x00\x00\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02\x44\x01\x00\x3b', media_type="image/gif")

@app.get("/api/stats")
async def get_stats(_client_id: str = Depends(verify_api_key)):
    # VRAM — structural rule: nvidia-smi never runs on the event loop
    # (this handler is polled by the dashboard; a sync call here stalls ALL
    # routes including cloud streams).
    vram = await asyncio.to_thread(get_gpu_metrics)
    queue_status = inference_queue.get_status()
    
    # Active Models
    active_models = list(proxy_state.scheduler.active_counts.keys())
    
    # Cached Models
    cached_models = []
    for model, timestamp in proxy_state.last_used.items():
        cached_models.append({
            "name": model,
            "size_mb": get_model_size(model),
            "last_used": timestamp
        })
    cached_models.sort(key=lambda x: x["last_used"], reverse=True)

    api_usage = proxy_state.api_usage.snapshot() if hasattr(proxy_state, "api_usage") else {
        "summary": {
            "started_at": None,
            "uptime_seconds": 0,
            "total_requests": 0,
            "total_errors": 0,
            "error_rate_pct": 0.0,
            "unauthenticated_requests": 0,
            "streaming_requests": 0,
            "unique_clients": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "total_request_bytes": 0,
            "total_response_bytes": 0,
            "average_duration_ms": 0.0,
            "requests_last_5m": 0,
            "requests_last_hour": 0,
            "active_requests_count": 0,
            "active_streaming_requests": 0,
            "requests_per_minute": 0.0,
        },
        "active_requests": [],
        "top_clients": [],
        "top_endpoints": [],
        "recent_requests": [],
    }
    
    return {
        "vram": vram,
        "active_models": active_models,
        "queue_size": queue_status.get("queue_length", 0),
        "queue_status": queue_status,
        "optimized_count": 0,
        "cached_models": cached_models,
        "records": [],
        "api_usage": api_usage,
        "cloud_rate_limits": cloud_rate_limiter.get_summary(),
    }


def _read_benchmark_state(data_dir: str = "data") -> dict:
    state_path = pathlib.Path(data_dir) / "benchmark_state.json"
    if not state_path.exists():
        return {"completed": [], "queue": [], "state_file": str(state_path), "state_mtime": None}

    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return {"completed": [], "queue": [], "state_file": str(state_path), "state_mtime": None}

    completed = raw.get("completed", []) if isinstance(raw, dict) else []
    queue = raw.get("queue", []) if isinstance(raw, dict) else []
    try:
        mtime = state_path.stat().st_mtime
    except Exception:
        mtime = None

    return {
        "completed": completed,
        "queue": queue,
        "state_file": str(state_path),
        "state_mtime": mtime,
    }


@app.get("/api/benchmark")
async def get_benchmark_summary(_client_id: str = Depends(verify_api_key)):
    state = _read_benchmark_state("data")
    completed = state.get("completed", [])
    queue = state.get("queue", [])

    def _safe_float(value, default: float = 0.0) -> float:
        try:
            return float(value)
        except Exception:
            return default

    def _get_timestamp(row: dict) -> str:
        ts = row.get("timestamp")
        return ts if isinstance(ts, str) else ""

    last_completed = None
    if completed:
        last_completed = max(completed, key=_get_timestamp)

    # Best TPS per model (computed from completed list)
    best_by_model: dict[str, dict] = {}
    for row in completed:
        if not isinstance(row, dict) or not row.get("success"):
            continue
        config = row.get("config") or {}
        model = config.get("model")
        if not isinstance(model, str) or not model:
            continue
        tps = _safe_float(((row.get("metrics") or {}).get("tps")), 0.0)

        current_best = best_by_model.get(model)
        if current_best is None or tps > _safe_float(current_best.get("best_tps"), 0.0):
            best_by_model[model] = {
                "model": model,
                "best_tps": tps,
                "ctx": config.get("ctx"),
                "batch": config.get("batch"),
                "timestamp": row.get("timestamp"),
            }

    best_list = sorted(best_by_model.values(), key=lambda x: _safe_float(x.get("best_tps"), 0.0), reverse=True)

    return {
        "is_running": False,
        "state_file": state.get("state_file"),
        "state_mtime": state.get("state_mtime"),
        "state_mtime_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(state["state_mtime"])) if state.get("state_mtime") else None,
        "completed_count": len(completed),
        "queue_count": len(queue) if isinstance(queue, list) else 0,
        "last_completed": {
            "id": last_completed.get("id"),
            "timestamp": last_completed.get("timestamp"),
            "success": last_completed.get("success"),
            "model": (last_completed.get("config") or {}).get("model"),
            "ctx": (last_completed.get("config") or {}).get("ctx"),
            "batch": (last_completed.get("config") or {}).get("batch"),
            "tps": _safe_float(((last_completed.get("metrics") or {}).get("tps")), 0.0),
            "peak_vram": (last_completed.get("metrics") or {}).get("peak_vram"),
        } if isinstance(last_completed, dict) else None,
        "best_by_model": best_list,
    }


@app.post("/api/benchmark/start")
async def start_benchmark(_client_id: str = Depends(verify_api_key)):
    raise HTTPException(status_code=410, detail="Legacy BenchmarkSuite is disabled")


@app.post("/api/benchmark/stop")
async def stop_benchmark(_client_id: str = Depends(verify_api_key)):
    raise HTTPException(status_code=410, detail="Legacy BenchmarkSuite is disabled")


# ── Cloud LLM Router Admin API (Bearer-auth required — dashboard bound to 127.0.0.1) ───


@app.get("/api/keys")
async def list_api_keys_ui(_client_id: str = Depends(verify_api_key)):
    """List all Guardian API keys."""
    keys = load_api_keys()
    result = []
    for token, data in keys.items():
        result.append({
            "key_fingerprint": _token_fingerprint(token),
            "name": data.get("name"),
            "created_at": data.get("created_at"),
        })
    result.sort(key=lambda x: x.get("created_at", 0), reverse=True)
    return {"keys": result}


@app.post("/api/keys")
async def create_api_key_ui(request: Request, _client_id: str = Depends(verify_api_key)):
    """Generate a new Guardian API key. Body: {"name": "my-app"}.

    G1-01: the minting rule (B-08) is shared with the proxy surface — the new
    key inherits the minting key's declared scopes and its
    ``cloud_gateway_access`` and can never exceed them. See
    ``docs/decisions/G1-01-privilege-scopes.md``.
    """
    body = await request.json()
    name = str(body.get("name", "")).strip()
    if not name:
        name = f"key-{len(load_api_keys()) + 1}"
    prefix = body.get("prefix")
    requested_metadata = body.get("metadata")
    metadata = dict(requested_metadata) if isinstance(requested_metadata, dict) else {}
    metadata.setdefault("client", name)
    grant = _admin_api.resolve_mint_grant(
        request,
        metadata,
        body.get("cloud_gateway_access"),
        source="dashboard",
    )
    try:
        api_key = generate_api_key(
            name,
            metadata=grant.metadata,
            prefix=prefix,
            cloud_gateway_access=grant.cloud_gateway_access,
        )
    except ValueError as exc:
        # Same translation on the dashboard surface: an underivable prefix is a
        # client error, not a server error (guardian#231, PR-Piet finding).
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "api_key": api_key,
        "key_fingerprint": _token_fingerprint(api_key),
        "name": name,
        "scopes": grant.metadata.get("scopes"),
        "cloud_gateway_access": grant.cloud_gateway_access,
    }


@app.get("/api/cloud/providers")
async def list_providers_ui(_client_id: str = Depends(verify_api_key)):
    providers = []
    for p in provider_registry.get_enabled_providers():
        providers.append({"name": p.name, "configured": p.is_configured, "models": p.models})
    return {"providers": providers}


@app.get("/api/cloud/catalog")
async def list_cloud_catalog_ui(_client_id: str = Depends(verify_api_key)):
    """Return the current dynamic cloud catalog state (per provider).

    Delegates to :func:`app.gateway.admin_api.list_cloud_catalog` — the single
    implementation of this payload.  The dashboard UI is served by THIS app
    (port 11437) while the API is served by ``app.proxy.server`` (11436), so a
    local copy here silently diverged: it kept returning only
    ``name/configured/model_count/addresses/last_fetch`` and the model catalog
    view never received the enriched ``models`` array it renders.  One
    implementation, one payload, both ports.
    """
    return await _admin_api.list_cloud_catalog(_client_id)


@app.post("/api/cloud/catalog/refresh")
async def refresh_cloud_catalog_ui(_client_id: str = Depends(verify_api_key)):
    """Force a refresh of every configured provider's dynamic cloud catalog.

    Delegates to :func:`app.gateway.admin_api.refresh_cloud_catalog` for the same
    reason as the listing route above: one implementation, and it also refreshes
    the cross-provider reference catalog so a manual refresh makes the metadata
    gap filling immediately visible.
    """
    return await _admin_api.refresh_cloud_catalog(_client_id)


def _host_from_env(raw: str | None, name: str, default: str) -> str:
    """Parse a listener bind address from the environment.

    ``None`` or an empty value means "unset" and yields ``default``; anything
    else must be an IPv4 address, or startup fails loudly instead of binding
    something unintended.
    """
    if raw is None or raw.strip() == "":
        return default
    try:
        address = ipaddress.ip_address(raw.strip())
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a valid IPv4 address") from exc
    if address.version != 4:
        raise RuntimeError(f"{name} must be a valid IPv4 address")
    return str(address)


def _port_from_env(raw: str | None, name: str, default: int) -> int:
    """Parse a listener port from the environment.

    ``None`` means "unset" and yields ``default``; anything else must be a valid
    TCP port or startup fails loudly instead of binding something unintended.
    """
    if raw is None:
        return default
    try:
        port = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a valid TCP port") from exc
    if not 1 <= port <= 65535:
        raise RuntimeError(f"{name} must be between 1 and 65535")
    return port


class GuardianService:
    def __init__(self):
        self.scheduler = SchedulerManager()
        # The listener defaults to 11434; TLS deployments can bind a private port.
        tls_certfile = os.environ.get("GUARDIAN_TLS_CERTFILE")
        tls_keyfile = os.environ.get("GUARDIAN_TLS_KEYFILE")
        if bool(tls_certfile) != bool(tls_keyfile):
            raise RuntimeError(
                "GUARDIAN_TLS_CERTFILE and GUARDIAN_TLS_KEYFILE must be set together"
            )

        proxy_host = "0.0.0.0"
        proxy_port = 11434
        if tls_certfile and tls_keyfile:
            proxy_host = os.environ.get("GUARDIAN_TLS_HOST", proxy_host).strip()
            if not proxy_host:
                raise RuntimeError("GUARDIAN_TLS_HOST must not be empty when TLS is enabled")
            tls_port_value = os.environ.get("GUARDIAN_TLS_PORT", str(proxy_port))
            try:
                proxy_port = int(tls_port_value)
            except ValueError as exc:
                raise RuntimeError("GUARDIAN_TLS_PORT must be a valid TCP port") from exc
            if not 1 <= proxy_port <= 65535:
                raise RuntimeError("GUARDIAN_TLS_PORT must be between 1 and 65535")
        else:
            # Plain-HTTP listener: env-overridable so a staging instance, a
            # blue/green restart or a smoke test never has to claim the
            # production port. This mirrors GUARDIAN_UI_PORT, which got the
            # same override for the same reason; TLS above keeps its own pair
            # and is deliberately untouched by these.
            proxy_host = os.environ.get("GUARDIAN_PROXY_HOST", proxy_host).strip()
            if not proxy_host:
                raise RuntimeError("GUARDIAN_PROXY_HOST must not be empty")
            proxy_port = _port_from_env(
                os.environ.get("GUARDIAN_PROXY_PORT"), "GUARDIAN_PROXY_PORT", proxy_port
            )

        proxy_config_options = {
            "host": proxy_host,
            "port": proxy_port,
            "log_level": "info",
            "ws_max_size": REALTIME_MAX_MESSAGE_BYTES_LIMIT,
        }
        if tls_certfile and tls_keyfile:
            proxy_config_options.update(
                ssl_certfile=tls_certfile,
                ssl_keyfile=tls_keyfile,
            )
            logger.info("Guardian API TLS enabled on %s:%s", proxy_host, proxy_port)

        # Graceful shutdown (layer 1): the coordinator bounds how long an
        # already-admitted request may finish.  uvicorn's own
        # `timeout_graceful_shutdown` is only the backstop — the coordinator
        # terminates and logs each request it knows about first, so this timeout
        # exists for a connection nothing tracks.
        self.shutdown_coordinator = _drain.get_coordinator()
        # Backstop only (the coordinator terminates and logs each request first).
        # Budget: the drain window plus exactly three `TERMINATION_GRACE_S` wait
        # phases — queue-cancel unwinding, the gate's termination, and the
        # last-resort force-cancel — each ONE deadline for the whole batch, so the
        # total does not grow with the number of stragglers.  +5 s covers the poll
        # granularity (uvicorn's loop 0.1 s, ours 0.05 s) and scheduling slack.
        # 25 + 3x2 + 5 = 36 s; the capture writer's own stop (<=10 s) happens in
        # the lifespan shutdown after this wait, so the whole stop stays inside
        # systemd's 90 s TimeoutStopSec.
        self.graceful_shutdown_timeout = (
            self.shutdown_coordinator.drain_timeout_s
            + 3 * _drain.TERMINATION_GRACE_S
            + 5.0
        )
        self.proxy_config = uvicorn.Config(
            proxy_app,
            timeout_graceful_shutdown=self.graceful_shutdown_timeout,
            **proxy_config_options,
        )
        self.proxy_server = uvicorn.Server(self.proxy_config)

        # Dashboard/UI listener: 11437 by default, env-overridable so a test or
        # parallel instance never has to fight the production port.
        self.ui_port = _port_from_env(
            os.environ.get("GUARDIAN_UI_PORT"), "GUARDIAN_UI_PORT", 11437
        )
        # Bind address of the dashboard, configurable for the same reason the
        # proxy host is: a headless install answers on loopback only, while a
        # LAN or container deployment needs 0.0.0.0. Loopback stays the default.
        self.ui_host = _host_from_env(
            os.environ.get("GUARDIAN_UI_HOST"), "GUARDIAN_UI_HOST", "127.0.0.1"
        )

        self.scheduler_task = None
        self.proxy_task = None
        self.ui_task = None
        self.ui_server = None
        self.shutdown_watch_task = None

    def _ui_config(self, app):
        """Build the dashboard's uvicorn config without starting a listener.

        Kept separate from ``start()`` so a test can assert which host and port
        the dashboard actually receives: a passing ``ui_host`` attribute proves
        nothing if the wiring later goes back to a hardcoded loopback address.
        """
        return uvicorn.Config(
            app,
            host=self.ui_host,
            port=self.ui_port,
            log_level="info",
            timeout_graceful_shutdown=self.graceful_shutdown_timeout,
        )

    async def start(self):
        logger.info("Starting Llama Server Guardian...")
        
        # Expose internals to UI app
        app.state.scheduler = self.scheduler
        
        # Start Proxy Server
        self.proxy_task = asyncio.create_task(self.proxy_server.serve())
        
        # Start Scheduler
        self.scheduler_task = asyncio.create_task(self.scheduler.run_loop())
        
        # Start UI Server (port from GUARDIAN_UI_PORT, default 11437; host from
        # GUARDIAN_UI_HOST, default 127.0.0.1)
        ui_config = self._ui_config(app)
        self.ui_server = uvicorn.Server(ui_config)
        self.ui_task = asyncio.create_task(self.ui_server.serve())

        # Turn "a stop was requested" into a bounded drain (see the watcher).
        self.shutdown_watch_task = asyncio.create_task(self._watch_for_shutdown())

        await asyncio.gather(
            self.proxy_task,
            self.scheduler_task,
            self.ui_task,
        )

    async def _watch_for_shutdown(self) -> None:
        """Start the drain as soon as uvicorn is asked to stop.

        Guardian deliberately does **not** install its own SIGTERM handler.
        ``uvicorn.Server`` owns the signal: its handler only flips
        ``Server.should_exit``, and the two servers this process runs hand the
        signal to each other through ``capture_signals``' restore-and-re-raise.
        Re-registering SIGTERM here would mean fighting that chain for a gain of
        milliseconds, and it would change how the process exits — which
        ``scripts/smoke_boot.py`` and the operator's muscle memory both depend on.
        Watching the flag instead leaves the signal path untouched and makes the
        trigger observable (and testable) without signalling the test process.
        """
        servers = [server for server in (self.proxy_server, self.ui_server) if server is not None]
        while not self.shutdown_coordinator.draining:
            if any(server.should_exit for server in servers):
                # Observe only: never set `should_exit` on the other listener.
                # uvicorn's `handle_exit` reads "should_exit and the signal is
                # SIGINT" as a SECOND Ctrl-C and sets `force_exit`, which makes
                # `Server.shutdown()` skip the lifespan shutdown — i.e. we would
                # lose the capture WAL flush and the pid-file cleanup on every
                # Ctrl-C.  Pre-arming the other listener turns uvicorn's own
                # restore-and-re-raise into exactly that second delivery.  The
                # stop reaches the second listener the way it always did (uvicorn
                # restores the previous handler and re-raises the captured
                # signal), and the drain itself is process-wide, so it does not
                # need both listeners to have noticed.
                self.shutdown_coordinator.begin(reason="server should_exit")
                break
            await asyncio.sleep(SHUTDOWN_POLL_INTERVAL_S)
        # The drain window is the bound; nothing here waits past it.  The
        # process still exits the way it always did (uvicorn finishes, then the
        # captured signal is re-raised), so this watcher never owns the exit.
        await self.shutdown_coordinator.wait_closed()

    def stop(self):
        logger.info("Stopping Guardian...")
        if self.proxy_task:
            self.proxy_task.cancel()
        if self.scheduler_task:
            self.scheduler_task.cancel()

# ── Metadata-only audit (G1-03 part 2) ────────────────────────────────
# Same record shape as the proxy surface; ``surface="dashboard"`` tells the two
# apart. Installed below the route definitions so the handler line numbers
# pinned in docs/G0_ENDPOINT_AUTH_MATRIX.md stay valid (the stack is built at
# startup).
from app.proxy import audit as _audit  # noqa: E402 - deliberate late import

_audit.install(app, surface="dashboard")


if __name__ == "__main__":
    service = GuardianService()
    try:
        asyncio.run(service.start())
    except KeyboardInterrupt:
        service.stop()
