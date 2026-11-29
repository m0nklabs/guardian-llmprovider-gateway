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
   live key store — see :data:`SECRET_CONFIG_NAMES`).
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

Exit codes: ``0`` every check passed, ``1`` a check failed (the reason and the
child's log tail are printed), ``2`` refused to run for safety (a live root or
a production port).

Two things the child is deliberately kept away from:

* **The shared backend.**  ``GUARDIAN_STARTUP_ADOPT_ONLY=1`` (the value the
  systemd unit ships, see ``docs/INSTALL.md``) makes startup adopt or abstain
  instead of force-switching the backend.  Without it the startup check would
  try to load the configured model — asking ComfyUI to release VRAM and
  spawning ``llama-server`` — from a smoke test.
* **The production listener.**  ``GUARDIAN_TLS_*`` is stripped from the child
  environment: TLS takes precedence over ``GUARDIAN_PROXY_HOST``/
  ``GUARDIAN_PROXY_PORT`` in ``app/main.py``, so a TLS pair inherited from the
  operator's shell would move the child onto the production TLS port 11435.

Usage:
    ./venv/bin/python scripts/smoke_boot.py
    ./venv/bin/python scripts/smoke_boot.py --timeout 120 --keep
"""

from __future__ import annotations

import argparse
import http.client
import importlib.util
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Callable, Mapping, Sequence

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


def copy_config(repo: pathlib.Path, config_dir: pathlib.Path) -> list[str]:
    """Copy the repo's YAML config into *config_dir*; return the copied names.

    The working-tree copies are used on purpose: the smoke test should boot the
    config an operator is about to deploy, including a local delta.  Secret
    stores (:data:`SECRET_CONFIG_NAMES`) stay behind.
    """
    copied: list[str] = []
    for src in sorted((repo / "config").glob("*.yaml")):
        if src.name not in SECRET_CONFIG_NAMES:
            shutil.copy2(src, config_dir / src.name)
            copied.append(src.name)
    providers = repo / "config" / "providers"
    if providers.is_dir():
        for src in sorted(providers.glob("*.yaml")):
            if src.name not in SECRET_CONFIG_NAMES:
                shutil.copy2(src, config_dir / "providers" / src.name)
                copied.append(f"providers/{src.name}")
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
    return root, copy_config(repo, root / "config")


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
        return proc.wait(timeout=timeout_s)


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

    # 4. The throwaway root.
    root, copied = make_temp_root(REPO)
    log_path = root / LOG_NAME
    print(check_line(PASS, "temp-root", f"{root} (own, removable)"))
    if not copied:
        return _fail("config", f"no config/*.yaml in {REPO}/config — nothing to boot", None)
    skipped = sorted(SECRET_CONFIG_NAMES & {p.name for p in (REPO / "config").glob("*.yaml")})
    detail = f"{len(copied)} yaml files from {REPO}/config"
    if skipped:
        detail += f" (left behind: {', '.join(skipped)})"
    print(check_line(PASS, "config", detail))

    proc: subprocess.Popen | None = None
    try:
        # 5. Boot.
        env = child_environment(root, REPO, proxy_port, ui_port)
        with open(log_path, "wb") as log_file:
            proc = subprocess.Popen(
                [sys.executable, "-m", "app.main"],
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        outcome, elapsed = wait_until(
            listener_probe(proxy_port, is_child_alive=lambda: proc.poll() is None),
            args.timeout,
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
                f"{format_seconds(args.timeout)}; raising --timeout only helps a "
                f"slow host, not a hang",
                log_path,
            )
        print(check_line(PASS, "boot", f"proxy listening on {PROXY_HOST}:{proxy_port} after {format_seconds(elapsed)}"))

        # 6. Auth must be enforced on a freshly booted instance.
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

        # 7. Shutdown.
        started = time.monotonic()
        returncode = terminate_child(proc)
        shutdown_s = time.monotonic() - started
        log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
        clean, verdict_detail = shutdown_verdict(returncode, log_text)
        if not clean:
            return _fail("shutdown", f"{verdict_detail} after {format_seconds(shutdown_s)}", log_path)
        print(check_line(PASS, "shutdown", f"{verdict_detail} in {format_seconds(shutdown_s)}"))
        return 0
    finally:
        if proc is not None:
            terminate_child(proc)
        if args.keep:
            print(check_line(NOTE, "cleanup", f"--keep: left {root} in place (child log: {log_path})"))
        else:
            error = remove_root(root)
            if error:
                print(check_line(NOTE, "cleanup", f"could not remove {root}: {error}"))
            else:
                print(check_line(PASS, "cleanup", f"{root} removed"))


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
    args = build_parser().parse_args(argv)
    try:
        code = run(args)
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