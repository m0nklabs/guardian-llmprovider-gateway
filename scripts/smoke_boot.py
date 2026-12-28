#!/usr/bin/env python3
"""Boot smoke test for guardian-llmprovider-gateway.

``scripts/pre_restart_check.py`` proves compilation, undefined names, call
signatures and the pytest suite — but it never proves the code **starts**.
Import-time configuration errors, a missing dependency, a broken listener
configuration and a failing lifespan all pass a fully green gate and only
surface after ``systemctl restart``, when the agent's own model traffic is
already gone.  That gap was closed by hand on 2026-11-28; this script is the
reusable form of that manual recipe.

It boots a **throwaway instance** beside production:

1. ``tempfile.mkdtemp()`` is the instance root: ``config/``, ``data/``,
   ``slots/`` and ``models/`` are created there and the repo's
   ``config/*.yaml`` + ``config/providers/*.yaml`` are copied in (never the
   live key store — see :data:`SECRET_CONFIG_NAMES`).  One deliberate edit is
   made to that copy: the idle-window service-stop list is blanked, because
   the booted scheduler would otherwise ``sudo systemctl stop`` production
   services (see below).
2. The child gets a small environment: ``GUARDIAN_LLMPROVIDER_GATEWAY_ROOT``,
   ``GUARDIAN_PROXY_HOST=127.0.0.1``, a free ``GUARDIAN_PROXY_PORT`` and
   ``GUARDIAN_UI_PORT``, ``GUARDIAN_LLMPROVIDER_GATEWAY_SLOTS_DIR`` and
   ``MODELS_DIR`` — all inside the throwaway root.
3. ``python -m app.main`` runs as a subprocess (cwd = the throwaway root, so
   its relative runtime writes land there and never in the checkout) and is
   polled until the proxy port accepts connections, bounded by ``--timeout``.
4. ``GET /v1/models`` **without** a key must answer ``401``: authentication has
   to be enforced on a freshly booted instance, not only after live traffic.
5. ``SIGTERM``, a bounded wait for the graceful shutdown marker, then the
   throwaway root is removed.
6. **Post-condition, on every exit path including a failed boot:** the child's
   log is scanned for the literal strings ``app/`` writes when it switches the
   backend, stops or starts a systemd unit, frees GPU memory or kills a port
   holder.  Any hit fails the run.  An environment flag is policy; this is the
   proof.

Exit codes: ``0`` every check passed, ``1`` a check failed (the reason and the
child's log tail are printed), ``2`` refused to run for safety (a live root or
a production port).

What the child is deliberately kept away from — and how that is *proven*:

* **The shared backend.**  The child gets ``GUARDIAN_STARTUP_ADOPT_ONLY=1`` so
  startup may adopt a live backend or abstain, but never force-switch it.
  Mind the divergence: the repo template
  ``deploy/systemd/guardian-llmprovider-gateway.service:18`` sets that
  variable, but the **installed** unit on this host does not — it was
  deliberately removed (``docs/ARCHIVED_HANDOFFS.md:637``), so production's
  startup-heal is fully active and production itself carries no such
  protection.  This script sets it for its own child because a smoke test must
  never switch the shared backend, not because the deployment already does.
* **The idle-window stop list.**  ``app/scheduler/manager.py`` stops every
  service in ``services_to_stop`` as soon as it enters maintenance mode, which
  it evaluates on the first loop iteration — inside the configured window a
  smoke boot would ``sudo systemctl stop`` production services.  The throwaway
  copy's list is blanked and the removed names are printed.
* **The production listener.**  ``GUARDIAN_TLS_*`` is stripped from the child
  environment: TLS takes precedence over ``GUARDIAN_PROXY_HOST``/
  ``GUARDIAN_PROXY_PORT`` in ``app/main.py``, so a TLS pair inherited from the
  operator's shell would move the child onto the production TLS port 11435.
* **Why the post-condition is not theoretical.**  On 2026-11-29 a manual probe
  of this recipe (before either guard existed) ran
  ``sudo systemctl stop llama-server`` at 06:05:42 — journal:
  ``flip : PWD=/tmp/smokeprobe-… ; COMMAND=/usr/bin/systemctl stop
  llama-server`` — and stopped a production unit.  A green smoke test must be
  able to show it did not do that again.

Usage:
    ./venv/bin/python scripts/smoke_boot.py
    ./venv/bin/python scripts/smoke_boot.py --timeout 120 --keep
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import importlib.util
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import threading
import sys
import tempfile
import time
from typing import Callable, Iterator, Mapping, Sequence

import yaml

#: The tree this script lives in: the code that is booted.  Only read.
REPO = pathlib.Path(__file__).resolve().parent.parent

#: The documented production checkout (``AGENTS.md``), i.e. the tree the
#: systemd unit runs; same constant as ``scripts/prepare_deployment.py``.  It is
#: the thing this script must never point an instance at, so it is named here
#: rather than discovered.
LIVE_CHECKOUT = pathlib.Path("/home/flip/guardian-llmprovider-gateway")

#: Ports a smoke instance must never bind, with the reason for the operator.
PRODUCTION_PORT_ROLES = {
    11434: "public API (nginx protocol mux)",
    11435: "Guardian TLS loopback",
    11436: "nginx plain-HTTP loopback",
    11437: "dashboard",
    11440: "llama-server backend",
}
PRODUCTION_PORTS = frozenset(PRODUCTION_PORT_ROLES)

#: Environment variables naming a TLS listener pair; stripped from the child
#: because a TLS pair outranks the plain-HTTP overrides (``app/main.py``).
TLS_ENV_NAMES = (
    "GUARDIAN_TLS_CERTFILE",
    "GUARDIAN_TLS_KEYFILE",
    "GUARDIAN_TLS_HOST",
    "GUARDIAN_TLS_PORT",
)

#: Secret stores never copied into a throwaway root.  The instance needs no
#: keys at all (an unauthenticated request must get 401 regardless), so copying
#: real API keys into /tmp would buy nothing and risk a lot.
SECRET_CONFIG_NAMES = frozenset(
    {"guardian.keys.yaml", "guardian_apikeys.yaml", "api_keys.json"}
)

#: Directories the app resolves under its root (``app/paths.py``).
ROOT_SUBDIRS = ("config", "config/providers", "data", "slots", "models")

ROOT_PREFIX = "guardian-smoke-"
LOG_NAME = "smoke-boot.log"
PROXY_HOST = "127.0.0.1"
MODELS_PATH = "/v1/models"
UNAUTHENTICATED_STATUS = 401

DEFAULT_TIMEOUT_S = 60.0
SHUTDOWN_TIMEOUT_S = 15.0
POLL_INTERVAL_S = 0.1
HTTP_TIMEOUT_S = 10.0

#: ``global.settings.yaml`` key the scheduler walks with ``sudo systemctl
#: stop`` when the idle window opens (``app/scheduler/manager.py``).
MAINTENANCE_STOP_KEY = "services_to_stop"

#: Literal strings ``app/`` emits only when it switched the shared backend,
#: stopped or started a systemd unit, freed GPU memory or killed a port holder.
#: Every entry is verified in the source (the comment names the module and the
#: function/line that emits it) rather than guessed.  Read-only backend probes
#: such as ``GET http://127.0.0.1:11440/health`` happen on every healthy boot
#: and are deliberately NOT markers.
#:
#: Lesson (#150): a marker must be emitted *when* the action happens, never as
#: an announcement before or after it.  ``Entering Maintenance Mode`` and
#: ``Exiting Maintenance Mode`` were markers until #150, although the scheduler
#: logs them on every weekday 04:00-11:00 UTC window even when
#: ``services_to_stop`` is blanked; they proved nothing and failed the guard
#: every weekday morning.  ``tests/unit/test_smoke_boot.py`` pins the list
#: against the scheduler source so an announcement marker cannot come back.
BACKEND_CONTACT_MARKERS = (
    # app/engine/manager.py:883 — switch_model start
    "Switching from",
    # app/engine/manager.py:750,755 — startup_check force-switch outcome
    "Startup forced switch",
    # app/engine/manager.py:991,994 — unload, right after `sudo systemctl stop llama-server`
    "Unloading model",
    "llama-server stopped",
    # app/engine/manager.py:1227,1282,1286 — _free_gpu_memory / _request_comfyui_free
    "Requesting GPU memory release",
    "ComfyUI released GPU memory",
    "ComfyUI /free returned",
    # app/scheduler/manager.py:440-442 — manage_service, around the real
    # `sudo systemctl` call.  The announcements `Entering Maintenance Mode
    # (Idle Window)` / `Exiting Maintenance Mode` (enter_maintenance_mode:367,
    # exit_maintenance_mode:372) are deliberately NOT markers (#150).
    "Stopping service:",
    "Starting service:",
    "Successfully stopped",
    "Successfully started",
    # app/proxy/process.py:368,381 — stop_stale_guardian_listener SIGTERM/SIGKILL
    "Terminating stale Guardian listener",
    "sending SIGKILL",
    # Any `sudo systemctl` attempt, including the failure message that quotes
    # the argv (app/scheduler/manager.py manage_service/run_systemctl_sync,
    # app/engine/manager.py).
    "systemctl",
)

#: Findings printed in full before the list is abbreviated.
MAX_REPORTED_FINDINGS = 10

#: Written by ``uvicorn`` when a listener shut down gracefully; its absence
#: after SIGTERM means the child died mid-shutdown.
GRACEFUL_MARKER = "Application shutdown complete"

#: ``uvicorn`` restores the previous handler and re-raises the captured signal
#: after a graceful shutdown, so SIGTERM ends the process *by signal*
#: (``-15``) and only an interactive SIGINT path exits ``0``.
GRACEFUL_RETURNCODES = (0, -signal.SIGTERM)

#: ``wait_until`` outcomes.
READY = "ready"
CHILD_EXITED = "child-exited"
TIMEOUT = "timeout"

#: Modules the booted app imports; checked in the parent so a wrong interpreter
#: fails with a one-line message instead of a 60 s timeout.
REQUIRED_MODULES = ("uvicorn", "fastapi", "httpx", "yaml", "dotenv")

#: Verdicts; ``[PASS]``/``[FAIL]`` lines sit next to the pre-restart gate's.
PASS = "PASS"
FAIL = "FAIL"
NOTE = "NOTE"


def check_line(status: str, name: str, detail: str) -> str:
    """One operator-readable verdict line."""
    return f"[{status}] {name} — {detail}"


# ── Pure helpers (covered by tests/unit/test_smoke_boot.py) ────────────


def find_free_port(host: str = PROXY_HOST, *, avoid: Sequence[int] = ()) -> int:
    """Return a port that was free on *host* a moment ago.

    Bind ``('127.0.0.1', 0)``, read the kernel-assigned port, close.  There is a
    small race: between the ``close()`` and the child's ``bind()`` another
    process may claim the port.  Retrying inside the script would hide that, so
    the boot failure it causes is reported with the child's log tail instead.
    """
    for _ in range(len(avoid) + 1):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((host, 0))
            port = sock.getsockname()[1]
        finally:
            sock.close()
        if port not in avoid:
            return port
    raise RuntimeError(f"could not find a free port on {host} outside {tuple(avoid)}")


def resolve_inherited_root(env: Mapping[str, str]) -> pathlib.Path | None:
    """Return the root the caller's environment would hand an instance, if any."""
    raw = (env.get("GUARDIAN_LLMPROVIDER_GATEWAY_ROOT") or "").strip()
    return pathlib.Path(raw).expanduser() if raw else None


def root_refusal(
    root: pathlib.Path | str | None,
    *,
    live_checkout: pathlib.Path = LIVE_CHECKOUT,
) -> str | None:
    """Return why *root* must not host a smoke instance, or ``None`` when it may.

    The script always builds its own throwaway root, so this is a guard against
    an inherited root that names the live installation: an instance rooted there
    reads the live ``config/`` (real API keys) and, if cleanup ever failed,
    writes into ``data/capture`` of the running deployment.  Refusing explains
    that instead of silently testing the wrong tree.
    """
    if root is None:
        return None
    candidate = pathlib.Path(root).expanduser().resolve()
    live = pathlib.Path(live_checkout).expanduser().resolve()
    if candidate != live and not candidate.is_relative_to(live):
        return None
    return (
        f"GUARDIAN_LLMPROVIDER_GATEWAY_ROOT points at the live installation "
        f"{live} — the tree the systemd unit runs. A smoke instance rooted there "
        f"would read the live config/ (real API keys) and, if cleanup ever failed, "
        f"write into data/capture of the running deployment. This script always "
        f"uses its own throwaway root, so unset the variable and re-run."
    )


def port_refusal(
    proxy_port: int,
    ui_port: int,
    *,
    production_ports: Mapping[int, str] = PRODUCTION_PORT_ROLES,
) -> str | None:
    """Return why this listener pair must not be used, or ``None``."""
    if proxy_port == ui_port:
        return (
            f"proxy and UI port are both {proxy_port}; the dashboard listener "
            f"would collide with the API listener"
        )
    for role, port in (("proxy", proxy_port), ("UI", ui_port)):
        if port in production_ports:
            return (
                f"the {role} port {port} belongs to production "
                f"({production_ports[port]}); pass a free port instead"
            )
    return None


def list_config_sources(repo: pathlib.Path) -> list[pathlib.Path]:
    """Return the repo's deployable YAML config files, secret stores excluded."""
    sources = [
        src
        for src in sorted((repo / "config").glob("*.yaml"))
        if src.name not in SECRET_CONFIG_NAMES
    ]
    providers = repo / "config" / "providers"
    if providers.is_dir():
        sources += [
            src
            for src in sorted(providers.glob("*.yaml"))
            if src.name not in SECRET_CONFIG_NAMES
        ]
    return sources


def copy_config(repo: pathlib.Path, config_dir: pathlib.Path) -> list[str]:
    """Copy the repo's YAML config into *config_dir*; return the copied names.

    The working-tree copies are used on purpose: the smoke test should boot the
    config an operator is about to deploy, including a local delta.  Secret
    stores (:data:`SECRET_CONFIG_NAMES`) stay behind.
    """
    copied: list[str] = []
    for src in list_config_sources(repo):
        relative = src.relative_to(repo / "config")
        target = config_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        copied.append(relative.as_posix())
    return copied


def make_temp_root(
    repo: pathlib.Path,
    *,
    parent: pathlib.Path | None = None,
) -> tuple[pathlib.Path, list[str]]:
    """Create the throwaway instance root and copy the config into it."""
    root = pathlib.Path(tempfile.mkdtemp(prefix=ROOT_PREFIX, dir=parent))
    for sub in ROOT_SUBDIRS:
        (root / sub).mkdir(parents=True, exist_ok=True)
    try:
        return root, copy_config(repo, root / "config")
    except BaseException:
        # A signal or a copy failure inside this window would otherwise leave a
        # root that no finally owns yet — and main() would then report a cleanup
        # that never happened. BaseException so an interrupt is covered too.
        shutil.rmtree(root, ignore_errors=True)
        raise


def neutralize_maintenance_stops(config_dir: pathlib.Path) -> list[str]:
    """Blank the idle-window stop list in the *throwaway* config copy.

    ``SchedulerManager`` reads ``services_to_stop`` from
    ``global.settings.yaml`` and, on the first loop iteration of the idle
    window, runs ``sudo systemctl stop <service>`` for each entry
    (``app/scheduler/manager.py``).  A smoke boot on a weekday morning would
    therefore stop production services, so the copy is neutralised; the repo's
    own config is never written.  Returns the service names that were removed,
    which the caller prints so the divergence is visible, not silent.
    """
    path = config_dir / "global.settings.yaml"
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return []
    if not isinstance(document, dict):
        return []
    stops = document.get(MAINTENANCE_STOP_KEY)
    if not isinstance(stops, list) or not stops:
        return []
    removed = [str(entry) for entry in stops]
    document[MAINTENANCE_STOP_KEY] = []
    path.write_text(
        yaml.safe_dump(document, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return removed


#: Path-bearing variables the smoke child owns; everything else in those
#: namespaces is dropped so an inherited value cannot redirect the child.
_CHILD_OWNED_ENV = frozenset({
    "GUARDIAN_LLMPROVIDER_GATEWAY_ROOT",
    "GUARDIAN_LLMPROVIDER_GATEWAY_SLOTS_DIR",
    "GUARDIAN_STARTUP_ADOPT_ONLY",
    "GUARDIAN_PROXY_HOST",
    "GUARDIAN_PROXY_PORT",
    "GUARDIAN_UI_PORT",
    "MODELS_DIR",
})


def child_environment(
    root: pathlib.Path,
    repo: pathlib.Path,
    proxy_port: int,
    ui_port: int,
    *,
    base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return the environment for the smoke child.

    *root* is always the throwaway root — no inherited root is passed through —
    and every path the app resolves comes from it.
    """
    env = dict(os.environ if base is None else base)
    for name in TLS_ENV_NAMES:
        env.pop(name, None)
    # app/paths.py resolves REPO_ROOT, SLOTS_DIR, MODELS_DIR, LLAMA_CPP_OFFICIAL_ROOT
    # and LLAMA_SERVER_BINARY from the environment; the script sets the first
    # three from the throwaway root, so an inherited value of the last two would
    # point the child at the live installation's binary. Drop every path-bearing
    # variable we do not set ourselves, so the child's environment is fully
    # determined by this script rather than by the operator's shell.
    for name in [n for n in env if n.startswith(("GUARDIAN_LLMPROVIDER_", "LLAMA_")) or n == "MODELS_DIR"]:
        if name not in _CHILD_OWNED_ENV:
            env.pop(name, None)
    env["GUARDIAN_LLMPROVIDER_GATEWAY_ROOT"] = str(root)
    env["GUARDIAN_PROXY_HOST"] = PROXY_HOST
    env["GUARDIAN_PROXY_PORT"] = str(proxy_port)
    env["GUARDIAN_UI_PORT"] = str(ui_port)
    env["GUARDIAN_LLMPROVIDER_GATEWAY_SLOTS_DIR"] = str(root / "slots")
    env["MODELS_DIR"] = str(root / "models")
    # Startup may adopt or abstain, never force-switch the shared backend.
    env["GUARDIAN_STARTUP_ADOPT_ONLY"] = "1"
    inherited_path = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{repo}{os.pathsep}{inherited_path}" if inherited_path else str(repo)
    )
    env["PYTHONUNBUFFERED"] = "1"
    return env


def missing_modules(
    names: Sequence[str] = REQUIRED_MODULES,
    *,
    finder: Callable[[str], object] = importlib.util.find_spec,
) -> list[str]:
    """Return the modules the booted app needs that *this* interpreter lacks."""
    return [name for name in names if finder(name) is None]


def wait_until(
    probe: Callable[[], str | None],
    timeout_s: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    poll_interval_s: float = POLL_INTERVAL_S,
) -> tuple[str, float]:
    """Poll *probe* until it reports :data:`READY` or :data:`CHILD_EXITED`.

    Returns ``(outcome, seconds waited)``; ``probe`` returns ``None`` to keep
    waiting.  A timeout is :data:`TIMEOUT`, never an exception, so the caller can
    print the child's log tail.
    """
    started = clock()
    while True:
        outcome = probe()
        elapsed = clock() - started
        if outcome in (READY, CHILD_EXITED):
            return outcome, elapsed
        if elapsed >= timeout_s:
            return TIMEOUT, elapsed
        sleep(min(poll_interval_s, max(0.0, timeout_s - elapsed)))


def listener_probe(
    port: int,
    *,
    is_child_alive: Callable[[], bool],
    host: str = PROXY_HOST,
    connect_timeout_s: float = 1.0,
) -> Callable[[], str | None]:
    """Return a ``wait_until`` probe that watches the proxy port."""
    def probe() -> str | None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(connect_timeout_s)
        try:
            sock.connect((host, port))
            return READY
        except OSError:
            return None if is_child_alive() else CHILD_EXITED
        finally:
            sock.close()

    return probe


def http_status(
    path: str,
    port: int,
    *,
    host: str = PROXY_HOST,
    timeout_s: float = HTTP_TIMEOUT_S,
) -> int:
    """Send one unauthenticated ``GET`` and return the HTTP status code."""
    conn = http.client.HTTPConnection(host, port, timeout=timeout_s)
    try:
        conn.request("GET", path)
        return conn.getresponse().status
    finally:
        conn.close()


def shutdown_verdict(returncode: int, log_text: str) -> tuple[bool, str]:
    """Judge a SIGTERM shutdown from the exit code and the child's log."""
    if GRACEFUL_MARKER not in log_text:
        return False, (
            f"child exited (rc={returncode}) without the graceful shutdown marker "
            f"{GRACEFUL_MARKER!r} — it died mid-boot or was killed"
        )
    if returncode not in GRACEFUL_RETURNCODES:
        return False, (
            f"child exited rc={returncode} despite {GRACEFUL_MARKER!r}; expected "
            f"{GRACEFUL_RETURNCODES}"
        )
    return True, f"graceful, rc={returncode}"


def log_tail(path: pathlib.Path, lines: int = 25) -> str:
    """Return the last *lines* lines of *path* (empty when unreadable)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def backend_contact_findings(log_text: str) -> list[str]:
    """Return the child-log lines that prove backend or systemd-unit contact.

    Empty means the boot left every shared resource alone.  Lines are reported
    deduplicated and in log order; nothing here needs a boot, so it is the one
    guard that can be fully tested.
    """
    findings: list[str] = []
    seen: set[str] = set()
    for line in log_text.splitlines():
        stripped = line.strip()
        if stripped and stripped not in seen and any(
            marker in stripped for marker in BACKEND_CONTACT_MARKERS
        ):
            seen.add(stripped)
            findings.append(stripped)
    return findings


def format_seconds(seconds: float) -> str:
    """Render a duration the way an operator reads it."""
    return f"{seconds:.1f}s"


# ── Process orchestration ──────────────────────────────────────────────


def terminate_child(proc: subprocess.Popen, timeout_s: float = SHUTDOWN_TIMEOUT_S) -> int:
    """SIGTERM the child's process group, escalate to SIGKILL, return its code.

    The child runs in its own session (``start_new_session=True``), so the group
    covers anything it spawned — a stray ``llama-server`` must not survive a
    smoke test.  Never raises: cleanup runs on every exit path.
    """
    if proc.poll() is not None:
        return proc.returncode

    def signal_group(sig: int) -> None:
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.send_signal(sig)
            except ProcessLookupError:
                pass

    signal_group(signal.SIGTERM)
    try:
        return proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        signal_group(signal.SIGKILL)
        try:
            return proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            # Unkillable child (uninterruptible I/O, a stuck D-state). Cleanup
            # must still reach remove_root(), so report and move on instead of
            # escaping the finally as a traceback.
            return proc.returncode if proc.returncode is not None else -1


def remove_root(root: pathlib.Path) -> str | None:
    """Remove the throwaway root; return the error that stopped it, if any."""
    try:
        shutil.rmtree(root)
    except OSError as exc:
        return str(exc)
    return None


def _fail(name: str, reason: str, log_path: pathlib.Path | None) -> int:
    print(check_line(FAIL, name, reason))
    if log_path is not None:
        tail = log_tail(log_path)
        if tail:
            print(f"  child log tail ({log_path}):")
            for line in tail.splitlines():
                print(f"    {line}")
    return 1


def _launch_child(
    root: pathlib.Path,
    log_path: pathlib.Path,
    env: Mapping[str, str],
) -> subprocess.Popen:
    """Start ``python -m app.main`` in the throwaway root, logging to *log_path*."""
    log_file = open(log_path, "wb")
    try:
        return subprocess.Popen(
            [sys.executable, "-m", "app.main"],
            cwd=str(root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    finally:
        log_file.close()


def _check_boot_and_auth(
    proc: subprocess.Popen,
    proxy_port: int,
    log_path: pathlib.Path,
    timeout_s: float,
) -> int:
    """Wait for the listener, then assert the unauthenticated 401."""
    outcome, elapsed = wait_until(
        listener_probe(proxy_port, is_child_alive=lambda: proc.poll() is None),
        timeout_s,
    )
    if outcome == CHILD_EXITED:
        return _fail(
            "boot",
            f"child exited (rc={proc.returncode}) before the proxy port "
            f"listened; the code does not start",
            log_path,
        )
    if outcome == TIMEOUT:
        return _fail(
            "boot",
            f"127.0.0.1:{proxy_port} did not accept connections within "
            f"{format_seconds(timeout_s)}; raising --timeout only helps a slow "
            f"host, not a hang",
            log_path,
        )
    print(check_line(
        PASS, "boot",
        f"proxy listening on {PROXY_HOST}:{proxy_port} after {format_seconds(elapsed)}",
    ))

    try:
        status = http_status(MODELS_PATH, proxy_port)
    except (OSError, http.client.HTTPException) as exc:
        return _fail("auth", f"GET {MODELS_PATH} failed: {exc}", log_path)
    if status != UNAUTHENTICATED_STATUS:
        return _fail(
            "auth",
            f"GET {MODELS_PATH} without a key returned {status}, expected "
            f"{UNAUTHENTICATED_STATUS} — authentication is NOT enforced on a "
            f"freshly booted instance",
            log_path,
        )
    print(check_line(PASS, "auth", f"GET {MODELS_PATH} without a key returned {status}"))
    return 0


def _read_log(log_path: pathlib.Path) -> str:
    try:
        return log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _report_shutdown(returncode: int, log_path: pathlib.Path, seconds: float) -> int:
    """Judge the SIGTERM shutdown; only reported when everything before passed."""
    clean, detail = shutdown_verdict(returncode, _read_log(log_path))
    if not clean:
        return _fail("shutdown", f"{detail} after {format_seconds(seconds)}", log_path)
    print(check_line(PASS, "shutdown", f"{detail} in {format_seconds(seconds)}"))
    return 0


def _report_backend_contact(log_path: pathlib.Path) -> int:
    """Post-condition: prove the child never touched a shared backend or unit.

    Runs on every exit path, including a failed boot — a crashed start can still
    have fire-and-forgeted a ``systemctl`` call before dying.
    """
    log_text = _read_log(log_path)
    findings = backend_contact_findings(log_text)
    scanned = len(log_text.splitlines())
    if not findings:
        print(check_line(
            PASS, "no-backend-contact",
            f"{scanned} child-log lines scanned, none of "
            f"{len(BACKEND_CONTACT_MARKERS)} backend-contact markers matched",
        ))
        return 0
    print(check_line(
        FAIL, "no-backend-contact",
        f"{len(findings)} child-log line(s) prove backend or systemd-unit "
        f"contact — a smoke test must never switch the shared backend:",
    ))
    for line in findings[:MAX_REPORTED_FINDINGS]:
        print(f"    {line}")
    if len(findings) > MAX_REPORTED_FINDINGS:
        print(f"    … and {len(findings) - MAX_REPORTED_FINDINGS} more")
    return 1


def _report_cleanup(root: pathlib.Path, keep: bool, log_path: pathlib.Path) -> None:
    """Remove the throwaway root, or report why it is still there."""
    if keep:
        print(check_line(
            NOTE, "cleanup",
            f"--keep: left {root} in place (child log: {log_path})",
        ))
        return
    error = remove_root(root)
    if error:
        print(check_line(NOTE, "cleanup", f"could not remove {root}: {error}"))
    else:
        print(check_line(PASS, "cleanup", f"{root} removed"))


def run(args: argparse.Namespace) -> int:
    """Run the smoke test; returns the process exit code."""
    print(f"Boot smoke test for guardian-llmprovider-gateway ({REPO})")
    print(f"  code:        {REPO}")
    print(f"  interpreter: {sys.executable}")

    # 1. Never hand a smoke instance the live root.
    inherited_root = resolve_inherited_root(os.environ)
    refusal = root_refusal(inherited_root)
    if refusal:
        print(check_line("REFUSED", "live-root", refusal))
        return 2
    if inherited_root is None:
        print(check_line(PASS, "live-root", "no live root inherited in the environment"))
    else:
        print(check_line(
            PASS, "live-root",
            f"inherited root {inherited_root} is not the live installation "
            f"(and is replaced by the throwaway root anyway)",
        ))
    if REPO.resolve() == LIVE_CHECKOUT.resolve():
        print(check_line(
            NOTE, "code-root",
            "running from the live checkout: its config/ is copied read-only into "
            "the throwaway root; the instance itself never touches it",
        ))

    # 2. The interpreter that will run the child.
    missing = missing_modules()
    if missing:
        return _fail(
            "interpreter",
            f"{sys.executable} cannot import {', '.join(missing)}; run the script "
            f"with the venv interpreter (./venv/bin/python scripts/smoke_boot.py)",
            None,
        )
    print(check_line(PASS, "interpreter", f"{', '.join(REQUIRED_MODULES)} importable"))

    # 3. Free ports, never a production one.
    avoid = PRODUCTION_PORTS
    proxy_port = args.port if args.port is not None else find_free_port(avoid=tuple(avoid))
    ui_port = args.ui_port if args.ui_port is not None else find_free_port(
        avoid=(*avoid, proxy_port)
    )
    refusal = port_refusal(proxy_port, ui_port)
    if refusal:
        print(check_line("REFUSED", "ports", refusal))
        return 2
    print(check_line(
        PASS, "ports",
        f"proxy {proxy_port}, ui {ui_port} on {PROXY_HOST} (no production port)",
    ))

    # 4. The config has to exist before a throwaway root is worth creating.
    sources = list_config_sources(REPO)
    if not sources:
        return _fail("config", f"no config/*.yaml in {REPO}/config — nothing to boot", None)

    # 5. The throwaway root, and the one safety edit made to its config copy.
    root, copied = make_temp_root(REPO)
    log_path = root / LOG_NAME
    exit_code = 0
    proc: subprocess.Popen | None = None
    # Cleanup ownership starts the moment the root exists: everything below,
    # including the bookkeeping prints and the config neutralisation, can fail
    # (a non-UTF-8 copied yaml raises UnicodeDecodeError, an OSError on the
    # rewrite, a closed stdout on a print), and each of those would otherwise
    # escape with the throwaway root still on disk.
    try:
        print(check_line(PASS, "temp-root", f"{root} (own, removable)"))
        skipped = sorted(SECRET_CONFIG_NAMES & {p.name for p in (REPO / "config").glob("*.yaml")})
        detail = f"{len(copied)} yaml files from {REPO}/config"
        if skipped:
            detail += f" (left behind: {', '.join(skipped)})"
        print(check_line(PASS, "config", detail))
        neutralized = neutralize_maintenance_stops(root / "config")
        if neutralized:
            print(check_line(
                NOTE, "config-safety",
                f"idle-window stop list blanked in the throwaway copy "
                f"({', '.join(neutralized)}); the boot is otherwise the repo config",
            ))

        # 6. Boot, and prove a freshly booted instance enforces authentication.
        # The spawn window is opened here, in the caller: subprocess does not
        # tear the child down when the parent raises before Popen() returns, so
        # a handler that raised inside _launch_child() would arrive with `proc`
        # still None and skip terminate_child() below. Deferring the signum lets
        # `proc` be assigned first; closing the window re-raises it, and the
        # finally then terminates the process group and reports honestly.
        env = child_environment(root, REPO, proxy_port, ui_port)
        try:
            with spawn_window():
                proc = _launch_child(root, log_path, env)
        except OSError as exc:
            exit_code = _fail(
                "launch", f"could not start {sys.executable} -m app.main: {exc}", None
            )
        else:
            exit_code = _check_boot_and_auth(proc, proxy_port, log_path, args.timeout)
    finally:
        # 7. Every exit path: terminate, prove the backend was untouched, clean up.
        # Signals must not interrupt this: from here on a handler returns instead
        # of raising, or the remaining steps would be abandoned while main()
        # reported them done.
        begin_cleanup()
        if proc is not None:
            started = time.monotonic()
            returncode = terminate_child(proc)
            shutdown_s = time.monotonic() - started
            if exit_code == 0:
                exit_code = _report_shutdown(returncode, log_path, shutdown_s)
        if _report_backend_contact(log_path) != 0:
            exit_code = 1
        _report_cleanup(root, args.keep, log_path)
    return exit_code


#: Set the instant ``run()``'s ``finally`` starts. From that point on a signal
#: handler returns instead of raising: raising inside the cleanup would abandon
#: the remaining steps and let ``main()`` report a cleanup that did not happen.
CLEANUP_STARTED = threading.Event()


def begin_cleanup() -> None:
    """Mark cleanup as started; every later interrupt is swallowed, not raised."""
    CLEANUP_STARTED.set()


#: Set for the duration of one spawn attempt: from just before ``Popen()`` until
#: ``proc`` is assigned. ``subprocess`` does not tear the forked child down when
#: the parent raises before ``Popen()`` returns — CPython 3.14's
#: ``_execute_child`` has no ``except``, its ``finally`` blocks only close the
#: errpipe fds, and ``Popen.__del__`` merely polls with ``WNOHANG`` and warns —
#: so a handler that raised in this window left a live child in its own session
#: (``start_new_session=True``), ``run()``'s ``finally`` skipped
#: ``terminate_child()``, ``remove_root()`` deleted the root under that child and
#: the report claimed a clean shutdown. Handlers record the signum here instead;
#: ``run()`` re-raises the first one once ``proc`` exists.
SPAWN_WINDOW = threading.Event()

#: Signums recorded while :data:`SPAWN_WINDOW` is set, oldest first.
PENDING_SIGNALS: list[int] = []


def take_pending_signal() -> int | None:
    """Return the first signum recorded in the spawn window; empty the list.

    Only the first delivery unwinds: a later one is the same one-way
    transition, and a leftover entry would resurface as a spurious interrupt
    after the operator's stop has already been honoured.
    """
    if not PENDING_SIGNALS:
        return None
    first = PENDING_SIGNALS[0]
    PENDING_SIGNALS.clear()
    return first


def signal_interrupt(signum: int) -> BaseException:
    """Return the exception that unwinds because of *signum*.

    One mapping for both users of it: the handler raises it immediately, and
    :func:`spawn_window` re-raises it for a signum that arrived while the child
    was being spawned.
    """
    if signum == signal.SIGINT:
        return KeyboardInterrupt()
    return SystemExit(128 + signum)


@contextlib.contextmanager
def spawn_window() -> Iterator[None]:
    """Record handler interrupts for the duration of one spawn attempt.

    The window is opened by the caller rather than inside :func:`_launch_child`
    because the deferred signum may only be re-raised *after* ``proc`` has been
    assigned: that is what lets the caller's ``finally`` terminate the process
    group instead of deleting the root under a live child. A launch failure is
    replaced by the interrupt with the same reasoning — the operator asked to
    stop, and in that case there is no child to leak.
    """
    SPAWN_WINDOW.set()
    try:
        yield
    finally:
        SPAWN_WINDOW.clear()
        pending = take_pending_signal()
        if pending is not None:
            raise signal_interrupt(pending)


def install_sigterm_cleanup() -> None:
    """Make SIGTERM unwind, so the ``finally`` that cleans up actually runs.

    Python's default SIGTERM disposition kills the interpreter without
    unwinding: a wrapper stopping this script (or a ``kill -TERM``) would skip
    ``terminate_child()`` and ``remove_root()``, leaving the ``app.main`` child
    serving on its loopback port and the throwaway root on disk. Converting the
    signal to ``SystemExit`` routes it through the same cleanup as a failure.
    ``SIGINT`` gets the same one-shot guard, not a pass-through: the *first*
    Ctrl-C must keep raising ``KeyboardInterrupt`` (``main()`` reports it), but a
    *second* one during the same silent shutdown wait would abandon the rest of
    the ``finally`` exactly like a second SIGTERM would. Both signals share one
    "already unwinding" flag, because the harm is re-entering the cleanup, not
    which signal caused it.

    The spawn window is the third case and the only one that defers rather than
    drops: while ``Popen()`` is running there is no ``proc`` to clean up yet, so
    the signum is recorded and re-raised by :func:`spawn_window` once the child
    is tracked.
    """

    def _swallow(signum: int) -> bool:
        """True when the handler must return instead of raising.

        Three hazards, one answer, in this order:

        * cleanup is already running — raising there abandons the remaining
          steps of the ``finally`` (the SIGKILL escalation, the backend-contact
          report and ``remove_root()``) and ``main()`` would report a cleanup
          that did not happen;
        * the child is being spawned — ``proc`` is still unset, so raising there
          is the same damage in a different place: the root is deleted under a
          live child that ``start_new_session=True`` set free of this process.
          The signum is recorded instead and re-raised as soon as ``proc``
          exists;
        * a signal has already unwound once — another one has nothing left to
          unwind.
        """
        if CLEANUP_STARTED.is_set():
            print(
                f"\n(interrupt ignored — cleanup is already running; "
                f"wait for it to finish, signum={signum})",
                file=sys.stderr,
            )
            return True
        if SPAWN_WINDOW.is_set():
            PENDING_SIGNALS.append(signum)
            # The recorded delivery is the one that unwinds, so anything that
            # arrives before the cleanup window opens must not raise again.
            delivered[0] = True
            print(
                f"\n(interrupt during the spawn window — recorded, it unwinds as "
                f"soon as the child is tracked, signum={signum})",
                file=sys.stderr,
            )
            return True
        if delivered[0]:
            print(
                f"\n(second interrupt ignored — already unwinding, signum={signum})",
                file=sys.stderr,
            )
            return True
        delivered[0] = True
        return False

    delivered = [False]

    def _raise_interrupt(signum: int, _frame: object) -> None:
        # Only the FIRST delivery unwinds. Cleanup can sit in a 15 s shutdown
        # wait with nothing printed, which invites a second Ctrl-C; letting it
        # raise again would abandon the rest of the finally — skipping the
        # SIGKILL escalation, the backend-contact report and remove_root() —
        # while main() still reported that everything had been cleaned up.
        # One handler for both signals: what unwinds is decided by the signum
        # (signal_interrupt), not by which slot it was registered in.
        if _swallow(signum):
            return
        raise signal_interrupt(signum)

    signal.signal(signal.SIGTERM, _raise_interrupt)
    signal.signal(signal.SIGINT, _raise_interrupt)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Boot Guardian from a throwaway root on free ports and prove "
                    "it starts, enforces auth and shuts down cleanly.",
        epilog="Exit codes: 0 all checks passed, 1 a check failed, 2 refused for safety.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        metavar="SECONDS",
        help=f"seconds to wait for the proxy listener (default {DEFAULT_TIMEOUT_S:.0f})",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        metavar="PORT",
        help="proxy listener port (default: a free port found on 127.0.0.1)",
    )
    parser.add_argument(
        "--ui-port",
        type=int,
        default=None,
        metavar="PORT",
        help="dashboard listener port (default: a free port found on 127.0.0.1)",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="keep the throwaway root and print its path, for debugging a failed boot",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    install_sigterm_cleanup()
    args = build_parser().parse_args(argv)
    try:
        code = run(args)
    except SystemExit as exc:
        # SIGTERM became SystemExit so the cleanup ran; report it as interrupted.
        print()
        print(check_line(FAIL, "interrupted", f"SIGTERM ({exc.code}): child terminated and throwaway root removed"))
        return 1
    except KeyboardInterrupt:
        print()
        print(check_line(FAIL, "interrupted", "Ctrl-C: child terminated and throwaway root removed"))
        return 1
    if code == 0:
        print("✅ BOOT SMOKE PASSED — the code boots, enforces auth and shuts down cleanly")
    elif code == 2:
        print("🚫 REFUSED — nothing was started; see the REFUSED line above")
    else:
        print("❌ BOOT SMOKE FAILED — fix before restarting (session drops on restart)")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
