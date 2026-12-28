"""Tests for ``scripts/smoke_boot.py``.

The script's job is to boot the app, so the interesting orchestration
(subprocess, ports, logs) is exercised by running it — that is a manual,
environment-dependent step and deliberately NOT part of this suite.  What is
tested here is every decision the script makes *before* and *around* the boot:

* free-port discovery and the production-port refusal,
* the live-root refusal guard,
* throwaway-root construction and the config copy (including what is left
  behind: the secret key store),
* the child environment (a TLS pair must not survive, an inherited root must not
  survive),
* the bounded wait loop, the listener probe and the unauthenticated status
  probe, against a real stub HTTP server (no Guardian boot),
* the shutdown verdict and its log tail.

Nothing here touches ``/home/flip/guardian-llmprovider-gateway`` (the live
checkout), starts the app, or writes outside ``tmp_path``.
"""

from __future__ import annotations

import ast
import http.server
import importlib.util
import os
import pathlib
import signal
import shutil
import socket
import subprocess
import sys
import threading

import pytest
import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "smoke_boot.py"

_SPEC = importlib.util.spec_from_file_location("smoke_boot", SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
smoke = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("smoke_boot", smoke)
_SPEC.loader.exec_module(smoke)


# ── Fixtures ───────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _signal_windows_are_closed():
    """The two signal windows and the pending list are module state.

    A test that left one of them set would change how the *next* test's
    handlers behave, so every test starts and ends with both windows closed and
    nothing pending.
    """
    def reset() -> None:
        smoke.SPAWN_WINDOW.clear()
        smoke.CLEANUP_STARTED.clear()
        smoke.PENDING_SIGNALS.clear()

    reset()
    yield
    reset()


@pytest.fixture
def fake_repo(tmp_path: pathlib.Path) -> pathlib.Path:
    """A repo-shaped tree: config yaml, provider yamls and a live key store."""
    root = tmp_path / "checkout"
    (root / "config" / "providers").mkdir(parents=True)
    (root / "config" / "global.settings.yaml").write_text("proxy:\n  port: 11434\n")
    (root / "config" / "github-copilot-bridge.settings.yaml").write_text("{}\n")
    (root / "config" / "guardian.keys.yaml").write_text("flip_secret: {name: live}\n")
    (root / "config" / "providers" / "ai-kvm2-local.settings.yaml").write_text("{}\n")
    (root / "config" / "providers" / "openrouter.settings.yaml").write_text("{}\n")
    return root


@pytest.fixture
def stub_server():
    """A local HTTP server answering 401 on ``/v1/models`` and 200 elsewhere."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            code = 401 if self.path == smoke.MODELS_PATH else 200
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def yaml_safe_load(path: pathlib.Path) -> dict:
    """Read a YAML document back the way the app does."""
    return yaml.safe_load(path.read_text(encoding="utf-8"))


class FakeClock:
    """A monotonic clock that only advances when someone sleeps."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


# ── Free ports ─────────────────────────────────────────────────────────


def test_find_free_port_is_bindable():
    port = smoke.find_free_port()
    assert 1024 < port <= 65535
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", port))  # free enough to bind right now
    finally:
        probe.close()


def test_find_free_port_skips_avoided_ports():
    first = smoke.find_free_port()
    second = smoke.find_free_port(avoid=(first,))
    assert second != first


# ── The live-root guard ────────────────────────────────────────────────


def test_resolve_inherited_root_absent_and_empty():
    assert smoke.resolve_inherited_root({}) is None
    assert smoke.resolve_inherited_root({"GUARDIAN_LLMPROVIDER_GATEWAY_ROOT": ""}) is None
    assert smoke.resolve_inherited_root(
        {"GUARDIAN_LLMPROVIDER_GATEWAY_ROOT": "   "}
    ) is None


def test_resolve_inherited_root_returns_path():
    resolved = smoke.resolve_inherited_root(
        {"GUARDIAN_LLMPROVIDER_GATEWAY_ROOT": "/tmp/guardian-smoke-x"}
    )
    assert resolved == pathlib.Path("/tmp/guardian-smoke-x")


def test_root_refusal_accepts_none_and_throwaway(tmp_path: pathlib.Path):
    live = tmp_path / "live"
    live.mkdir()
    throwaway = tmp_path / "guardian-smoke-abc"
    throwaway.mkdir()
    assert smoke.root_refusal(None, live_checkout=live) is None
    assert smoke.root_refusal(throwaway, live_checkout=live) is None


def test_root_refusal_rejects_live_root_and_paths_inside_it(tmp_path: pathlib.Path):
    live = tmp_path / "live"
    (live / "data" / "capture").mkdir(parents=True)
    for candidate in (live, live / "data", live / "data" / "capture"):
        reason = smoke.root_refusal(candidate, live_checkout=live)
        assert reason is not None
        # The refusal has to teach the operator why, not just say "no".
        assert "live installation" in reason
        assert "data/capture" in reason


def test_root_refusal_allows_a_sibling_prefix(tmp_path: pathlib.Path):
    """``/tmp/live-old`` is not ``/tmp/live``; string prefixes are not paths."""
    live = tmp_path / "live"
    live.mkdir()
    sibling = tmp_path / "live-old"
    sibling.mkdir()
    assert smoke.root_refusal(sibling, live_checkout=live) is None


# ── Production ports ───────────────────────────────────────────────────


@pytest.mark.parametrize("port", sorted(smoke.PRODUCTION_PORTS))
def test_port_refusal_rejects_production_listener_ports(port: int):
    reason = smoke.port_refusal(port, 45555)
    assert reason is not None
    assert str(port) in reason
    assert smoke.port_refusal(45555, port) is not None


def test_port_refusal_rejects_identical_listener_ports():
    reason = smoke.port_refusal(45555, 45555)
    assert reason is not None
    assert "collide" in reason


def test_port_refusal_accepts_free_distinct_ports():
    assert smoke.port_refusal(45555, 45556) is None


# ── Throwaway root and config copy ─────────────────────────────────────


def test_make_temp_root_builds_subdirs_and_copies_config(fake_repo, tmp_path):
    root, copied = smoke.make_temp_root(fake_repo, parent=tmp_path)
    try:
        for sub in smoke.ROOT_SUBDIRS:
            assert (root / sub).is_dir()
        assert sorted(copied) == [
            "github-copilot-bridge.settings.yaml",
            "global.settings.yaml",
            "providers/ai-kvm2-local.settings.yaml",
            "providers/openrouter.settings.yaml",
        ]
        assert (root / "config" / "global.settings.yaml").read_text().startswith("proxy:")
        assert (root / "config" / "providers" / "openrouter.settings.yaml").exists()
    finally:
        smoke.remove_root(root)


def test_make_temp_root_never_copies_the_live_key_store(fake_repo, tmp_path):
    root, copied = smoke.make_temp_root(fake_repo, parent=tmp_path)
    try:
        assert "guardian.keys.yaml" not in copied
        assert not (root / "config" / "guardian.keys.yaml").exists()
        # ... and the source is untouched: it belongs to the live installation.
        assert (fake_repo / "config" / "guardian.keys.yaml").exists()
    finally:
        smoke.remove_root(root)


def test_make_temp_root_uses_mkdtemp_naming(fake_repo, tmp_path):
    root, _ = smoke.make_temp_root(fake_repo, parent=tmp_path)
    try:
        assert root.name.startswith(smoke.ROOT_PREFIX)
        assert root.parent == tmp_path
    finally:
        smoke.remove_root(root)


def test_copy_config_reports_nothing_when_the_repo_has_no_config(tmp_path):
    empty = tmp_path / "empty-checkout"
    (empty / "config").mkdir(parents=True)
    target = tmp_path / "target"
    (target / "providers").mkdir(parents=True)
    assert smoke.copy_config(empty, target) == []


# ── Child environment ──────────────────────────────────────────────────


def test_child_environment_points_every_path_into_the_root(tmp_path):
    root = tmp_path / "guardian-smoke-xyz"
    repo = tmp_path / "checkout"
    env = smoke.child_environment(root, repo, 45555, 45556, base={})
    assert env["GUARDIAN_LLMPROVIDER_GATEWAY_ROOT"] == str(root)
    assert env["GUARDIAN_PROXY_HOST"] == "127.0.0.1"
    assert env["GUARDIAN_PROXY_PORT"] == "45555"
    assert env["GUARDIAN_UI_PORT"] == "45556"
    assert env["GUARDIAN_LLMPROVIDER_GATEWAY_SLOTS_DIR"] == str(root / "slots")
    assert env["MODELS_DIR"] == str(root / "models")
    assert env["GUARDIAN_STARTUP_ADOPT_ONLY"] == "1"
    assert env["PYTHONPATH"] == str(repo)


def test_child_environment_strips_the_tls_pair(tmp_path):
    """A TLS pair outranks the plain-HTTP overrides, so it must not survive."""
    base = {name: f"/tmp/{name.lower()}" for name in smoke.TLS_ENV_NAMES}
    env = smoke.child_environment(tmp_path / "root", tmp_path / "repo", 1, 2, base=base)
    for name in smoke.TLS_ENV_NAMES:
        assert name not in env


def test_child_environment_replaces_an_inherited_live_root(tmp_path):
    live = tmp_path / "live"
    root = tmp_path / "guardian-smoke-xyz"
    env = smoke.child_environment(
        root, tmp_path / "repo", 45555, 45556,
        base={"GUARDIAN_LLMPROVIDER_GATEWAY_ROOT": str(live)},
    )
    assert env["GUARDIAN_LLMPROVIDER_GATEWAY_ROOT"] == str(root)


def test_child_environment_prepends_the_code_root_to_pythonpath(tmp_path):
    env = smoke.child_environment(
        tmp_path / "root", tmp_path / "repo", 1, 2,
        base={"PYTHONPATH": "/somewhere/else"},
    )
    assert env["PYTHONPATH"] == f"{tmp_path / 'repo'}{os.pathsep}/somewhere/else"


# ── Interpreter preflight ──────────────────────────────────────────────


def test_missing_modules_reports_only_absent_names():
    def finder(name: str) -> object | None:
        return None if name == "uvicorn" else object()

    assert smoke.missing_modules(("uvicorn", "fastapi"), finder=finder) == ["uvicorn"]
    assert smoke.missing_modules(("fastapi",), finder=finder) == []


# ── The bounded wait ───────────────────────────────────────────────────


def test_wait_until_returns_ready_immediately():
    clock = FakeClock()
    outcome, elapsed = smoke.wait_until(
        lambda: smoke.READY, 5.0, clock=clock.monotonic, sleep=clock.sleep
    )
    assert outcome == smoke.READY
    assert elapsed == 0.0


def test_wait_until_reports_a_dead_child_without_waiting():
    clock = FakeClock()
    outcome, _ = smoke.wait_until(
        lambda: smoke.CHILD_EXITED, 5.0, clock=clock.monotonic, sleep=clock.sleep
    )
    assert outcome == smoke.CHILD_EXITED


def test_wait_until_times_out_instead_of_hanging():
    clock = FakeClock()
    calls = []

    def never_ready() -> None:
        calls.append(clock.now)
        return None

    outcome, elapsed = smoke.wait_until(
        never_ready, 0.5, clock=clock.monotonic, sleep=clock.sleep, poll_interval_s=0.1
    )
    assert outcome == smoke.TIMEOUT
    assert elapsed >= 0.5
    assert len(calls) > 1  # it retried instead of giving up on the first miss


def test_wait_until_stops_at_the_deadline(tmp_path):
    """The last sleep is clamped, so the loop cannot overrun the timeout."""
    clock = FakeClock()
    smoke.wait_until(
        lambda: None, 0.25, clock=clock.monotonic, sleep=clock.sleep, poll_interval_s=1.0
    )
    assert clock.now == pytest.approx(0.25)


# ── Listener probe ─────────────────────────────────────────────────────


def test_listener_probe_reports_ready_on_a_listening_socket():
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        port = listener.getsockname()[1]
        probe = smoke.listener_probe(port, is_child_alive=lambda: True)
        assert probe() == smoke.READY
    finally:
        listener.close()


def test_listener_probe_distinguishes_closed_port_from_dead_child():
    port = smoke.find_free_port()
    assert smoke.listener_probe(port, is_child_alive=lambda: True)() is None
    assert smoke.listener_probe(port, is_child_alive=lambda: False)() == smoke.CHILD_EXITED


# ── The unauthenticated status probe ───────────────────────────────────


def test_http_status_reads_401_from_the_stub(stub_server):
    assert smoke.http_status(smoke.MODELS_PATH, stub_server) == 401


def test_http_status_reads_a_non_401_answer(stub_server):
    assert smoke.http_status("/healthz", stub_server) == 200


def test_http_status_raises_on_a_closed_port():
    port = smoke.find_free_port()
    with pytest.raises(OSError):
        smoke.http_status(smoke.MODELS_PATH, port, timeout_s=2.0)


# ── Shutdown verdict and log tail ──────────────────────────────────────


@pytest.mark.parametrize("returncode", smoke.GRACEFUL_RETURNCODES)
def test_shutdown_verdict_accepts_the_graceful_paths(returncode: int):
    log = f"INFO:     {smoke.GRACEFUL_MARKER}.\nINFO:     Finished server process\n"
    clean, detail = smoke.shutdown_verdict(returncode, log)
    assert clean is True
    assert str(returncode) in detail


def test_shutdown_verdict_rejects_a_missing_marker():
    clean, detail = smoke.shutdown_verdict(-signal.SIGTERM, "boot failed\n")
    assert clean is False
    assert "graceful shutdown marker" in detail


def test_shutdown_verdict_rejects_an_unexpected_exit_code():
    clean, detail = smoke.shutdown_verdict(1, f"INFO:     {smoke.GRACEFUL_MARKER}.\n")
    assert clean is False
    assert "rc=1" in detail


def test_log_tail_returns_the_last_lines(tmp_path):
    log = tmp_path / "child.log"
    log.write_text("one\ntwo\nthree\n")
    assert smoke.log_tail(log, lines=2) == "two\nthree"


def test_log_tail_of_a_missing_file_is_empty(tmp_path):
    assert smoke.log_tail(tmp_path / "nope.log") == ""


def test_remove_root_removes_and_reports(tmp_path):
    root = tmp_path / "guardian-smoke-gone"
    root.mkdir()
    (root / "config").mkdir()
    assert smoke.remove_root(root) is None
    assert not root.exists()


# ── The backend-contact post-condition (the main guard) ────────────────

#: A boot that behaved: health probes, adoption, a background startup check and
#: a graceful shutdown.  Read-only backend probes are expected and must not trip
#: the guard; the "forcing switch" line only announces the decision that
#: GUARDIAN_STARTUP_ADOPT_ONLY turns into an adoption.
CLEAN_BOOT_LOG = """\
INFO:model-registry:Registry adopted 268 launch fields from /x/models.local.settings.yaml
INFO:model-manager:🔍 Startup check: expecting model 'llama3.2-3b'
INFO:model-manager:🔄 Startup mismatch: forcing switch from actual 'qwen3.8-27b' to target 'llama3.2-3b'
INFO:model-manager:🔄 Args state drifted but the live backend serves a different known model 'qwen3.8-27b' — adopting it
INFO:model-manager:✅ Startup adopted live backend 'qwen3.8-27b'
INFO:httpx:HTTP Request: GET http://127.0.0.1:11440/health "HTTP/1.1" 200 OK
INFO:Guardian:✅ Startup check completed in background
INFO:     Application startup complete.
INFO:     Application shutdown complete.
"""

#: What the 2026-11-29 probe wrote when it stopped a production unit.
INCIDENT_LOG = """\
INFO:model-manager:Switching from __MISMATCH__ [text] to llama3.2-3b [text]
INFO:model-manager:🧹 Requesting GPU memory release from coexisting services...
INFO:model-manager:✅ ComfyUI released GPU memory (models unloaded)
INFO:model-manager:✅ llama-server stopped — VRAM is free
WARNING:model-manager:Failed to stop agent-forge: Command '['sudo', 'systemctl', 'stop', 'agent-forge']' returned non-zero exit status 1.
INFO:scheduler:Entering Maintenance Mode (Idle Window)
INFO:scheduler:Stopping service: caramba-backend
"""


@pytest.mark.parametrize("marker", smoke.BACKEND_CONTACT_MARKERS)
def test_backend_contact_findings_flags_every_marker(marker: str):
    log = f"INFO:x:before\nINFO:x:{marker} — detail\nINFO:x:after\n"
    findings = smoke.backend_contact_findings(log)
    assert len(findings) == 1
    assert marker in findings[0]


def test_backend_contact_findings_accepts_a_healthy_boot():
    """A clean boot logs health probes and an adoption; none of that is contact."""
    assert smoke.backend_contact_findings(CLEAN_BOOT_LOG) == []


def test_backend_contact_findings_catches_the_real_incident():
    findings = smoke.backend_contact_findings(INCIDENT_LOG)
    # 7 before #150 dropped the "Entering Maintenance Mode" marker; the
    # announcement line stays in the fixture and no longer counts as contact.
    assert len(findings) == 6
    assert "Switching from __MISMATCH__" in findings[0]
    assert any("llama-server stopped" in line for line in findings)
    assert any("ComfyUI released GPU memory" in line for line in findings)
    assert any("Stopping service: caramba-backend" in line for line in findings)
    assert any("systemctl" in line for line in findings)
    assert not any("Maintenance Mode" in line for line in findings)


#: #150: the scheduler announces the idle window on every weekday morning,
#: even when the throwaway copy's ``services_to_stop`` is empty.  These two
#: lines are announcements, not contact, and must never fail the guard.
MAINTENANCE_ANNOUNCEMENT_LOG = """\
INFO:Scheduler:Entering Maintenance Mode (Idle Window)
INFO:Scheduler:Exiting Maintenance Mode
"""


def test_backend_contact_findings_accepts_maintenance_announcements():
    assert smoke.backend_contact_findings(MAINTENANCE_ANNOUNCEMENT_LOG) == []
    for marker in ("Entering Maintenance Mode", "Exiting Maintenance Mode"):
        assert marker not in smoke.BACKEND_CONTACT_MARKERS


def test_backend_contact_findings_still_flags_a_stopped_unit():
    """Dropping the announcements must not blind the guard to a real stop."""
    line = "INFO:Scheduler:Stopping service: caramba-backend"
    assert smoke.backend_contact_findings(f"{line}\n") == [line]


def test_report_backend_contact_passes_on_maintenance_announcements(tmp_path, capsys):
    log = tmp_path / "child.log"
    log.write_text(MAINTENANCE_ANNOUNCEMENT_LOG)
    assert smoke._report_backend_contact(log) == 0
    assert "[PASS] no-backend-contact" in capsys.readouterr().out


def test_backend_contact_findings_dedupes_and_keeps_log_order():
    log = "b: systemctl stop x\na: Switching from a to b\nb: systemctl stop x\n"
    assert smoke.backend_contact_findings(log) == [
        "b: systemctl stop x",
        "a: Switching from a to b",
    ]


def test_backend_contact_findings_of_an_empty_log():
    assert smoke.backend_contact_findings("") == []


def test_report_backend_contact_passes_on_a_clean_log(tmp_path, capsys):
    log = tmp_path / "child.log"
    log.write_text(CLEAN_BOOT_LOG)
    assert smoke._report_backend_contact(log) == 0
    out = capsys.readouterr().out
    assert "[PASS] no-backend-contact" in out
    assert "none of" in out


def test_report_backend_contact_fails_and_quotes_the_lines(tmp_path, capsys):
    log = tmp_path / "child.log"
    log.write_text(INCIDENT_LOG)
    assert smoke._report_backend_contact(log) == 1
    out = capsys.readouterr().out
    assert "[FAIL] no-backend-contact" in out
    assert "llama-server stopped" in out
    assert "Stopping service: caramba-backend" in out


def test_report_backend_contact_handles_a_missing_log(tmp_path, capsys):
    """A launch that never created a log is not a passing proof, but not a crash."""
    assert smoke._report_backend_contact(tmp_path / "absent.log") == 0
    assert "[PASS] no-backend-contact" in capsys.readouterr().out


# ── The marker list is pinned against the scheduler source (#150) ──────

SCHEDULER_SOURCE = REPO / "app" / "scheduler" / "manager.py"


def _scheduler_window_announcements(source: str) -> list[str]:
    """Return the literal ``logger.info`` strings the window transitions emit.

    Parsed from the AST so reformatting or moving a ``logger.info`` call does
    not break this pin; the function names are the contract for where the
    announcements live.
    """
    tree = ast.parse(source)
    announcements: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name not in ("enter_maintenance_mode", "exit_maintenance_mode"):
            continue
        for child in ast.walk(node):
            if not (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == "info"
            ):
                continue
            for arg in child.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    announcements.append(arg.value)
    return announcements


def test_marker_list_never_matches_scheduler_window_announcements():
    """#150: announcements are not markers; the action markers remain.

    If someone re-adds a marker whose only source is an announcement, this test
    names both the announcement and the marker(s) it would falsely match.
    """
    announcements = _scheduler_window_announcements(
        SCHEDULER_SOURCE.read_text(encoding="utf-8")
    )
    assert any("Entering Maintenance Mode" in a for a in announcements)
    assert any("Exiting Maintenance Mode" in a for a in announcements)

    for announcement in announcements:
        line = f"INFO:Scheduler:{announcement}"
        matches = [m for m in smoke.BACKEND_CONTACT_MARKERS if m in line]
        assert not matches, (
            f"scheduler announcement {announcement!r} would trip the "
            f"no-backend-contact guard through marker(s) {matches}"
        )
    assert "Entering Maintenance Mode" not in smoke.BACKEND_CONTACT_MARKERS
    assert "Exiting Maintenance Mode" not in smoke.BACKEND_CONTACT_MARKERS

    for marker in (
        "Stopping service:",
        "Starting service:",
        "Successfully stopped",
        "Successfully started",
    ):
        assert marker in smoke.BACKEND_CONTACT_MARKERS


# ── The idle-window stop list ──────────────────────────────────────────


def write_settings(tmp_path: pathlib.Path, text: str) -> pathlib.Path:
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "global.settings.yaml").write_text(text)
    return config_dir


def test_neutralize_maintenance_stops_blanks_the_list(tmp_path):
    config_dir = write_settings(
        tmp_path,
        "services_to_stop:\n- caramba-backend\n- agent-forge\n"
        "proxy:\n  port: 11434\nbenchmark:\n  schedule:\n    start_hour: 4\n",
    )
    assert smoke.neutralize_maintenance_stops(config_dir) == ["caramba-backend", "agent-forge"]
    document = yaml_safe_load(config_dir / "global.settings.yaml")
    assert document["services_to_stop"] == []
    # Everything else survives the rewrite untouched.
    assert document["proxy"] == {"port": 11434}
    assert document["benchmark"]["schedule"]["start_hour"] == 4


def test_neutralize_maintenance_stops_is_a_no_op_without_the_key(tmp_path):
    config_dir = write_settings(tmp_path, "proxy:\n  port: 11434\n")
    before = (config_dir / "global.settings.yaml").read_text()
    assert smoke.neutralize_maintenance_stops(config_dir) == []
    assert (config_dir / "global.settings.yaml").read_text() == before


def test_neutralize_maintenance_stops_ignores_an_empty_or_invalid_document(tmp_path):
    empty = write_settings(tmp_path / "a", "services_to_stop: []\n")
    assert smoke.neutralize_maintenance_stops(empty) == []
    broken = write_settings(tmp_path / "b", "services_to_stop: [unclosed\n")
    assert smoke.neutralize_maintenance_stops(broken) == []
    assert smoke.neutralize_maintenance_stops(tmp_path / "missing") == []


def test_the_shipped_config_names_no_unit_and_is_never_written(tmp_path):
    """#147: the shipped stop list is empty; the helper still blanks an old copy.

    Until 2026-12-01 this test pinned the opposite hazard — "the shipped config
    stops two production units".  The repository list is now empty on purpose
    (host service names are host-local configuration), so the protective
    function moves to the second half: the helper must still do its job on the
    same document shape when a host-local copy or an older checkout names units,
    and the repo's own file must never be written.
    """
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shipped = REPO / "config" / "global.settings.yaml"
    shutil.copy2(shipped, config_dir / "global.settings.yaml")

    # 1. Nothing to neutralize in the shipped config, and no rewrite.
    before = (config_dir / "global.settings.yaml").read_text()
    assert smoke.neutralize_maintenance_stops(config_dir) == []
    assert (config_dir / "global.settings.yaml").read_text() == before

    # 2. The same document, with names added, is still blanked and reported.
    document = yaml_safe_load(config_dir / "global.settings.yaml")
    assert document["services_to_stop"] == []
    document["services_to_stop"] = ["caramba-backend", "agent-forge"]
    (config_dir / "global.settings.yaml").write_text(
        yaml.safe_dump(document, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    assert smoke.neutralize_maintenance_stops(config_dir) == [
        "caramba-backend",
        "agent-forge",
    ]
    assert yaml_safe_load(config_dir / "global.settings.yaml")["services_to_stop"] == []

    # 3. The repo's own file is never written.
    assert "services_to_stop: []" in shipped.read_text()


# ── Operator-facing output and the parser ──────────────────────────────


def test_check_line_format_matches_the_restart_gate():
    assert smoke.check_line(smoke.PASS, "boot", "listening") == "[PASS] boot — listening"


def test_format_seconds():
    assert smoke.format_seconds(1.234) == "1.2s"


def test_parser_defaults():
    args = smoke.build_parser().parse_args([])
    assert args.timeout == smoke.DEFAULT_TIMEOUT_S
    assert args.port is None
    assert args.ui_port is None
    assert args.keep is False


def test_parser_accepts_the_documented_flags():
    args = smoke.build_parser().parse_args(
        ["--timeout", "12.5", "--port", "45555", "--ui-port", "45556", "--keep"]
    )
    assert (args.timeout, args.port, args.ui_port, args.keep) == (12.5, 45555, 45556, True)


def test_main_refuses_an_inherited_live_root(monkeypatch, capsys):
    """Exit 2 before any port or temp root exists: nothing is started."""
    monkeypatch.setattr(smoke, "install_sigterm_cleanup", lambda: None)
    monkeypatch.setenv("GUARDIAN_LLMPROVIDER_GATEWAY_ROOT", str(smoke.LIVE_CHECKOUT))
    assert smoke.main([]) == 2
    assert "REFUSED" in capsys.readouterr().out


def test_main_refuses_a_production_port(monkeypatch, capsys):
    # Patch BEFORE main() runs, or the test installs the real handlers.
    monkeypatch.setattr(smoke, "install_sigterm_cleanup", lambda: None)
    assert smoke.main(["--port", "11434"]) == 2
    out = capsys.readouterr().out
    assert "REFUSED" in out
    assert "port 11434" in out

class TestSigtermUnwinds:
    """SIGTERM must reach the cleanup, not kill the interpreter outright.

    Without a handler, ``kill -TERM`` on a running smoke test skips both
    ``terminate_child()`` and ``remove_root()``: the app.main child keeps
    serving on its loopback port and the throwaway root leaks.
    """

    def test_install_sigterm_cleanup_replaces_the_default_disposition(self, monkeypatch):
        registered = {}

        def fake_signal(signum, handler):
            registered[signum] = handler

        monkeypatch.setattr(smoke.signal, "signal", fake_signal)
        smoke.install_sigterm_cleanup()
        assert set(registered) == {smoke.signal.SIGTERM, smoke.signal.SIGINT}

    def test_the_handler_raises_system_exit_so_finally_blocks_run(self, monkeypatch):
        registered = {}
        monkeypatch.setattr(
            smoke.signal, "signal", lambda signum, handler: registered.__setitem__(signum, handler)
        )
        smoke.install_sigterm_cleanup()
        handler = registered[smoke.signal.SIGTERM]
        with pytest.raises(SystemExit) as excinfo:
            handler(smoke.signal.SIGTERM, None)
        assert excinfo.value.code == 128 + smoke.signal.SIGTERM

    def test_sigint_keeps_raising_keyboard_interrupt_on_the_first_delivery(self, monkeypatch):
        registered = {}
        monkeypatch.setattr(smoke.signal, "signal", lambda s, h: registered.__setitem__(s, h))
        smoke.install_sigterm_cleanup()
        handler = registered[smoke.signal.SIGINT]
        with pytest.raises(KeyboardInterrupt):
            handler(smoke.signal.SIGINT, None)

    def test_a_second_interrupt_of_either_kind_is_ignored(self, monkeypatch, capsys):
        """Both signals share the flag: what matters is not re-entering cleanup."""
        registered = {}
        monkeypatch.setattr(smoke.signal, "signal", lambda s, h: registered.__setitem__(s, h))
        smoke.install_sigterm_cleanup()

        with pytest.raises(KeyboardInterrupt):
            registered[smoke.signal.SIGINT](smoke.signal.SIGINT, None)
        # Second delivery, of either signal, must not raise again.
        registered[smoke.signal.SIGINT](smoke.signal.SIGINT, None)
        registered[smoke.signal.SIGTERM](smoke.signal.SIGTERM, None)
        err = capsys.readouterr().err
        assert err.count("second interrupt ignored") == 2


class TestSecondInterruptDoesNotAbortCleanup:
    """A second Ctrl-C during the silent shutdown wait must not skip cleanup."""

    def test_only_the_first_delivery_unwinds(self, monkeypatch, capsys):
        registered = {}
        monkeypatch.setattr(smoke.signal, "signal", lambda s, h: registered.__setitem__(s, h))
        smoke.install_sigterm_cleanup()
        handler = registered[smoke.signal.SIGTERM]

        with pytest.raises(SystemExit):
            handler(smoke.signal.SIGTERM, None)
        # A second delivery is ignored instead of raising again.
        handler(smoke.signal.SIGTERM, None)
        assert "second interrupt ignored" in capsys.readouterr().err


class TestUnkillableChildDoesNotEscape:
    """A child that survives SIGKILL must not traceback out of the cleanup."""

    def test_terminate_child_reports_when_sigkill_times_out(self, monkeypatch):
        import subprocess as sp

        class StuckProc:
            pid = 4242
            returncode = None

            def poll(self):
                return None

            def wait(self, timeout=None):
                raise sp.TimeoutExpired(cmd="app.main", timeout=timeout)

        signalled: list[int] = []
        # Never touch a real process group from a test: both calls are faked.
        monkeypatch.setattr(smoke.os, "getpgid", lambda pid: pid)
        monkeypatch.setattr(smoke.os, "killpg", lambda pgid, sig: signalled.append(sig))

        assert smoke.terminate_child(StuckProc(), timeout_s=0.01) == -1
        assert signalled == [smoke.signal.SIGTERM, smoke.signal.SIGKILL]


class TestChildEnvironmentIsFullyDetermined:
    def test_inherited_path_variables_are_dropped(self, tmp_path):
        env = smoke.child_environment(
            tmp_path / "root",
            tmp_path / "repo",
            1234,
            5678,
            base={
                "MODELS_DIR": "/live/models",
                "LLAMA_SERVER_BINARY": "/live/bin/llama-server",
                "LLAMA_CPP_OFFICIAL_ROOT": "/live/llama_cpp_official",
                "GUARDIAN_LLMPROVIDER_GATEWAY_ROOT": "/live/guardian",
                "GUARDIAN_LLMPROVIDER_GATEWAY_SLOTS_DIR": "/live/slots",
                "PATH": "/usr/bin",
            },
        )
        assert env["MODELS_DIR"] == str(tmp_path / "root" / "models")
        assert env["GUARDIAN_LLMPROVIDER_GATEWAY_ROOT"] == str(tmp_path / "root")
        assert "LLAMA_SERVER_BINARY" not in env
        assert "LLAMA_CPP_OFFICIAL_ROOT" not in env
        assert env["PATH"] == "/usr/bin"


class TestCleanupWindowSwallowsInterrupts:
    """Once cleanup starts, no signal may raise: the remaining steps must run.

    A raise inside run()'s finally would abandon the SIGKILL escalation, the
    backend-contact report and remove_root() while main() reported them done.
    """

    def test_a_first_signal_inside_the_cleanup_window_is_swallowed(self, monkeypatch, capsys):
        registered = {}
        monkeypatch.setattr(smoke.signal, "signal", lambda sig, h: registered.__setitem__(sig, h))
        smoke.CLEANUP_STARTED.clear()
        smoke.install_sigterm_cleanup()
        smoke.begin_cleanup()

        # A FIRST delivery (nothing has unwound yet) must return, not raise.
        registered[smoke.signal.SIGTERM](smoke.signal.SIGTERM, None)
        registered[smoke.signal.SIGINT](smoke.signal.SIGINT, None)
        assert capsys.readouterr().err.count("cleanup is already running") == 2
        smoke.CLEANUP_STARTED.clear()

    def test_outside_the_cleanup_window_the_first_signal_still_raises(self, monkeypatch):
        registered = {}
        monkeypatch.setattr(smoke.signal, "signal", lambda sig, h: registered.__setitem__(sig, h))
        smoke.CLEANUP_STARTED.clear()
        smoke.install_sigterm_cleanup()
        with pytest.raises(SystemExit):
            registered[smoke.signal.SIGTERM](smoke.signal.SIGTERM, None)


def install_handlers_into(monkeypatch) -> dict:
    """Install the handlers with ``signal.signal`` captured, and return them.

    Nothing is delivered to the real process: the test calls a handler directly,
    which is exactly what the interpreter does when the signal arrives.
    """
    registered: dict = {}
    monkeypatch.setattr(
        smoke.signal, "signal", lambda sig, handler: registered.__setitem__(sig, handler)
    )
    smoke.install_sigterm_cleanup()
    return registered


def save_signal_handlers() -> dict:
    return {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}


def restore_signal_handlers(previous: dict) -> None:
    for sig, handler in previous.items():
        signal.signal(sig, handler)


class TestSpawnWindowDefersInterrupts:
    """A signal delivered while the child is spawned must not raise yet.

    ``subprocess`` does not kill the child it forked when the parent raises
    before ``Popen()`` returns (issue #148): raising here meant ``run()``'s
    ``finally`` saw ``proc is None``, skipped ``terminate_child()`` and deleted
    the root under a live child in its own session while the run reported PASS.
    """

    def test_the_handler_records_the_signum_instead_of_raising(self, monkeypatch, capsys):
        handlers = install_handlers_into(monkeypatch)
        smoke.SPAWN_WINDOW.set()
        # A raise in either line fails the test: that is the defect.
        handlers[smoke.signal.SIGTERM](smoke.signal.SIGTERM, None)
        handlers[smoke.signal.SIGINT](smoke.signal.SIGINT, None)
        assert smoke.PENDING_SIGNALS == [smoke.signal.SIGTERM, smoke.signal.SIGINT]
        assert "interrupt during the spawn window" in capsys.readouterr().err

    def test_take_pending_signal_returns_the_first_and_drops_the_rest(self):
        smoke.PENDING_SIGNALS.extend([smoke.signal.SIGTERM, smoke.signal.SIGINT])
        assert smoke.take_pending_signal() == smoke.signal.SIGTERM
        assert smoke.PENDING_SIGNALS == []
        assert smoke.take_pending_signal() is None

    def test_signal_interrupt_maps_each_signal_to_the_same_exception_the_handler_raised(
        self,
    ):
        assert isinstance(smoke.signal_interrupt(smoke.signal.SIGINT), KeyboardInterrupt)
        term = smoke.signal_interrupt(smoke.signal.SIGTERM)
        assert isinstance(term, SystemExit)
        assert term.code == 128 + smoke.signal.SIGTERM

    def test_the_window_holds_the_raise_until_the_body_is_done(self, monkeypatch):
        handlers = install_handlers_into(monkeypatch)
        steps: list[str] = []
        with pytest.raises(SystemExit) as excinfo:
            with smoke.spawn_window():
                steps.append("spawning")
                handlers[smoke.signal.SIGTERM](smoke.signal.SIGTERM, None)
                steps.append("spawn finished")  # nothing raised: the window held it
            steps.append("unreachable")
        assert steps == ["spawning", "spawn finished"]
        assert excinfo.value.code == 128 + smoke.signal.SIGTERM
        assert not smoke.SPAWN_WINDOW.is_set()

    def test_the_window_closes_when_the_launch_fails(self):
        with pytest.raises(OSError):
            with smoke.spawn_window():
                raise OSError("could not exec app.main")
        assert not smoke.SPAWN_WINDOW.is_set()

    def test_a_recorded_signal_outranks_the_launch_failure(self, monkeypatch):
        """The operator asked to stop; a stale OSError must not hide that."""
        handlers = install_handlers_into(monkeypatch)
        with pytest.raises(SystemExit):
            with smoke.spawn_window():
                handlers[smoke.signal.SIGTERM](smoke.signal.SIGTERM, None)
                raise OSError("could not exec app.main")
        assert not smoke.SPAWN_WINDOW.is_set()

    def test_after_a_clean_window_a_signal_still_unwinds_immediately(self, monkeypatch):
        handlers = install_handlers_into(monkeypatch)
        with smoke.spawn_window():
            pass
        with pytest.raises(SystemExit):
            handlers[smoke.signal.SIGTERM](smoke.signal.SIGTERM, None)
        assert smoke.PENDING_SIGNALS == []


class TestSignalInsideSpawnWindow:
    """End to end through ``main()``: the signal arrives with ``proc`` unset.

    Before the guard this run terminated nothing, removed the root under a live
    child and printed a PASS verdict while ``main()`` claimed the child had been
    terminated and the root removed.
    """

    def test_main_terminates_the_child_and_removes_the_root(self, monkeypatch, capsys):
        launched: list[subprocess.Popen] = []
        seen: dict = {}

        def stub_launch(root, log_path, env):
            # A real child in its own session, like app.main, so terminate_child()
            # has to reach a real process group for this test to pass.
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                start_new_session=True,
            )
            launched.append(proc)
            seen["root"], seen["log"] = root, log_path
            log_path.write_text("INFO:     Application startup complete.\n")
            # Deliver it the way a wrapper's `kill -TERM` does: a real signal,
            # handled by the handler main() installed, inside the spawn window.
            os.kill(os.getpid(), signal.SIGTERM)
            return proc

        monkeypatch.setattr(smoke, "_launch_child", stub_launch)
        previous = save_signal_handlers()
        try:
            code = smoke.main(["--timeout", "5"])
        finally:
            restore_signal_handlers(previous)
            for proc in launched:
                if proc.poll() is None:  # only on a regression: a stray child
                    proc.kill()
                    proc.wait(timeout=10)

        out = capsys.readouterr().out
        assert code == 1
        # The verdict is the interrupt, not a clean run.
        assert "[FAIL] interrupted" in out
        assert "BOOT SMOKE PASSED" not in out
        # The child was reached: terminate_child() SIGTERMed its process group.
        assert launched[0].returncode == -signal.SIGTERM
        # The root was removed only after the child was gone.
        assert not seen["root"].exists()
        assert "[PASS] cleanup" in out
        # The post-condition scanned the log while it still existed.
        assert "[PASS] no-backend-contact" in out

    def test_a_signal_before_the_spawn_still_unwinds_immediately(self, monkeypatch, capsys):
        """Outside the window nothing changed: no root, no child, one honest line."""
        def land_before_the_spawn(_repo):
            os.kill(os.getpid(), signal.SIGTERM)
            return []

        monkeypatch.setattr(smoke, "list_config_sources", land_before_the_spawn)
        previous = save_signal_handlers()
        try:
            code = smoke.main([])
        finally:
            restore_signal_handlers(previous)

        out = capsys.readouterr().out
        assert code == 1
        assert "[PASS] ports" in out
        assert "[FAIL] interrupted" in out
        # It unwound where it arrived: the throwaway root was never created.
        assert "[PASS] temp-root" not in out
        assert "[PASS] cleanup" not in out
