"""Unit tests for scripts/verify_post_restart.py.

Every HTTP, systemd and journal surface is injected through
:class:`verify_post_restart.Context`, so no test here touches the network, the
live service or systemd.  The branches that matter most are the ones a
verifier can fake: a down service must FAIL, a shipped-default destination
policy must FAIL, and an audit record that carries a payload must FAIL.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys

import pytest
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

_SPEC = importlib.util.spec_from_file_location(
    "verify_post_restart", REPO / "scripts" / "verify_post_restart.py"
)
assert _SPEC is not None and _SPEC.loader is not None
verify = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("verify_post_restart", verify)
_SPEC.loader.exec_module(verify)

UTC = timezone.utc


# ── Fakes ──────────────────────────────────────────────────────────────


class FakeHTTP:
    """Deterministic stand-in for the probe callable; records every call."""

    def __init__(self, routes: dict[tuple[str, str], object] | None = None) -> None:
        self.routes = routes or {}
        self.calls: list[dict[str, object]] = []

    def __call__(
        self,
        method: str,
        path: str,
        *,
        key: str | None = None,
        headers=None,
        body=None,
        declared_content_length=None,
        timeout=None,
    ) -> "verify.Response":
        self.calls.append(
            {
                "method": method,
                "path": path,
                "key": key,
                "headers": dict(headers or {}),
                "body": body,
                "declared_content_length": declared_content_length,
            }
        )
        route = self.routes.get((method, path))
        if route is None:
            route = self.routes.get((method, path.split("?")[0]))
        if route is None:
            raise AssertionError(f"unexpected probe {method} {path}")
        if callable(route):
            return route()
        return route


def response(status: int = 200, payload=None, *, text: str | None = None, headers=None) -> "verify.Response":
    body = text.encode() if text is not None else json.dumps(payload if payload is not None else {}).encode()
    return verify.Response(status=status, headers=headers or {}, body=body)


class Completed:
    """Minimal ``subprocess.CompletedProcess`` stand-in."""

    def __init__(self, stdout: str, returncode: int = 0, stderr: str = "") -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def completed(stdout: str, returncode: int = 0, stderr: str = "") -> Completed:
    return Completed(stdout, returncode, stderr)


def key_choice(name: str = "test-key", token: str = "token-value", declared=None, mode: str = "explicit"):
    return verify.KeyChoice(
        token=token,
        name=name,
        declared_scopes=declared,
        mode=mode,
        fingerprint="fp-" + name,
    )


BASE_CONFIG: dict = {
    "queue": {"max_concurrent": 1, "queue_timeout_seconds": 1800},
    "capture": {"enabled": True},
    "providers": {"ai-node-local": {"enabled": True}},
    "admission": {
        "max_body_bytes": 33554432,
        "queue_max_depth": 32,
        "queue_full_retry_after_seconds": 60,
        "rate_limit": {"requests_per_minute": 300, "burst": 300},
    },
    "destination_policy": {
        "schemes": ["http", "https"],
        "allow": [
            {"host": "127.0.0.1", "ports": [11440]},
            {"host": "192.168.1.245", "ports": [11440, 11441, 11450, 11451], "cleartext_credentials": True},
            {"host": "openrouter.ai", "ports": [443]},
        ],
    },
}


def make_ctx(**overrides) -> "verify.Context":
    """Build a Context whose host surfaces are all fakes."""
    defaults = dict(
        unit="guardian-llmprovider-gateway",
        scheme="https",
        host="127.0.0.1",
        port=11435,
        repo_root=REPO,
        ca_file="/tmp/fake-ca.pem",
        insecure=False,
        tls_server_name="localhost",
        timeout=5.0,
        journal_lines=1000,
        http=FakeHTTP(),
        systemctl=lambda unit, props, unix: {},
        journal=lambda since, lines: [],
        read_proc_cwd=lambda pid: None,
        read_proc_environ=lambda pid: {},
        config=json.loads(json.dumps(BASE_CONFIG)),
        admin_key=key_choice("admin"),
        client_key=key_choice("client"),
        capture_key=key_choice("capture"),
        legacy_key=key_choice("legacy", mode="grace"),
        service_start=1_700_000_000.0,
        service_reachable=True,
        service={},
    )
    defaults.update(overrides)
    return verify.Context(**defaults)


def audit_record(**fields) -> dict:
    """A schema-shaped audit record; callers add forbidden fields deliberately."""
    from app.proxy.audit import RECORD_FIELDS

    record = {name: None for name in RECORD_FIELDS}
    record.update(
        {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "event": "audit",
            "surface": "proxy",
            "decision": "allow",
            "reason": "scope_granted",
            "method": "GET",
            "route": "/api/tags",
            "required_scope": "client",
            "scopes": ["client"],
            "status": 200,
            "key_fingerprint": "fp-client",
        }
    )
    record.update(fields)
    return record


def audit_line(**fields) -> str:
    return "📋 audit " + json.dumps(audit_record(**fields), sort_keys=True, separators=(",", ":"))


def seed_media(
    media_dir: Path,
    *,
    file_mode: int | None = None,
    directory_mode: int | None = None,
    mtime: float | None = None,
    write_file: bool = True,
) -> Path:
    """Create the media tree exactly the way the service does.

    The modes are handed to :class:`CaptureConfig` and applied by
    ``app.capture.media`` itself, so the fixture exercises the real writer
    instead of a test-side chmod, and the test never states a permission mask
    of its own.
    """
    from app.capture.config import CaptureConfig
    from app.capture.media import _ensure_media_dir, _write_media_file

    overrides = {}
    if file_mode is not None:
        overrides["file_mode"] = file_mode
    if directory_mode is not None:
        overrides["directory_mode"] = directory_mode
    config = CaptureConfig(**overrides)
    media_dir.mkdir(parents=True, exist_ok=True)
    _ensure_media_dir(media_dir, config)
    if not write_file:
        return media_dir
    rel, _digest = _write_media_file(media_dir, "probe", 1, b"payload", "image/png", config)
    # The writer names the file (#169: content-addressed), so take its name
    # rather than assuming one; the fixture must not restate the naming scheme.
    path = media_dir / Path(rel).name
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


# ── service identity ───────────────────────────────────────────────────


SERVICE_FACTS = {
    "ActiveState": "active",
    "SubState": "running",
    "MainPID": "4242",
    "ActiveEnterTimestamp": "1700000000",
}


def service_ctx(**overrides):
    data = dict(service=dict(SERVICE_FACTS))
    data.update(overrides)
    return make_ctx(**data)


def test_service_identity_passes_when_mainpid_owns_listener(monkeypatch):
    monkeypatch.setattr(verify, "listener_pids", lambda host, port: ([4242], "ss"))
    result = verify.check_service_identity(service_ctx())
    assert result.status == verify.PASS
    assert "4242" in result.detail


def test_service_identity_fails_when_unit_inactive(monkeypatch):
    monkeypatch.setattr(verify, "listener_pids", lambda host, port: ([4242], "ss"))
    ctx = service_ctx(service={"ActiveState": "failed", "MainPID": "4242"})
    result = verify.check_service_identity(ctx)
    assert result.status == verify.FAIL
    assert "failed" in result.detail


def test_service_identity_fails_on_stale_process(monkeypatch):
    """Active + a listener owned by *another* pid is exactly the stale deploy."""
    monkeypatch.setattr(verify, "listener_pids", lambda host, port: ([999], "ss"))
    result = verify.check_service_identity(service_ctx())
    assert result.status == verify.FAIL
    assert "stale" in result.detail


def test_service_identity_fails_without_a_listener(monkeypatch):
    monkeypatch.setattr(verify, "listener_pids", lambda host, port: ([], "proc"))
    result = verify.check_service_identity(service_ctx())
    assert result.status == verify.FAIL
    assert "nobody listens" in result.detail


def test_service_identity_fails_when_systemd_is_silent():
    result = verify.check_service_identity(make_ctx(service={}))
    assert result.status == verify.FAIL


# ── queue wait budget ──────────────────────────────────────────────────


def test_queue_wait_budget_passes():
    http = FakeHTTP(
        {("GET", "/v1/queue/status"): response(200, {"queue_timeout_enforced": True, "queue_timeout_s": 1800})}
    )
    result = verify.check_queue_wait_budget(make_ctx(http=http))
    assert result.status == verify.PASS
    assert "1800" in result.detail


def test_queue_wait_budget_fails_when_not_enforced():
    http = FakeHTTP(
        {("GET", "/v1/queue/status"): response(200, {"queue_timeout_enforced": False, "queue_timeout_s": 1800})}
    )
    result = verify.check_queue_wait_budget(make_ctx(http=http))
    assert result.status == verify.FAIL
    assert "queue_timeout_enforced" in result.detail


def test_queue_wait_budget_fails_on_config_mismatch():
    http = FakeHTTP(
        {("GET", "/v1/queue/status"): response(200, {"queue_timeout_enforced": True, "queue_timeout_s": 300})}
    )
    result = verify.check_queue_wait_budget(make_ctx(http=http))
    assert result.status == verify.FAIL
    assert "1800" in result.detail


# ── capture modes ──────────────────────────────────────────────────────


def test_capture_modes_passes(tmp_path, monkeypatch):
    media = tmp_path / "media"
    seed_media(media, file_mode=0o640, directory_mode=0o750)
    monkeypatch.setattr(verify, "_capture_root", lambda ctx: (media, 0o750, 0o640))
    result = verify.check_capture_modes(make_ctx(http=capture_status_http()))
    assert result.status == verify.PASS


def test_capture_modes_fails_on_a_drifted_directory(tmp_path, monkeypatch):
    """The live media/ tree drifted to 0755 before #54; any non-0750 must fail.

    ``CaptureConfig`` refuses a world-accessible mode by design, so the fixture
    drifts to 0o640 (group-readable, no execute) — the point under test is that
    the observed mode must equal the configured one.
    """
    media = tmp_path / "media"
    seed_media(media, file_mode=0o640, directory_mode=0o640, write_file=False)
    monkeypatch.setattr(verify, "_capture_root", lambda ctx: (media, 0o750, 0o640))
    result = verify.check_capture_modes(make_ctx(http=capture_status_http()))
    assert result.status == verify.FAIL
    assert "0o640" in result.detail


def test_capture_modes_fails_on_loose_file_after_restart(tmp_path, monkeypatch):
    media = tmp_path / "media"
    seed_media(media, file_mode=0o600, directory_mode=0o750)
    monkeypatch.setattr(verify, "_capture_root", lambda ctx: (media, 0o750, 0o640))
    result = verify.check_capture_modes(make_ctx(http=capture_status_http()))
    assert result.status == verify.FAIL
    assert "0o600" in result.detail


def test_capture_modes_skips_file_mode_without_a_new_file(tmp_path, monkeypatch):
    media = tmp_path / "media"
    seed_media(media, file_mode=0o600, directory_mode=0o750, mtime=1_600_000_000.0)
    monkeypatch.setattr(verify, "_capture_root", lambda ctx: (media, 0o750, 0o640))
    monkeypatch.setattr(verify, "CAPTURE_MEDIA_WAIT_S", 0.0)
    result = verify.check_capture_modes(make_ctx(http=capture_status_http()))
    assert result.status == verify.SKIP
    assert "unverified" in result.detail


def _capture_clock():
    """A deterministic clock/sleep pair that never waits in real time."""
    now = {"t": 0.0}

    def sleep(delay: float) -> None:
        now["t"] += delay

    def monotonic() -> float:
        return now["t"]

    return now, sleep, monotonic


def _write_new_media_file(media: Path, *, file_mode: int) -> None:
    from app.capture.config import CaptureConfig
    from app.capture.media import _write_media_file

    config = CaptureConfig(file_mode=file_mode, directory_mode=0o750)
    _write_media_file(media, "probe", 2, b"another-payload", "image/png", config)


def test_capture_modes_polls_a_bounded_time_before_skipping(tmp_path, monkeypatch):
    media = tmp_path / "media"
    seed_media(media, file_mode=0o640, directory_mode=0o750, write_file=False)
    monkeypatch.setattr(verify, "_capture_root", lambda ctx: (media, 0o750, 0o640))
    monkeypatch.setattr(verify, "CAPTURE_MEDIA_WAIT_S", 0.5)
    monkeypatch.setattr(verify, "CAPTURE_MEDIA_POLL_S", 0.2)
    now, sleep, monotonic = _capture_clock()
    result = verify.check_capture_modes(
        make_ctx(http=capture_status_http(), sleep=sleep, monotonic=monotonic)
    )
    assert result.status == verify.SKIP
    assert "unverified" in result.detail
    assert result.observed["media_polls"] == 3
    assert now["t"] == pytest.approx(0.5)


def test_capture_modes_checks_a_file_that_appears_during_the_poll(tmp_path, monkeypatch):
    media = tmp_path / "media"
    seed_media(media, file_mode=0o640, directory_mode=0o750, write_file=False)
    monkeypatch.setattr(verify, "_capture_root", lambda ctx: (media, 0o750, 0o640))
    monkeypatch.setattr(verify, "CAPTURE_MEDIA_WAIT_S", 1.0)
    monkeypatch.setattr(verify, "CAPTURE_MEDIA_POLL_S", 0.25)
    now, sleep, monotonic = _capture_clock()

    def sleep_then_write(delay: float) -> None:
        sleep(delay)
        if now["t"] == pytest.approx(0.25):
            _write_new_media_file(media, file_mode=0o640)

    result = verify.check_capture_modes(
        make_ctx(http=capture_status_http(), sleep=sleep_then_write, monotonic=monotonic)
    )
    assert result.status == verify.PASS
    assert result.observed["media_polls"] == 1
    assert result.observed["files_since_restart"] == 1


def test_capture_modes_fails_on_a_wrong_mode_file_found_during_the_poll(tmp_path, monkeypatch):
    media = tmp_path / "media"
    seed_media(media, file_mode=0o640, directory_mode=0o750, write_file=False)
    monkeypatch.setattr(verify, "_capture_root", lambda ctx: (media, 0o750, 0o640))
    monkeypatch.setattr(verify, "CAPTURE_MEDIA_WAIT_S", 1.0)
    monkeypatch.setattr(verify, "CAPTURE_MEDIA_POLL_S", 0.25)
    now, sleep, monotonic = _capture_clock()

    def sleep_then_write(delay: float) -> None:
        sleep(delay)
        if now["t"] == pytest.approx(0.25):
            _write_new_media_file(media, file_mode=0o600)

    result = verify.check_capture_modes(
        make_ctx(http=capture_status_http(), sleep=sleep_then_write, monotonic=monotonic)
    )
    assert result.status == verify.FAIL
    assert "0o600" in result.detail


def test_capture_modes_fails_when_the_service_reports_wrong_modes(tmp_path, monkeypatch):
    media = tmp_path / "media"
    seed_media(media, file_mode=0o640, directory_mode=0o750)
    http = FakeHTTP(
        {("GET", "/api/capture/status"): response(200, {"config": {"file_mode": "0o600", "directory_mode": "0o750"}})}
    )
    monkeypatch.setattr(verify, "_capture_root", lambda ctx: (media, 0o750, 0o640))
    result = verify.check_capture_modes(make_ctx(http=http))
    assert result.status == verify.FAIL
    assert "0o600" in result.detail


# ── dead code (issue #84: judged against the deployed code only) ───────

#: A `server.py` shaped like the post-#47 module: auth-shaped handler, no
#: `get_version`.
CLEAN_SERVER = '''
async def proxy_tags_ollama(client_id: str = Depends(verify_api_key)):
    return {}
'''

#: A `server.py` shaped like the pre-#47 module the live process still loaded.
STALE_SERVER = (
    CLEAN_SERVER
    + '''
async def get_version(client_id: str = Depends(verify_api_key)):
    """Mimic Ollama version endpoint"""
    return {"version": "0.1.27"}
'''
)


def deployed_tree(tmp_path: Path, source: str, *, mtime: float = 1_600_000_000.0) -> Path:
    """Write a deployed `app/proxy/server.py` whose mtime predates the process."""
    root = tmp_path / "deployed"
    module = root / "app" / "proxy" / "server.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(source)
    os.utime(module, (mtime, mtime))
    return root


def dead_code_ctx(root: Path | None, *, status: int = 404, **overrides):
    """A context whose "process" started *after* the fixture file was written.

    Production order is checkout → restart, so the loaded module's mtime and
    ctime are both older than the process start.  A fixture file necessarily has
    ``ctime = now``, hence the fake start a minute in the future; the failure
    cases pass their own ``service_start``.
    """
    http = FakeHTTP({("GET", "/api/version"): response(status, {"detail": "not found"})})
    data = dict(
        http=http,
        deployment=verify.Deployment(root=root, main_pid=4242, proc_cwd=str(root or ""),
                                      origin="/proc/4242/cwd"),
        service_start=time.time() + 60.0,
    )
    data.update(overrides)
    return make_ctx(**data)


def test_dead_code_removed_passes_on_the_deployed_module(tmp_path):
    root = deployed_tree(tmp_path, CLEAN_SERVER)
    result = verify.check_dead_code_removed(dead_code_ctx(root))
    assert result.status == verify.PASS
    assert str(root / "app" / "proxy" / "server.py") in result.detail
    assert verify.DEAD_CODE_ROUTE in result.detail


def test_dead_code_removed_fails_when_the_process_still_serves_the_route(tmp_path):
    """A served `/api/version` is the old code, whatever the script's tree says."""
    root = deployed_tree(tmp_path, CLEAN_SERVER)
    result = verify.check_dead_code_removed(dead_code_ctx(root, status=200))
    assert result.status == verify.FAIL
    assert "/api/version" in result.detail
    assert "200" in result.detail


def test_dead_code_removed_fails_on_the_running_old_code_not_the_script_tree(tmp_path):
    """The regression that motivated issue #84.

    The deployed module still defines ``get_version`` while this checkout (the
    script's own tree) does not.  The old import-based check imported the
    *script's* module and reported PASS for code that was not running.
    """
    own_module = REPO / "app" / "proxy" / "server.py"
    assert "def get_version" not in own_module.read_text()  # the script's tree is clean
    root = deployed_tree(tmp_path, STALE_SERVER)
    result = verify.check_dead_code_removed(dead_code_ctx(root))
    assert result.status == verify.FAIL
    assert "get_version" in result.detail
    assert str(root) in result.detail


def test_dead_code_removed_fails_when_the_file_is_newer_than_the_process(tmp_path):
    """A file edited after the start is not the code the process loaded."""
    root = deployed_tree(tmp_path, CLEAN_SERVER, mtime=time.time())
    ctx = dead_code_ctx(root, service_start=time.time() - 3600.0)
    result = verify.check_dead_code_removed(ctx)
    assert result.status == verify.FAIL
    assert "modified after the process started" in result.detail
    assert "mtime" in result.detail


def test_dead_code_removed_fails_on_a_timestamp_preserving_replacement(tmp_path):
    """`rsync -a` keeps mtime; ctime still proves the file was placed after start.

    PR-Piet on #84: only-mtime freshness would let a timestamp-preserving deploy
    slip a module with ``get_version`` past the check, because the old unrouted
    handler also answers 404 — the route prong alone cannot tell them apart.
    """
    root = deployed_tree(tmp_path, STALE_SERVER, mtime=1_600_000_000.0)  # mtime "old"
    assert (root / "app" / "proxy" / "server.py").stat().st_mtime == 1_600_000_000.0
    ctx = dead_code_ctx(root, service_start=time.time() - 3600.0)
    result = verify.check_dead_code_removed(ctx)
    assert result.status == verify.FAIL
    assert "ctime" in result.detail
    assert "get_version" not in result.detail  # failed on freshness, not on the symbol


def test_dead_code_removed_skips_when_the_deployed_root_is_unknown():
    ctx = dead_code_ctx(None, deployment=verify.Deployment(reason="no MainPID"))
    result = verify.check_dead_code_removed(ctx)
    assert result.status == verify.SKIP
    assert "unknown" in result.detail


# ── privilege scopes ───────────────────────────────────────────────────


def test_scope_grace_passes_with_the_journal_line(monkeypatch):
    monkeypatch.setattr(verify, "_grace_deadline", lambda: "2099-01-01T00:00:00+00:00")
    line = (
        'WARNING ⏳ scope-grace {"event":"scope_grace","key":"legacy",'
        '"route":"GET /api/status","missing_scope":"admin"}'
    )
    ctx = make_ctx(
        http=FakeHTTP({("GET", "/api/status"): response(200, {"backend_state": "alive"})}),
        journal=lambda since, lines: [line],
    )
    result = verify.check_privilege_scope_grace(ctx)
    assert result.status == verify.PASS
    assert "client-only" in result.detail


def test_scope_grace_fails_without_the_journal_line(monkeypatch):
    monkeypatch.setattr(verify, "_grace_deadline", lambda: "2099-01-01T00:00:00+00:00")
    ctx = make_ctx(
        http=FakeHTTP({("GET", "/api/status"): response(200, {})}),
        journal=lambda since, lines: ["INFO unrelated line"],
    )
    result = verify.check_privilege_scope_grace(ctx)
    assert result.status == verify.FAIL
    assert "scope-grace" in result.detail


def test_scope_grace_skips_without_a_legacy_key():
    result = verify.check_privilege_scope_grace(make_ctx(legacy_key=None))
    assert result.status == verify.SKIP
    assert "legacy" in result.detail


def test_scope_grace_passes_when_denied_after_the_window_closed(monkeypatch):
    monkeypatch.setattr(verify, "_grace_deadline", lambda: "2026-11-11T00:00:00+00:00")
    ctx = make_ctx(
        http=FakeHTTP({("GET", "/api/status"): response(403, {"detail": {"error": "insufficient_scope"}})})
    )
    result = verify.check_privilege_scope_grace(ctx)
    assert result.status == verify.PASS
    assert "client-only" in result.detail
    assert "insufficient_scope" in result.detail
    assert result.observed["grace_window_closed"] is True
    assert result.observed["declared_scopes"] is None


@pytest.mark.parametrize("status", [200, 204])
def test_scope_grace_fails_when_the_legacy_key_is_allowed_after_the_window_closed(
    monkeypatch, status
):
    monkeypatch.setattr(verify, "_grace_deadline", lambda: "2026-11-11T00:00:00+00:00")
    ctx = make_ctx(
        http=FakeHTTP({("GET", "/api/status"): response(status, {"backend_state": "alive"})})
    )
    result = verify.check_privilege_scope_grace(ctx)
    assert result.status == verify.FAIL
    assert "unexpectedly allowed" in result.detail
    assert f"HTTP {status}" in result.detail


@pytest.mark.parametrize("status", [401, 503])
def test_scope_grace_fails_on_another_status_after_the_window_closed(monkeypatch, status):
    monkeypatch.setattr(verify, "_grace_deadline", lambda: "2026-11-11T00:00:00+00:00")
    ctx = make_ctx(
        http=FakeHTTP({("GET", "/api/status"): response(status, {"detail": "unexpected"})})
    )
    result = verify.check_privilege_scope_grace(ctx)
    assert result.status == verify.FAIL
    assert f"HTTP {status}" in result.detail
    assert "instead of a 403 insufficient_scope denial" in result.detail
    assert "cannot prove the legacy key is client-only" in result.detail
    assert "unexpectedly allowed" not in result.detail


def test_scope_grace_fails_when_a_closed_window_denial_is_not_insufficient_scope(monkeypatch):
    monkeypatch.setattr(verify, "_grace_deadline", lambda: "2026-11-11T00:00:00+00:00")
    ctx = make_ctx(
        http=FakeHTTP({("GET", "/api/status"): response(403, {"detail": "forbidden"})})
    )
    result = verify.check_privilege_scope_grace(ctx)
    assert result.status == verify.FAIL
    assert "insufficient_scope" in result.detail


def test_scope_grace_fails_when_the_legacy_key_declares_scopes_after_the_window_closed(monkeypatch):
    monkeypatch.setattr(verify, "_grace_deadline", lambda: "2026-11-11T00:00:00+00:00")
    ctx = make_ctx(
        http=FakeHTTP({("GET", "/api/status"): response(403, {"detail": {"error": "insufficient_scope"}})}),
        legacy_key=key_choice("legacy", declared=("admin",), mode="explicit"),
    )
    result = verify.check_privilege_scope_grace(ctx)
    assert result.status == verify.FAIL
    assert "grant" in result.detail


def test_scope_grace_fails_when_denied_before_the_window_closed(monkeypatch):
    monkeypatch.setattr(verify, "_grace_deadline", lambda: "2099-01-01T00:00:00+00:00")
    ctx = make_ctx(
        http=FakeHTTP({("GET", "/api/status"): response(403, {"detail": {"error": "insufficient_scope"}})})
    )
    result = verify.check_privilege_scope_grace(ctx)
    assert result.status == verify.FAIL
    assert "before the configured grace deadline" in result.detail


def test_scope_grace_fails_when_the_key_declares_the_scope(monkeypatch):
    monkeypatch.setattr(verify, "_grace_deadline", lambda: "2099-01-01T00:00:00+00:00")
    ctx = make_ctx(
        http=FakeHTTP({("GET", "/api/status"): response(200, {})}),
        legacy_key=key_choice("legacy", declared=("admin",), mode="explicit"),
    )
    result = verify.check_privilege_scope_grace(ctx)
    assert result.status == verify.FAIL
    assert "grant, not grace" in result.detail


# ── metrics gate ───────────────────────────────────────────────────────


class SplitAuthHTTP:
    """Answers ``/metrics`` differently with and without a key."""

    def __init__(self, anonymous_status: int = 401, client_status: int = 200) -> None:
        self.anonymous_status = anonymous_status
        self.client_status = client_status
        self.calls: list[bool] = []

    def __call__(self, method, path, **kwargs):
        self.calls.append(bool(kwargs.get("key")))
        if kwargs.get("key"):
            return response(self.client_status, text="guardian_queue_depth 0\n")
        return response(self.anonymous_status, {"detail": "unauthorized"})


def metrics_http(anonymous_status: int = 401, client_status: int = 200):
    http = SplitAuthHTTP(anonymous_status, client_status)
    return http, http.calls


def test_metrics_gate_passes():
    http, calls = metrics_http()
    result = verify.check_metrics_gate(make_ctx(http=http))
    assert result.status == verify.PASS
    assert calls == [False, True]


def test_metrics_gate_fails_when_anonymous_access_is_allowed():
    http, _ = metrics_http(anonymous_status=200)
    result = verify.check_metrics_gate(make_ctx(http=http))
    assert result.status == verify.FAIL
    assert "401" in result.detail


# ── destination allowlist (issue #84: the live policy, not a YAML file) ─


def live_policy(**overrides) -> dict:
    """The `/api/status` → `policy` report a deployed process sends."""
    policy = {
        "source": "config",
        "schemes": ["http", "https"],
        "entries": [
            {"host": "127.0.0.1", "ports": [11440], "cleartext_credentials": False},
            {"host": "192.168.1.245", "ports": [11440, 11441, 11450, 11451],
             "cleartext_credentials": True},
            {"host": "openrouter.ai", "ports": [443], "cleartext_credentials": False},
        ],
        "cleartext_hops": ["http://192.168.1.245:11440", "http://192.168.1.245:11441",
                           "http://192.168.1.245:11450", "http://192.168.1.245:11451"],
    }
    policy.update(overrides)
    return policy


def policy_http(policy: dict | None = None, status: int = 200) -> FakeHTTP:
    body = {"policy": live_policy() if policy is None else policy}
    return FakeHTTP({("GET", "/api/status"): response(status, body)})


def test_destination_allowlist_passes_on_the_live_policy():
    result = verify.check_destination_allowlist(make_ctx(http=policy_http()))
    assert result.status == verify.PASS
    assert "cleartext" in result.detail


def test_destination_allowlist_fails_on_shipped_default_even_with_a_local_yaml():
    """The exact false PASS of issue #84: a local `destination_policy` block.

    ``BASE_CONFIG`` declares the allowlist, so the old YAML-based check passed —
    while the running process reports ``source=shipped-default``.
    """
    assert "destination_policy" in BASE_CONFIG
    result = verify.check_destination_allowlist(
        make_ctx(http=policy_http(live_policy(source="shipped-default")))
    )
    assert result.status == verify.FAIL
    assert "shipped-default" in result.detail


def test_destination_allowlist_fails_when_the_hop_is_not_flagged():
    policy = live_policy()
    policy["entries"][1]["cleartext_credentials"] = False
    result = verify.check_destination_allowlist(make_ctx(http=policy_http(policy)))
    assert result.status == verify.FAIL
    assert "not flagged" in result.detail


def test_destination_allowlist_fails_when_a_port_is_missing():
    policy = live_policy()
    policy["entries"][1]["ports"] = [11440, 11441]
    result = verify.check_destination_allowlist(make_ctx(http=policy_http(policy)))
    assert result.status == verify.FAIL
    assert "ports" in result.detail


def test_destination_allowlist_fails_when_the_process_reports_no_policy():
    """An older process has no `policy` block: no verdict, and never a PASS."""
    http = FakeHTTP({("GET", "/api/status"): response(200, {"backend_state": "alive"})})
    result = verify.check_destination_allowlist(make_ctx(http=http))
    assert result.status == verify.FAIL
    assert "no 'policy' block" in result.detail


def test_destination_allowlist_skips_without_a_usable_key():
    result = verify.check_destination_allowlist(make_ctx(admin_key=None, client_key=None))
    assert result.status == verify.SKIP
    assert "/api/status" in result.detail


# ── admission bounds ───────────────────────────────────────────────────


def admission_http(depth: int = 32, oversized_status: int = 413, limit_bytes: int | None = 33554432, metric: bool = True):
    metrics_text = (
        'guardian_admission_rejections_total{limit="admission.max_body_bytes"} 1.0\n' if metric else ""
    )
    return FakeHTTP(
        {
            ("GET", "/v1/queue/status"): response(200, {"max_queue_depth": depth}),
            ("POST", "/v1/chat/completions"): response(
                oversized_status,
                {"detail": {"error": "request_too_large", "limit_bytes": limit_bytes}}
                if oversized_status == 413
                else {"detail": {"error": "nope"}},
            ),
            ("GET", "/metrics"): response(200, text=metrics_text),
        }
    )


def test_admission_bounds_passes_and_uploads_no_bytes():
    http = admission_http()
    result = verify.check_admission_bounds(make_ctx(http=http))
    assert result.status == verify.PASS
    oversized = [call for call in http.calls if call["method"] == "POST"][0]
    assert oversized["declared_content_length"] == 33554432 + 1
    assert oversized["body"] is None  # the bound refuses a declared size; nothing is uploaded


def test_admission_bounds_fails_without_max_queue_depth():
    result = verify.check_admission_bounds(make_ctx(http=admission_http(depth=None)))
    assert result.status == verify.FAIL
    assert "max_queue_depth" in result.detail


def test_admission_bounds_fails_when_the_config_does_not_declare_the_bound():
    config = json.loads(json.dumps(BASE_CONFIG))
    config.pop("admission")
    result = verify.check_admission_bounds(make_ctx(http=admission_http(), config=config))
    assert result.status == verify.FAIL
    assert "shipped default" in result.detail


def test_admission_bounds_fails_without_the_rejection_metric():
    result = verify.check_admission_bounds(make_ctx(http=admission_http(metric=False)))
    assert result.status == verify.FAIL
    assert "guardian_admission_rejections_total" in result.detail


def test_admission_bounds_fails_when_the_body_is_accepted():
    result = verify.check_admission_bounds(make_ctx(http=admission_http(oversized_status=200)))
    assert result.status == verify.FAIL
    assert "413" in result.detail


# ── metadata audit ─────────────────────────────────────────────────────


def tags_http(status: int = 200):
    return FakeHTTP({("GET", "/api/tags"): response(status, {"models": []})})


def test_metadata_audit_passes_with_one_clean_record():
    ctx = make_ctx(http=tags_http(), journal=lambda since, lines: [audit_line()])
    result = verify.check_metadata_audit(ctx)
    assert result.status == verify.PASS
    assert "1 record" in result.detail


def test_metadata_audit_fails_when_the_record_carries_a_payload():
    ctx = make_ctx(
        http=tags_http(),
        journal=lambda since, lines: [audit_line(payload={"messages": ["secret prompt"]})],
    )
    result = verify.check_metadata_audit(ctx)
    assert result.status == verify.FAIL
    assert "payload" in result.detail


def test_metadata_audit_fails_when_the_record_has_extra_fields():
    ctx = make_ctx(http=tags_http(), journal=lambda since, lines: [audit_line(headers={"authorization": "x"})])
    result = verify.check_metadata_audit(ctx)
    assert result.status == verify.FAIL


def test_metadata_audit_fails_on_more_than_one_record():
    ctx = make_ctx(http=tags_http(), journal=lambda since, lines: [audit_line(), audit_line()])
    result = verify.check_metadata_audit(ctx)
    assert result.status == verify.FAIL
    assert "found 2" in result.detail


def test_metadata_audit_fails_when_the_marker_is_echoed():
    ctx = make_ctx(
        http=tags_http(),
        journal=lambda since, lines: [audit_line(detail="SHOULD-NEVER-BE-LOGGED")],
    )
    result = verify.check_metadata_audit(ctx)
    assert result.status == verify.FAIL
    assert "echoes" in result.detail


def test_metadata_audit_fails_on_a_refused_probe():
    ctx = make_ctx(http=tags_http(status=500), journal=lambda since, lines: [audit_line()])
    result = verify.check_metadata_audit(ctx)
    assert result.status == verify.FAIL


def test_metadata_audit_ignores_records_older_than_the_probe():
    stale = audit_line(ts="2020-01-01T00:00:00.000Z")
    ctx = make_ctx(http=tags_http(), journal=lambda since, lines: [stale])
    result = verify.check_metadata_audit(ctx)
    assert result.status == verify.FAIL
    assert "found 0" in result.detail


# ── log sanitizer ──────────────────────────────────────────────────────


def test_log_sanitizer_passes_on_clean_lines():
    ctx = make_ctx(journal=lambda since, lines: ["INFO Guardian: started", "INFO Auth: ok"])
    result = verify.check_log_sanitizer(ctx)
    assert result.status == verify.PASS


def test_log_sanitizer_fails_on_a_bearer_value():
    ctx = make_ctx(journal=lambda since, lines: ["INFO outbound Authorization: Bearer abcdef1234567890"])
    result = verify.check_log_sanitizer(ctx)
    assert result.status == verify.FAIL
    assert "credential shape" in result.detail
    assert "abcdef1234567890" not in result.detail  # the failure line itself is redacted


def test_log_sanitizer_skips_on_an_empty_journal():
    result = verify.check_log_sanitizer(make_ctx(journal=lambda since, lines: []))
    assert result.status == verify.SKIP


# ── endpoint confinement ───────────────────────────────────────────────


def confinement_http(dot_status: int = 400, encoded_status: int = 400, models_status: int = 200):
    return FakeHTTP(
        {
            ("GET", "/v1/../slots"): response(dot_status, {"detail": {"reason": "path_not_allowed"}}),
            ("GET", "/v1/%252e%252e/slots"): response(
                encoded_status, {"detail": {"reason": "path_not_allowed"}}
            ),
            ("GET", "/v1/models"): response(models_status, {"data": []}),
        }
    )


def test_endpoint_confinement_passes():
    result = verify.check_endpoint_confinement(make_ctx(http=confinement_http()))
    assert result.status == verify.PASS


def test_endpoint_confinement_fails_when_the_path_escapes():
    result = verify.check_endpoint_confinement(make_ctx(http=confinement_http(dot_status=200)))
    assert result.status == verify.FAIL
    assert "path_not_allowed" in result.detail


def test_endpoint_confinement_fails_when_the_encoded_variant_escapes():
    result = verify.check_endpoint_confinement(make_ctx(http=confinement_http(encoded_status=200)))
    assert result.status == verify.FAIL


def test_endpoint_confinement_fails_when_a_legitimate_route_breaks():
    result = verify.check_endpoint_confinement(make_ctx(http=confinement_http(models_status=500)))
    assert result.status == verify.FAIL
    assert "/v1/models" in result.detail


# ── backend-death seam ─────────────────────────────────────────────────


def status_http(**overrides):
    payload = {
        "backend_state": "alive",
        "backend_death": None,
        "caretaker": {"configured": True, "reachable": True, "death_signal": "unsupported"},
    }
    payload.update(overrides)
    return FakeHTTP({("GET", "/api/status"): response(200, payload)})


def test_backend_death_seam_passes_fail_open():
    result = verify.check_backend_death_seam(make_ctx(http=status_http()))
    assert result.status == verify.PASS
    assert "fail-open" in result.detail


def test_backend_death_seam_passes_with_a_reported_death():
    ctx = make_ctx(
        http=status_http(backend_state="dead", backend_death={"cause": "oom"}, caretaker={"reachable": False})
    )
    result = verify.check_backend_death_seam(ctx)
    assert result.status == verify.PASS
    assert "recorded" in result.detail


def test_backend_death_seam_fails_on_an_unknown_state():
    result = verify.check_backend_death_seam(make_ctx(http=status_http(backend_state="healthy")))
    assert result.status == verify.FAIL


def test_backend_death_seam_fails_without_backend_death():
    payload = {"backend_state": "alive", "caretaker": {"reachable": True}}
    ctx = make_ctx(http=FakeHTTP({("GET", "/api/status"): response(200, payload)}))
    result = verify.check_backend_death_seam(ctx)
    assert result.status == verify.FAIL
    assert "backend_death" in result.detail


def test_backend_death_seam_fails_without_caretaker():
    ctx = make_ctx(http=status_http(caretaker=None))
    result = verify.check_backend_death_seam(ctx)
    assert result.status == verify.FAIL
    assert "caretaker.reachable" in result.detail


def test_backend_death_seam_skips_when_the_scope_is_missing():
    ctx = make_ctx(http=FakeHTTP({("GET", "/api/status"): response(403, {"detail": "insufficient_scope"})}))
    result = verify.check_backend_death_seam(ctx)
    assert result.status == verify.SKIP


# ── retained checks ────────────────────────────────────────────────────


def capture_status_http(**overrides):
    config = {
        "file_mode": "0o640",
        "directory_mode": "0o750",
        "enabled": True,
        "active": True,
        "cloud_capture": True,
        "per_client_opt_in": False,
        "retention_days": -1,
        "max_capture_bytes": -1,
    }
    config.update(overrides)
    return FakeHTTP({("GET", "/api/capture/status"): response(200, {"config": config, "writer": {"running": True}})})


def test_capture_pipeline_passes():
    result = verify.check_capture_pipeline(make_ctx(http=capture_status_http()))
    assert result.status == verify.PASS


def test_capture_pipeline_fails_when_the_writer_is_down():
    http = FakeHTTP(
        {
            ("GET", "/api/capture/status"): response(
                200,
                {
                    "config": {"enabled": True, "active": True, "cloud_capture": True, "per_client_opt_in": False,
                               "retention_days": -1, "max_capture_bytes": -1},
                    "writer": {"running": False},
                },
            )
        }
    )
    result = verify.check_capture_pipeline(make_ctx(http=http))
    assert result.status == verify.FAIL
    assert "writer" in result.detail


def test_capture_pipeline_skips_without_the_capture_scope():
    result = verify.check_capture_pipeline(make_ctx(capture_key=None))
    assert result.status == verify.SKIP


def test_key_store_passes(tmp_path, monkeypatch):
    from app.proxy import auth

    path = tmp_path / "guardian.keys.yaml"
    path.write_text("token-one:\n  name: one\ntoken-two:\n  name: two\n")
    monkeypatch.setattr(auth, "API_KEYS_FILE", path)
    ctx = make_ctx(keys={"token-one": {"name": "one"}, "token-two": {"name": "two"}})
    result = verify.check_key_store(ctx)
    assert result.status == verify.PASS
    assert "2 keys" in result.detail


def test_key_store_fails_when_entries_are_missing(tmp_path, monkeypatch):
    from app.proxy import auth

    path = tmp_path / "guardian.keys.yaml"
    path.write_text("token-one:\n  name: one\ntoken-two:\n  name: two\n")
    monkeypatch.setattr(auth, "API_KEYS_FILE", path)
    result = verify.check_key_store(make_ctx(keys={"token-one": {"name": "one"}}))
    assert result.status == verify.FAIL
    assert "declares 2" in result.detail


def test_config_deep_merge_passes():
    result = verify.check_config_deep_merge(make_ctx())
    assert result.status == verify.PASS


def test_config_deep_merge_fails_without_the_queue_section():
    result = verify.check_config_deep_merge(make_ctx(config={"capture": {}}))
    assert result.status == verify.FAIL
    assert "queue.max_concurrent" in result.detail


def catalog_http(**entries):
    def _route():
        return response(200, {"catalog": list(entries.values())})

    return FakeHTTP({("GET", "/api/cloud/catalog"): _route})


def test_cloud_catalog_credentials_pass():
    http = catalog_http(openrouter={"name": "openrouter", "configured": True, "credential_status": "ok"})
    result = verify.check_cloud_catalog_credentials(make_ctx(http=http))
    assert result.status == verify.PASS


def test_cloud_catalog_credentials_fail_on_broken_credentials():
    http = catalog_http(nvidia={"name": "nvidia", "configured": True, "credential_status": "broken"})
    result = verify.check_cloud_catalog_credentials(make_ctx(http=http))
    assert result.status == verify.FAIL
    assert "nvidia" in result.detail


def test_cloud_catalog_credentials_skip_without_an_admin_key():
    result = verify.check_cloud_catalog_credentials(make_ctx(admin_key=None))
    assert result.status == verify.SKIP


# ── runner-level guarantees ────────────────────────────────────────────


def test_an_unreachable_service_fails_every_service_check(monkeypatch, tmp_path):
    """A verifier that passes on a down service is worse than none."""

    def _unreachable(*args, **kwargs):
        raise verify.ProbeError("connection refused")

    ctx = make_ctx(http=_unreachable, service_reachable=False)
    results = {result.check_id: result for result in verify.run_checks(ctx)}

    for check_id in (
        "queue_wait_budget",
        "privilege_scope_grace",
        "metrics_gate",
        "destination_allowlist",
        "admission_bounds",
        "dead_code_removed",
        "metadata_audit",
        "log_sanitizer",
        "endpoint_confinement",
        "backend_death_seam",
        "capture_pipeline",
        "cloud_catalog_credentials",
    ):
        assert results[check_id].status == verify.FAIL, check_id
        assert "unreachable" in results[check_id].detail
    assert verify.exit_code_for(list(results.values())) == verify.EXIT_FAIL


def test_run_checks_reports_every_check_once():
    results = verify.run_checks(make_ctx())
    ids = [result.check_id for result in results]
    assert ids == [spec.check_id for spec in verify.CHECKS]
    assert len(ids) == len(set(ids))


def test_every_check_declares_and_prints_its_source():
    """A reader must see a process fact from a file fact without reading code."""
    results = verify.run_checks(make_ctx())
    known = {
        verify.SOURCE_PROCESS,
        verify.SOURCE_LIVE_API,
        verify.SOURCE_DEPLOYED_CODE,
        verify.SOURCE_DEPLOYED_CONFIG,
        verify.SOURCE_DEPLOYED_FILE,
        verify.SOURCE_JOURNAL,
    }
    for result in results:
        assert result.source in known, result.check_id
        assert result.source_evidence, result.check_id
        rendered = result.to_json()
        assert rendered["source"] == result.source
        assert rendered["source_evidence"] == result.source_evidence


def test_check_titles_in_the_table_match_the_check_results():
    """The spec table is what a foreign-tree SKIP prints: keep the titles equal."""
    titles = {spec.check_id: spec.title for spec in verify.CHECKS}
    http = policy_http()
    results = verify.run_checks(make_ctx(http=http))
    for result in results:
        if result.status != verify.SKIP:
            assert result.title == titles[result.check_id], result.check_id


def test_exit_code_maps_pass_fail_skip():
    ok = verify.Result("a", "a", verify.PASS)
    skipped = verify.Result("b", "b", verify.SKIP)
    failed = verify.Result("c", "c", verify.FAIL)
    assert verify.exit_code_for([ok]) == verify.EXIT_PASS
    assert verify.exit_code_for([ok, skipped]) == verify.EXIT_SKIP
    assert verify.exit_code_for([ok, skipped, failed]) == verify.EXIT_FAIL


def test_prepare_records_the_service_start_and_the_unreachable_reason(monkeypatch):
    def _unreachable(*args, **kwargs):
        raise verify.ProbeError("[Errno 111] Connection refused")

    ctx = make_ctx(
        http=_unreachable,
        systemctl=lambda unit, props, unix: {"ActiveState": "active", "MainPID": "1",
                                             "ActiveEnterTimestamp": "1700000000"},
    )
    monkeypatch.setattr("app.config_loader.load_config", lambda: dict(BASE_CONFIG))
    monkeypatch.setattr("app.proxy.auth.load_api_keys", lambda: {})
    verify.prepare(ctx)
    assert ctx.service_reachable is False
    assert "Connection refused" in ctx.unreachable_reason
    assert ctx.service_start == 1_700_000_000.0


def test_prepare_survives_a_broken_systemctl(monkeypatch):
    def _systemctl(*args, **kwargs):
        raise verify.ProbeError("systemctl show exited 1: no such unit")

    ctx = make_ctx(systemctl=_systemctl, http=FakeHTTP({("GET", "/healthz"): response(200, {"ok": True})}))
    monkeypatch.setattr("app.config_loader.load_config", lambda: dict(BASE_CONFIG))
    monkeypatch.setattr("app.proxy.auth.load_api_keys", lambda: {})
    verify.prepare(ctx)
    assert ctx.service == {}
    assert ctx.service_reachable is True
    assert any("systemd" in warning for warning in ctx.warnings)


def test_key_selection_prefers_scoped_keys_and_keeps_legacy_separate(monkeypatch):
    from app.proxy import scopes

    monkeypatch.setattr(scopes, "grace_window_open", lambda now=None: True)
    keys = {
        "token-admin": {"name": "admin", "metadata": {"scopes": ["admin"]}},
        "token-client": {"name": "client", "metadata": {"scopes": ["client"]}},
        "token-legacy": {"name": "legacy", "metadata": {}},
    }
    warnings: list[str] = []
    picked = verify._pick_keys(keys, warnings)

    assert picked["admin"] is not None and picked["admin"].name == "admin"
    assert picked["client"] is not None and picked["client"].name in {"admin", "client"}
    assert picked["legacy"] is not None and picked["legacy"].name == "legacy"
    assert picked["legacy"].is_legacy is True
    assert warnings == []


# ── review-fix regressions (PR #83) ────────────────────────────────────


def test_request_headers_emit_exactly_one_host():
    """``http.client`` adds a Host unless told not to: assert we add one, not two."""
    ctx = make_ctx()
    headers = verify.request_headers(ctx, key="tok", body=b"{}")
    hosts = [value for name, value in headers if name.lower() == "host"]
    assert hosts == ["localhost"]  # the TLS SAN, not the connect address
    assert [name for name, _ in headers].count("Content-Length") == 1


def test_request_headers_keep_a_caller_supplied_host():
    headers = verify.request_headers(make_ctx(), headers={"Host": "example.invalid"})
    hosts = [value for name, value in headers if name.lower() == "host"]
    assert hosts == ["example.invalid"]


def test_request_headers_carry_the_declared_length_without_a_body():
    headers = dict(verify.request_headers(make_ctx(), declared_content_length=42))
    assert headers["Content-Length"] == "42"


def test_parse_unix_timestamp_accepts_the_systemd_at_prefix():
    """``systemctl show --timestamp=unix`` prints ``@1792938421``, not digits."""
    assert verify._parse_unix_timestamp("@1792938421") == 1792938421.0
    assert verify._parse_unix_timestamp("1792938421") == 1792938421.0
    assert verify._parse_unix_timestamp("") is None
    assert verify._parse_unix_timestamp("n/a") is None
    assert verify._parse_unix_timestamp("Sun 2026-10-25 14:27:01 UTC") is None


def test_prepare_reads_the_at_prefixed_restart_time(monkeypatch):
    ctx = make_ctx(
        http=FakeHTTP({("GET", "/healthz"): response(200, {"ok": True})}),
        systemctl=lambda unit, props, unix: {"ActiveState": "active", "MainPID": "1",
                                             "ActiveEnterTimestamp": "@1792938421"},
    )
    monkeypatch.setattr("app.config_loader.load_config", lambda: dict(BASE_CONFIG))
    monkeypatch.setattr("app.proxy.auth.load_api_keys", lambda: {})
    verify.prepare(ctx)
    assert ctx.service_start == 1792938421.0


def test_listener_pids_filters_by_address_not_only_by_port(monkeypatch):
    """A stale owner of ``[::1]:11435`` must not "own" the 127.0.0.1 listener."""
    output = (
        "LISTEN 0 2048 127.0.0.1:11435 0.0.0.0:* users:(('python3.14',pid=4242,fd=9))\n"
        "LISTEN 0 2048 [::1]:11435 [::]:* users:(('python3.14',pid=999,fd=7))\n"
    )
    monkeypatch.setattr(
        verify, "_run", lambda cmd, timeout=15.0: completed(output)
    )
    pids, method = verify.listener_pids("127.0.0.1", 11435)
    assert pids == [4242]
    assert method == "ss"


def test_listener_pids_accepts_a_wildcard_bind(monkeypatch):
    output = "LISTEN 0 2048 0.0.0.0:11435 0.0.0.0:* users:(('python3.14',pid=4242,fd=9))\n"
    monkeypatch.setattr(verify, "_run", lambda cmd, timeout=15.0: completed(output))
    pids, _method = verify.listener_pids("127.0.0.1", 11435)
    assert pids == [4242]


def test_listener_pids_reports_nobody_when_ss_names_no_owner(monkeypatch):
    monkeypatch.setattr(
        verify, "_run", lambda cmd, timeout=15.0: completed("LISTEN 0 2048 127.0.0.1:11435 0.0.0.0:*\n")
    )
    monkeypatch.setattr(verify, "_socket_inodes_for_port", lambda port, host: {"111"})
    monkeypatch.setattr(verify, "_pids_owning_inodes", lambda inodes: [])
    pids, method = verify.listener_pids("127.0.0.1", 11435)
    assert pids == []
    assert method == "proc"


def test_listener_pids_reports_nobody_when_no_one_listens(monkeypatch):
    monkeypatch.setattr(verify, "_run", lambda cmd, timeout=15.0: completed(""))
    monkeypatch.setattr(verify, "_socket_inodes_for_port", lambda port, host: set())
    monkeypatch.setattr(verify, "_pids_owning_inodes", lambda inodes: [])
    assert verify.listener_pids("127.0.0.1", 11435) == ([], "proc")


def test_json_document_carries_every_check(monkeypatch, capsys):
    """--json must expose the same check list the human output prints."""
    fake = make_ctx()
    monkeypatch.setattr(verify, "build_context", lambda args: fake)
    monkeypatch.setattr(verify, "prepare", lambda ctx: None)
    monkeypatch.setattr(verify, "resolve_deployment", lambda ctx: deployed_deployment(REPO))
    code = verify.main(["--json"])
    document = json.loads(capsys.readouterr().out)
    assert [entry["check"] for entry in document["checks"]] == [
        spec.check_id for spec in verify.CHECKS
    ]
    assert document["exit_code"] == code
    assert document["ok"] is (code == verify.EXIT_PASS)
    assert document["proves_the_deployment"] is True
    assert document["deployed_root"] == str(REPO)
    assert all(entry["source"] for entry in document["checks"])


def test_human_output_prints_one_line_per_check(monkeypatch, capsys):
    fake = make_ctx()
    monkeypatch.setattr(verify, "build_context", lambda args: fake)
    monkeypatch.setattr(verify, "prepare", lambda ctx: None)
    monkeypatch.setattr(verify, "resolve_deployment", lambda ctx: deployed_deployment(REPO))
    verify.main([])
    out = capsys.readouterr().out
    for tag in ("[PASS]", "[FAIL]", "[SKIP]"):
        assert tag in out  # the fake mix exercises all three
    assert "passed" in out and "skipped" in out
    assert "source=" in out  # every line names where its evidence came from


# ── issue #84: the tree guard ──────────────────────────────────────────


def deployed_deployment(root: Path) -> "verify.Deployment":
    """A Deployment that resolves to *root* (the tree the script lives in)."""
    return verify.Deployment(
        root=Path(root),
        main_pid=4242,
        proc_cwd=str(root),
        working_directory=str(root),
        origin="/proc/4242/cwd",
    )


def foreign_deployment(tmp_path: Path) -> "verify.Deployment":
    """A Deployment whose tree is some other checkout."""
    other = tmp_path / "some-other-worktree"
    other.mkdir(parents=True, exist_ok=True)
    return deployed_deployment(other)


def test_resolve_deployment_takes_the_process_cwd_and_cross_checks_the_unit():
    ctx = make_ctx(
        systemctl=lambda unit, props, unix: {
            "ActiveState": "active",
            "MainPID": "4242",
            "WorkingDirectory": "/srv/guardian/",
        },
        read_proc_cwd=lambda pid: "/srv/guardian",
    )
    deployment = verify.resolve_deployment(ctx)
    assert deployment.root == Path("/srv/guardian")
    assert deployment.origin == "/proc/4242/cwd"
    assert deployment.known is True


def test_resolve_deployment_refuses_when_proc_and_the_unit_disagree():
    ctx = make_ctx(
        systemctl=lambda unit, props, unix: {
            "ActiveState": "active",
            "MainPID": "4242",
            "WorkingDirectory": "/srv/one",
        },
        read_proc_cwd=lambda pid: "/srv/two",
    )
    deployment = verify.resolve_deployment(ctx)
    assert deployment.root is None
    assert "/srv/one" in deployment.reason and "/srv/two" in deployment.reason
    assert "refusing to guess" in deployment.reason


def test_resolve_deployment_never_guesses_when_the_service_is_down():
    ctx = make_ctx(
        systemctl=lambda unit, props, unix: {"ActiveState": "inactive", "MainPID": "0"},
        read_proc_cwd=lambda pid: None,
    )
    deployment = verify.resolve_deployment(ctx)
    assert deployment.root is None
    assert "not running" in deployment.reason


def test_resolve_deployment_never_guesses_without_proc_or_workdir():
    ctx = make_ctx(
        systemctl=lambda unit, props, unix: {"ActiveState": "active", "MainPID": "4242"},
        read_proc_cwd=lambda pid: None,
    )
    deployment = verify.resolve_deployment(ctx)
    assert deployment.root is None
    assert "cannot be read" in deployment.reason


def test_resolve_deployment_ignores_a_declared_workdir_when_proc_is_unreadable():
    """`WorkingDirectory` is declaration, not evidence (PR-Piet on #84).

    Changing it + `daemon-reload` without a restart leaves the old process in its
    old checkout, so a verifier started from the *newly configured* checkout would
    grade the wrong files.  Only the process's own cwd may anchor a verdict.
    """
    ctx = make_ctx(
        systemctl=lambda unit, props, unix: {
            "ActiveState": "active",
            "MainPID": "4242",
            "WorkingDirectory": "/srv/newly-configured",
        },
        read_proc_cwd=lambda pid: None,
    )
    deployment = verify.resolve_deployment(ctx)
    assert deployment.root is None
    assert "/proc/4242/cwd cannot be read" in deployment.reason
    assert "/srv/newly-configured" in deployment.reason  # named, never trusted


def test_foreign_tree_without_the_flag_is_refused_with_no_verdict(monkeypatch, capsys, tmp_path):
    fake = make_ctx()
    monkeypatch.setattr(verify, "build_context", lambda args: fake)
    monkeypatch.setattr(verify, "prepare", lambda ctx: None)
    monkeypatch.setattr(verify, "resolve_deployment", lambda ctx: foreign_deployment(tmp_path))

    code = verify.main([])
    captured = capsys.readouterr()

    assert code == verify.EXIT_REFUSED
    assert captured.out == ""  # no check output at all
    foreign_root = os.path.realpath(tmp_path / "some-other-worktree")
    assert foreign_root in captured.err
    assert os.path.realpath(REPO) in captured.err
    for tag in ("[PASS]", "[FAIL]", "[SKIP]"):
        assert tag not in captured.err


def test_foreign_tree_without_the_flag_refuses_in_json_mode(monkeypatch, capsys, tmp_path):
    fake = make_ctx()
    monkeypatch.setattr(verify, "build_context", lambda args: fake)
    monkeypatch.setattr(verify, "prepare", lambda ctx: None)
    monkeypatch.setattr(verify, "resolve_deployment", lambda ctx: foreign_deployment(tmp_path))

    code = verify.main(["--json"])
    document = json.loads(capsys.readouterr().out)

    assert code == verify.EXIT_REFUSED
    assert document["refused"] is True
    assert document["checks"] == []  # a refusal produces no verdict
    assert document["deployed_root"] == os.path.realpath(tmp_path / "some-other-worktree")
    assert document["script_root"] == os.path.realpath(REPO)


def test_unknown_deployed_root_is_refused_not_guessed(monkeypatch, capsys):
    fake = make_ctx()
    monkeypatch.setattr(verify, "build_context", lambda args: fake)
    monkeypatch.setattr(verify, "prepare", lambda ctx: None)
    monkeypatch.setattr(
        verify,
        "resolve_deployment",
        lambda ctx: verify.Deployment(reason="the unit has no MainPID (ActiveState=inactive)"),
    )

    code = verify.main([])
    err = capsys.readouterr().err

    assert code == verify.EXIT_REFUSED
    assert "UNKNOWN" in err
    assert "no MainPID" in err


def test_foreign_tree_with_the_flag_skips_process_checks_but_answers_live_api(tmp_path):
    ctx = make_ctx(
        http=policy_http(),
        foreign_tree=True,
        deployment=foreign_deployment(tmp_path),
    )
    results = {result.check_id: result for result in verify.run_checks(ctx)}

    for spec in verify.CHECKS:
        result = results[spec.check_id]
        assert result.source == spec.source, spec.check_id
        if spec.source == verify.SOURCE_LIVE_API:
            # Answered from the live service: never gated to a SKIP by the tree.
            assert "does not prove the deployment" not in result.detail, spec.check_id
        else:
            assert result.status == verify.SKIP, spec.check_id
            assert "does not prove the deployment" in result.detail, spec.check_id

    # The code-level check of the issue is a deployment claim: SKIP, never PASS.
    assert results["dead_code_removed"].status == verify.SKIP
    # The live-policy check reads the running process's own policy report, so it
    # answers — and it is the live verdict, not this tree's.
    assert results["destination_allowlist"].status == verify.PASS
    # A second live-HTTP check answers from the same run (it FAILs only because
    # the fake has no /metrics route; the point is that it was not gated).
    assert results["metrics_gate"].status in {verify.PASS, verify.FAIL}


def test_foreign_tree_never_reports_a_pass_for_a_tree_dependent_check(tmp_path, capsys, monkeypatch):
    fake = make_ctx(http=policy_http())
    monkeypatch.setattr(verify, "build_context", lambda args: fake)
    monkeypatch.setattr(verify, "prepare", lambda ctx: None)
    monkeypatch.setattr(verify, "resolve_deployment", lambda ctx: foreign_deployment(tmp_path))

    code = verify.main(["--allow-foreign-tree"])
    out = capsys.readouterr().out

    assert code != verify.EXIT_REFUSED
    assert "does not prove the deployment" in out
    assert "--allow-foreign-tree" in out
    for spec in verify.CHECKS:
        if spec.source != verify.SOURCE_LIVE_API:
            assert f"[PASS] {spec.title}" not in out, spec.check_id


def test_deployed_tree_produces_a_normal_verdict(monkeypatch, capsys):
    fake = make_ctx()
    monkeypatch.setattr(verify, "build_context", lambda args: fake)
    monkeypatch.setattr(verify, "prepare", lambda ctx: None)
    monkeypatch.setattr(verify, "resolve_deployment", lambda ctx: deployed_deployment(REPO))

    code = verify.main([])
    out = capsys.readouterr().out

    assert code in {verify.EXIT_PASS, verify.EXIT_FAIL, verify.EXIT_SKIP}
    assert f"deployed root {REPO}" in out
    assert "does not prove the deployment" not in out
    assert "passed" in out and "skipped" in out


# ── issue #85: the deployed commit ─────────────────────────────────────


def git_checkout(tmp_path: Path) -> tuple[Path, str]:
    """A throwaway git checkout; returns ``(root, HEAD sha)``.

    A real repository, not a mock: the point of the check is that the commit is
    read from the *process's* root with ``git -C <root> rev-parse HEAD``.
    """
    import subprocess

    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Verify Test",
        "GIT_AUTHOR_EMAIL": "verify@example.invalid",
        "GIT_COMMITTER_NAME": "Verify Test",
        "GIT_COMMITTER_EMAIL": "verify@example.invalid",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }

    def run(*args: str) -> str:
        proc = subprocess.run(
            ["git", *args], cwd=str(root), capture_output=True, text=True, env=env, check=False
        )
        assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"
        return proc.stdout.strip()

    root = tmp_path / "deployed"
    root.mkdir()
    run("init", "-b", "main")
    (root / "app").mkdir()
    (root / "app" / "main.py").write_text("VALUE = 1\n")
    run("add", "-A")
    run("commit", "-m", "deployed")
    return root, run("rev-parse", "HEAD")


def test_deployed_commit_is_read_from_the_process_root(tmp_path):
    """The commit comes from ``/proc/<MainPID>/cwd``, not from the script's tree."""
    root, head = git_checkout(tmp_path)
    ctx = make_ctx(deployment=deployed_deployment(root), service_start=time.time() + 3600)

    deployed = verify.resolve_deployed_commit(ctx)

    assert deployed.status == verify.INFO
    assert deployed.commit == head
    assert deployed.branch == "main"
    assert deployed.root == root
    assert "/proc/4242/cwd" in deployed.origin
    # The sha is startup-bound evidence, not merely "what is on disk now".
    assert deployed.bound_to_process is True
    assert "checkout unchanged since the process started" in deployed.reason


def test_deployed_commit_appears_in_the_output_and_in_json(tmp_path, monkeypatch, capsys):
    root, head = git_checkout(tmp_path)
    fake = make_ctx(
        repo_root=root,
        deployment=deployed_deployment(root),
        service_start=time.time() + 3600,
    )
    monkeypatch.setattr(verify, "build_context", lambda args: fake)
    monkeypatch.setattr(verify, "prepare", lambda ctx: None)
    monkeypatch.setattr(verify, "resolve_deployment", lambda ctx: deployed_deployment(root))

    verify.main([])
    out = capsys.readouterr().out

    assert "[INFO] deployed commit" in out
    assert "source=deployed-tree" in out
    assert head[:12] in out
    assert "on main" in out

    verify.main(["--json"])
    document = json.loads(capsys.readouterr().out)

    assert document["deployed_commit"]["commit"] == head
    assert document["deployed_commit"]["branch"] == "main"
    assert document["deployed_commit"]["source"] == verify.SOURCE_DEPLOYED_TREE
    assert document["deployed_commit"]["status"] == verify.INFO
    assert document["deployed_commit"]["bound_to_process"] is True
    # It is a report, not a check: the check list is unchanged.
    assert [entry["check"] for entry in document["checks"]] == [
        spec.check_id for spec in verify.CHECKS
    ]


def test_deployed_commit_never_changes_the_exit_code(tmp_path):
    """An old commit deployed on purpose is legitimate: INFO is not a verdict."""
    root, _head = git_checkout(tmp_path)
    result = verify.deployed_commit_result(
        make_ctx(deployment=deployed_deployment(root), service_start=time.time() + 3600)
    )

    assert result.status == verify.INFO
    assert verify.exit_code_for([result]) == verify.EXIT_PASS


def test_a_checkout_that_moved_after_the_process_start_is_not_the_deployment(tmp_path):
    """``checkout main && pull`` without a restart must not name the new sha.

    The process keeps the code it loaded; its cwd now holds a newer ``HEAD``.  The
    reflog timestamp is what binds the sha to the process start, so a checkout
    that moved after the start is reported as unverified, never as the deployment
    (PR-Piet on #85).
    """
    root, head = git_checkout(tmp_path)
    # The process started *before* the checkout was made.
    ctx = make_ctx(deployment=deployed_deployment(root), service_start=time.time() - 3600)

    deployed = verify.resolve_deployed_commit(ctx)

    assert deployed.status == verify.SKIP
    assert deployed.commit == head  # named, but explicitly not the running code
    assert deployed.bound_to_process is False
    assert "moved to" in deployed.reason
    assert "restart, then re-run" in deployed.reason


def test_a_checkout_without_a_reflog_is_reported_as_unverified(tmp_path):
    """No startup-bound evidence ⇒ the sha is named but never claimed as running.

    A commit date is not a substitute: it says when the commit was written, not
    when it was checked out, so using it would turn "cannot tell" into a false
    "verified" (PR-Piet on #85).
    """
    root, head = git_checkout(tmp_path)
    import shutil

    shutil.rmtree(root / ".git" / "logs")  # no reflog to bind the sha to the process
    ctx = make_ctx(deployment=deployed_deployment(root), service_start=time.time() + 3600)

    deployed = verify.resolve_deployed_commit(ctx)

    assert deployed.status == verify.SKIP
    assert deployed.commit == head  # named, explicitly unverified
    assert deployed.bound_to_process is False
    assert "could not be bound to the process start" in deployed.reason
    assert "not proof of the running code" in deployed.reason


def test_an_unbound_sha_is_printed_as_not_the_running_code(tmp_path):
    """The line itself must say the sha is not the running code, not just the code."""
    root, head = git_checkout(tmp_path)
    ctx = make_ctx(deployment=deployed_deployment(root), service_start=time.time() - 3600)

    result = verify.deployed_commit_result(ctx)

    assert result.status == verify.SKIP
    assert f"checkout HEAD {head[:12]} is NOT the running code" in result.detail
    assert result.observed["bound_to_process"] is False


def test_foreign_tree_reports_the_deployed_commit_as_a_skip(tmp_path):
    """A foreign-tree run must not invent a commit for the deployment."""
    root, _head = git_checkout(tmp_path)
    ctx = make_ctx(
        foreign_tree=True,
        deployment=deployed_deployment(root),
    )

    deployed = verify.resolve_deployed_commit(ctx)
    result = verify.deployed_commit_result(ctx)

    assert deployed.status == verify.SKIP
    assert deployed.commit == ""  # nothing invented
    assert result.status == verify.SKIP
    assert "does not prove the deployment" in result.detail
    assert result.observed["commit"] is None


def test_unknown_deployed_root_reports_a_skip_with_the_reason():
    ctx = make_ctx(deployment=verify.Deployment(reason="the unit has no MainPID"))

    deployed = verify.resolve_deployed_commit(ctx)

    assert deployed.status == verify.SKIP
    assert deployed.commit == ""
    assert "no MainPID" in deployed.reason


def test_a_deployed_root_without_git_reports_a_skip_not_a_commit(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    ctx = make_ctx(deployment=deployed_deployment(plain))

    deployed = verify.resolve_deployed_commit(ctx)

    assert deployed.status == verify.SKIP
    assert deployed.commit == ""
    assert "no readable git HEAD" in deployed.reason


# ── Why a check has no key (#92) ───────────────────────────────────────
#
# "no key grants the client scope" was true in wording and wrong in meaning: on
# a fresh worktree the store is a gitignored secret that is simply absent, so
# the reader went hunting for a scope problem that did not exist.  The three
# states need three different operator actions, so each gets its own text.


def test_a_missing_key_store_names_the_store_not_a_scope(tmp_path):
    store = tmp_path / "config" / "api_keys.json"
    ctx = make_ctx(
        http=SplitAuthHTTP(401, 200),
        keys={},
        keys_file=str(store),
        keys_file_missing=True,
        client_key=None,
    )
    result = verify.check_metrics_gate(ctx)
    assert result.status == verify.SKIP
    assert str(store) in result.detail
    assert "gitignored" in result.detail
    assert "--keys-file" in result.detail
    assert "no key grants" not in result.detail


def test_an_empty_key_store_says_it_holds_no_keys(tmp_path):
    store = tmp_path / "guardian.keys.yaml"
    store.write_text("{}\n", encoding="utf-8")
    ctx = make_ctx(
        http=SplitAuthHTTP(401, 200),
        keys={},
        keys_file=str(store),
        keys_file_missing=False,
        keys_file_empty=True,
        client_key=None,
    )
    result = verify.check_metrics_gate(ctx)
    assert result.status == verify.SKIP
    assert "holds no keys" in result.detail
    assert "no key grants" not in result.detail


def test_a_store_that_fails_to_load_names_the_error(tmp_path):
    ctx = make_ctx(
        http=SplitAuthHTTP(401, 200),
        keys={},
        keys_file=str(tmp_path / "guardian.keys.yaml"),
        keys_load_error="mapping values are not allowed here",
        client_key=None,
    )
    result = verify.check_metrics_gate(ctx)
    assert result.status == verify.SKIP
    assert "could not be loaded" in result.detail
    assert "mapping values" in result.detail


def test_a_populated_store_without_the_scope_names_the_scope_and_the_count(tmp_path):
    ctx = make_ctx(
        http=SplitAuthHTTP(401, 200),
        keys={"a": {}, "b": {}, "c": {}},
        keys_file=str(tmp_path / "guardian.keys.yaml"),
        client_key=None,
    )
    result = verify.check_metrics_gate(ctx)
    assert result.status == verify.SKIP
    assert "client scope" in result.detail
    assert "3 key(s)" in result.detail


def test_the_skip_reason_never_contains_a_token(tmp_path):
    token = "oelala_0123456789abcdef0123456789abcdef"
    ctx = make_ctx(
        http=SplitAuthHTTP(401, 200),
        keys={token: {}},
        keys_file=str(tmp_path / "guardian.keys.yaml"),
        client_key=None,
    )
    result = verify.check_metrics_gate(ctx)
    assert token not in result.detail
    assert "0123456789abcdef" not in result.detail


def test_keys_file_loader_reads_a_store_the_checkout_does_not_have(tmp_path):
    store = tmp_path / "guardian.keys.yaml"
    store.write_text(
        "oelala_aaa:\n  name: aaa\n  metadata:\n    scopes: [admin]\n"
        "oelala_bbb:\n  name: bbb\n",
        encoding="utf-8",
    )
    loaded = verify.load_keys_file(store)
    assert set(loaded) == {"oelala_aaa", "oelala_bbb"}
    picked = verify._pick_keys(loaded, [])
    assert picked["admin"] is not None and picked["admin"].name == "aaa"
    assert picked["client"] is not None


def test_keys_file_loader_refuses_a_document_that_is_not_a_mapping(tmp_path):
    store = tmp_path / "guardian.keys.yaml"
    store.write_text("- just\n- a list\n", encoding="utf-8")
    with pytest.raises(verify.KeysFileError):
        verify.load_keys_file(store)


# -- Through prepare(), not by hand (review finding 1) ------------------


def _prepare_ctx(**overrides):
    """A Context whose prepare() can run without touching systemd or the network."""

    def http(method, path, **kwargs):
        if path == "/healthz":
            return response(200, {})
        if path == "/metrics":
            return response(401 if not kwargs.get("key") else 200, {})
        raise AssertionError(f"unexpected probe {method} {path}")

    return make_ctx(http=http, **overrides)


def test_prepare_classifies_a_nonexistent_keys_file_as_missing(tmp_path):
    store = tmp_path / "nowhere" / "guardian.keys.yaml"
    ctx = _prepare_ctx(keys_file=str(store))
    verify.prepare(ctx)
    assert ctx.keys_file_missing is True
    assert ctx.keys_load_error == ""
    result = verify.check_metrics_gate(ctx)
    assert result.status == verify.SKIP
    assert str(store) in result.detail
    assert "gitignored" in result.detail
    assert "could not be loaded" not in result.detail


def test_prepare_reports_an_empty_existing_store_as_empty_not_missing(tmp_path):
    store = tmp_path / "guardian.keys.yaml"
    store.write_text("{}\n", encoding="utf-8")
    ctx = _prepare_ctx(keys_file=str(store))
    verify.prepare(ctx)
    assert ctx.keys_file_missing is False
    assert ctx.keys_file_empty is True
    assert "holds no keys" in verify.check_metrics_gate(ctx).detail


def test_the_loader_never_quotes_the_store_it_could_not_parse(tmp_path):
    """PyYAML quotes the line its scanner stopped on, and that line is a token.

    This asserts on the loader itself rather than on the rendered SKIP text: the
    later ``_clean()`` pass redacts credentials too, so a test at that layer
    would still pass with the sanitiser removed (review finding on #93). The
    first assertion proves the fixture really would leak.
    """
    import yaml

    token = "oelala_deadbeefdeadbeefdeadbeefdeadbeef"
    broken = "\tname: " + token + "\n"
    with pytest.raises(yaml.YAMLError) as raw:
        yaml.safe_load(broken)
    assert "oelala_" in str(raw.value), "the fixture must leak, or the test proves nothing"

    store = tmp_path / "guardian.keys.yaml"
    store.write_text(broken, encoding="utf-8")
    with pytest.raises(verify.KeysFileError) as raised:
        verify.load_keys_file(store)
    message = str(raised.value)
    assert "oelala_" not in message
    assert "deadbeef" not in message
    assert "ScannerError" in message
    assert "line 1" in message


def test_a_malformed_keys_file_never_puts_a_token_in_the_output(tmp_path):
    """End to end: the SKIP text, the warnings and the stored error stay clean."""
    token = "oelala_deadbeefdeadbeefdeadbeefdeadbeef"
    store = tmp_path / "guardian.keys.yaml"
    store.write_text("\tname: " + token + "\n", encoding="utf-8")
    ctx = _prepare_ctx(keys_file=str(store))
    verify.prepare(ctx)
    detail = verify.check_metrics_gate(ctx).detail
    warnings = " ".join(ctx.warnings)
    for text in (detail, warnings, ctx.keys_load_error or ""):
        assert "oelala_" not in text
        assert "deadbeef" not in text
    assert "could not be loaded" in detail
    assert ctx.keys_file_missing is False


# -- issue #242: probe target derived from the deployed listener ---------


def test_derive_probe_target_defaults_to_plain_http_on_11434():
    assert verify.derive_probe_target({}) == verify.ProbeTarget("http", "127.0.0.1", 11434)


def test_derive_probe_target_plain_http_env_maps_wildcard_host_to_loopback():
    target = verify.derive_probe_target(
        {"GUARDIAN_PROXY_HOST": "0.0.0.0", "GUARDIAN_PROXY_PORT": "11434"}
    )
    assert target == verify.ProbeTarget("http", "127.0.0.1", 11434)


def test_derive_probe_target_plain_http_non_default_host_and_port():
    local = verify.derive_probe_target(
        {"GUARDIAN_PROXY_HOST": "127.0.0.1", "GUARDIAN_PROXY_PORT": "18199"}
    )
    assert local == verify.ProbeTarget("http", "127.0.0.1", 18199)
    lan = verify.derive_probe_target(
        {"GUARDIAN_PROXY_HOST": "192.168.1.50", "GUARDIAN_PROXY_PORT": "18443"}
    )
    assert lan == verify.ProbeTarget("http", "192.168.1.50", 18443)


def test_derive_probe_target_tls_env_uses_https_and_tls_port():
    target = verify.derive_probe_target(
        {
            "GUARDIAN_TLS_CERTFILE": "/tls/guardian.crt",
            "GUARDIAN_TLS_KEYFILE": "/tls/guardian.key",
            "GUARDIAN_TLS_HOST": "0.0.0.0",
            "GUARDIAN_TLS_PORT": "11435",
        }
    )
    assert target == verify.ProbeTarget("https", "127.0.0.1", 11435)


def test_derive_probe_target_tls_ignores_plain_overrides_like_app_main():
    """TLS takes precedence; plain overrides must not leak into a TLS listener."""
    target = verify.derive_probe_target(
        {
            "GUARDIAN_TLS_CERTFILE": "/tls/guardian.crt",
            "GUARDIAN_TLS_KEYFILE": "/tls/guardian.key",
            "GUARDIAN_TLS_HOST": "127.0.0.1",
            "GUARDIAN_PROXY_HOST": "",
            "GUARDIAN_PROXY_PORT": "not-a-port",
        }
    )
    assert target == verify.ProbeTarget("https", "127.0.0.1", 11434)


def test_derive_probe_target_rejects_a_partial_tls_pair_and_bad_ports():
    with pytest.raises(verify.ProbeError, match="set together"):
        verify.derive_probe_target({"GUARDIAN_TLS_CERTFILE": "/tls/guardian.crt"})
    with pytest.raises(verify.ProbeError, match="GUARDIAN_PROXY_PORT"):
        verify.derive_probe_target({"GUARDIAN_PROXY_PORT": "not-a-port"})
    with pytest.raises(verify.ProbeError, match="GUARDIAN_TLS_PORT"):
        verify.derive_probe_target(
            {
                "GUARDIAN_TLS_CERTFILE": "/tls/guardian.crt",
                "GUARDIAN_TLS_KEYFILE": "/tls/guardian.key",
                "GUARDIAN_TLS_PORT": "70000",
            }
        )


def test_read_proc_environ_parses_the_process_environment(monkeypatch, tmp_path):
    (tmp_path / "4242").mkdir()
    (tmp_path / "4242" / "environ").write_bytes(
        b"GUARDIAN_PROXY_HOST=0.0.0.0\0GUARDIAN_PROXY_PORT=11434\0MALFORMED\0"
    )
    monkeypatch.setattr(verify, "PROC_ROOT", tmp_path)
    assert verify.read_proc_environ(4242) == {
        "GUARDIAN_PROXY_HOST": "0.0.0.0",
        "GUARDIAN_PROXY_PORT": "11434",
    }
    with pytest.raises(verify.ProbeError, match="cannot read .*9999/environ"):
        verify.read_proc_environ(9999)


def test_build_context_fails_loudly_when_process_environ_is_unreadable(monkeypatch, tmp_path):
    """An unreadable environ must not silently derive the plain-HTTP default."""
    root = tmp_path / "deploy"
    root.mkdir()
    (root / ".env").write_text(
        "GUARDIAN_PROXY_HOST='0.0.0.0'\nGUARDIAN_PROXY_PORT='11434'\n", encoding="utf-8"
    )
    monkeypatch.setattr(verify, "resolve_deployment", lambda ctx: verify.Deployment(root=root, main_pid=4242))
    monkeypatch.setattr(verify, "PROC_ROOT", tmp_path)  # no 4242/environ there
    with pytest.raises(verify.ProbeError, match="4242/environ") as raised:
        verify.build_context(verify.build_parser().parse_args([]))
    assert "--url" in str(raised.value)


def test_deployed_listener_env_overlays_process_env_over_dotenv(tmp_path):
    """A systemd TLS drop-in (process env) wins over a plain-HTTP `.env`."""
    root = tmp_path / "deploy"
    root.mkdir()
    (root / ".env").write_text(
        "GUARDIAN_PROXY_HOST='0.0.0.0'\nGUARDIAN_PROXY_PORT='11434'\n", encoding="utf-8"
    )
    env, source = verify.deployed_listener_env(
        verify.Deployment(root=root, main_pid=4242),
        tmp_path,
        lambda pid: {
            "GUARDIAN_TLS_CERTFILE": "/tls/guardian.crt",
            "GUARDIAN_TLS_KEYFILE": "/tls/guardian.key",
            "GUARDIAN_TLS_HOST": "127.0.0.1",
            "GUARDIAN_TLS_PORT": "11435",
        },
    )
    assert "/proc/4242/environ" in source
    assert str(root / ".env") in source
    assert verify.derive_probe_target(env) == verify.ProbeTarget("https", "127.0.0.1", 11435)


def test_build_context_derives_plain_http_target_from_deployed_env(monkeypatch, tmp_path):
    root = tmp_path / "deploy"
    root.mkdir()
    (root / ".env").write_text(
        "GUARDIAN_PROXY_HOST='0.0.0.0'\nGUARDIAN_PROXY_PORT='18199'\n", encoding="utf-8"
    )
    monkeypatch.setattr(verify, "resolve_deployment", lambda ctx: verify.Deployment(root=root, main_pid=4242))
    monkeypatch.setattr(verify, "read_proc_environ", lambda pid: {})
    args = verify.build_parser().parse_args([])
    assert args.url is None
    ctx = verify.build_context(args)
    assert (ctx.scheme, ctx.host, ctx.port) == ("http", "127.0.0.1", 18199)
    assert ctx.ca_file is None
    assert ctx.deployment is not None and ctx.deployment.root == root
    assert ctx.probe_source.endswith(str(root / ".env"))


def test_build_context_derives_https_target_and_keeps_tls_verification(monkeypatch, tmp_path):
    root = tmp_path / "deploy"
    root.mkdir()
    cert = tmp_path / "guardian.crt"
    key = tmp_path / "guardian.key"
    cert.write_text("cert", encoding="utf-8")
    key.write_text("key", encoding="utf-8")
    (root / ".env").write_text(
        f"GUARDIAN_TLS_CERTFILE='{cert}'\n"
        f"GUARDIAN_TLS_KEYFILE='{key}'\n"
        "GUARDIAN_TLS_HOST='0.0.0.0'\n"
        "GUARDIAN_TLS_PORT='11435'\n"
        "GUARDIAN_PROXY_PORT='18199'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(verify, "resolve_deployment", lambda ctx: verify.Deployment(root=root, main_pid=4242))
    monkeypatch.setattr(verify, "read_proc_environ", lambda pid: {})
    monkeypatch.setattr(verify, "discover_ca", lambda pattern=verify.DEFAULT_CA_GLOB: None)
    ctx = verify.build_context(verify.build_parser().parse_args([]))
    assert (ctx.scheme, ctx.host, ctx.port) == ("https", "127.0.0.1", 11435)
    assert ctx.ca_file == str(cert)
    assert ctx.insecure is False


def test_build_context_resolves_a_relative_tls_certificate_against_the_deployed_root(
    monkeypatch, tmp_path
):
    root = tmp_path / "deploy"
    (root / "tls").mkdir(parents=True)
    cert = root / "tls" / "guardian.crt"
    key = root / "tls" / "guardian.key"
    cert.write_text("cert", encoding="utf-8")
    key.write_text("key", encoding="utf-8")
    (root / ".env").write_text(
        "GUARDIAN_TLS_CERTFILE='tls/guardian.crt'\n"
        "GUARDIAN_TLS_KEYFILE='tls/guardian.key'\n"
        "GUARDIAN_TLS_HOST='127.0.0.1'\n"
        "GUARDIAN_TLS_PORT='11435'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(verify, "resolve_deployment", lambda ctx: verify.Deployment(root=root, main_pid=4242))
    monkeypatch.setattr(verify, "read_proc_environ", lambda pid: {})
    monkeypatch.setattr(verify, "discover_ca", lambda pattern=verify.DEFAULT_CA_GLOB: None)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)  # the verifier cwd has no tls/ directory
    ctx = verify.build_context(verify.build_parser().parse_args([]))
    assert (ctx.scheme, ctx.host, ctx.port) == ("https", "127.0.0.1", 11435)
    assert ctx.ca_file == str(root / "tls" / "guardian.crt")


def test_build_context_prefers_the_discovered_ca_for_a_derived_https_target(monkeypatch, tmp_path):
    root = tmp_path / "deploy"
    root.mkdir()
    cert = tmp_path / "guardian.crt"
    key = tmp_path / "guardian.key"
    cert.write_text("cert", encoding="utf-8")
    key.write_text("key", encoding="utf-8")
    (root / ".env").write_text(
        f"GUARDIAN_TLS_CERTFILE='{cert}'\nGUARDIAN_TLS_KEYFILE='{key}'\n", encoding="utf-8"
    )
    monkeypatch.setattr(verify, "resolve_deployment", lambda ctx: verify.Deployment(root=root, main_pid=4242))
    monkeypatch.setattr(verify, "read_proc_environ", lambda pid: {})
    monkeypatch.setattr(verify, "discover_ca", lambda: "/etc/ssl/guardian-ca.crt")
    ctx = verify.build_context(verify.build_parser().parse_args([]))
    assert ctx.scheme == "https"
    assert ctx.ca_file == "/etc/ssl/guardian-ca.crt"
    assert ctx.insecure is False


def test_explicit_url_and_ca_override_the_derived_target(monkeypatch, tmp_path):
    root = tmp_path / "deploy"
    root.mkdir()
    (root / ".env").write_text(
        "GUARDIAN_PROXY_HOST='0.0.0.0'\nGUARDIAN_PROXY_PORT='11434'\n", encoding="utf-8"
    )
    monkeypatch.setattr(verify, "resolve_deployment", lambda ctx: verify.Deployment(root=root, main_pid=4242))
    monkeypatch.setattr(verify, "read_proc_environ", lambda pid: {})
    args = verify.build_parser().parse_args(
        ["--url", "https://127.0.0.1:11435", "--ca", "/tmp/custom-ca.pem"]
    )
    ctx = verify.build_context(args)
    assert (ctx.scheme, ctx.host, ctx.port) == ("https", "127.0.0.1", 11435)
    assert ctx.ca_file == "/tmp/custom-ca.pem"
    assert ctx.probe_source == "--url"
    assert ctx.deployment is None


def test_explicit_url_overrides_a_derived_tls_target(monkeypatch, tmp_path):
    root = tmp_path / "deploy"
    root.mkdir()
    cert = tmp_path / "guardian.crt"
    key = tmp_path / "guardian.key"
    cert.write_text("cert", encoding="utf-8")
    key.write_text("key", encoding="utf-8")
    (root / ".env").write_text(
        f"GUARDIAN_TLS_CERTFILE='{cert}'\nGUARDIAN_TLS_KEYFILE='{key}'\n", encoding="utf-8"
    )
    monkeypatch.setattr(verify, "resolve_deployment", lambda ctx: verify.Deployment(root=root, main_pid=4242))
    monkeypatch.setattr(verify, "read_proc_environ", lambda pid: {})
    ctx = verify.build_context(verify.build_parser().parse_args(["--url", "http://127.0.0.1:11436"]))
    assert (ctx.scheme, ctx.host, ctx.port) == ("http", "127.0.0.1", 11436)
    assert ctx.ca_file is None


def test_service_identity_probes_the_derived_plain_http_listener(monkeypatch, tmp_path):
    root = tmp_path / "deploy"
    root.mkdir()
    (root / ".env").write_text(
        "GUARDIAN_PROXY_HOST='0.0.0.0'\nGUARDIAN_PROXY_PORT='11434'\n", encoding="utf-8"
    )
    monkeypatch.setattr(verify, "resolve_deployment", lambda ctx: verify.Deployment(root=root, main_pid=4242))
    monkeypatch.setattr(verify, "read_proc_environ", lambda pid: {})
    ctx = verify.build_context(verify.build_parser().parse_args([]))
    ctx.service = dict(SERVICE_FACTS)
    seen: list[tuple[str, int]] = []
    monkeypatch.setattr(
        verify, "listener_pids", lambda host, port: (seen.append((host, port)) or [4242], "ss")
    )
    result = verify.check_service_identity(ctx)
    assert result.status == verify.PASS
    assert seen == [("127.0.0.1", 11434)]


def test_proc_address_match_accepts_a_wildcard_bind_for_a_loopback_probe():
    assert verify._proc_address_matches("00000000", "127.0.0.1") is True
    assert verify._proc_address_matches("00000000000000000000000000000000", "127.0.0.1") is True
    assert verify._proc_address_matches("0100007F", "127.0.0.1") is True
    assert verify._proc_address_matches("0100007F", "127.0.0.2") is False
