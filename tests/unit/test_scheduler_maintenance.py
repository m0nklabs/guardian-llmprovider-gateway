"""Scheduler maintenance-window authority tests (issues #147 and #150).

The scheduler can stop and start host systemd units in the idle window.  These
tests pin the properties that make it safe to boot this repository's config at
all:

* the authority is **opt-in** — the flag absent or false means zero process
  spawns of any kind, asserted on the injected executor (the call), not on a log
  string;
* with the authority on, a name that has no unit file — or one an administrator
  masked — is skipped instead of firing a doomed privileged command;
* the window announcements keep their shape, and no line the no-action paths
  emit — announcements, refusals or skips — collides with
  ``scripts/smoke_boot.py``'s backend-contact markers (issue #150).

Nothing here spawns a process: ``subprocess.run``/``Popen``/``check_output``/
``check_call``/``call`` are replaced by a tripwire that raises, and the
privileged command itself is always the injected recorder.  No sudo, no
systemctl, no unit is touched, and no clock is assumed — the window evaluation
takes an explicit ``now``.
"""

from __future__ import annotations

import datetime
import importlib.util
import logging
import pathlib
import subprocess
import sys

import pytest
import yaml

from app.scheduler import manager as scheduler_manager

REPO = pathlib.Path(__file__).resolve().parents[2]
SMOKE_SCRIPT = REPO / "scripts" / "smoke_boot.py"

_SPEC = importlib.util.spec_from_file_location("smoke_boot_147", SMOKE_SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
smoke = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("smoke_boot_147", smoke)
_SPEC.loader.exec_module(smoke)


class _HostProcessAttempted(BaseException):
    """A real process spawn was attempted in a test that forbids one.

    Deliberately a ``BaseException``: ``SchedulerManager.manage_service``
    catches ``Exception`` to log a failed unit action, so an ``Exception``-based
    tripwire would be swallowed exactly where it matters most.
    """


@pytest.fixture(autouse=True)
def _forbid_real_processes(monkeypatch):
    """Tripwire: no test in this module may spawn ``sudo``/``systemctl``/anything."""

    def _boom(*args, **kwargs):
        raise _HostProcessAttempted(
            f"a real process spawn was attempted: args={args!r} kwargs={kwargs!r}"
        )

    for name in ("run", "Popen", "check_output", "check_call", "call"):
        monkeypatch.setattr(scheduler_manager.subprocess, name, _boom)
    yield


class Recorder:
    """Stand-in for the privileged command: records, never executes."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def __call__(self, action: str, unit: str) -> None:
        self.calls.append((action, unit))


_UNSET = object()


def base_document(**overrides) -> dict:
    """A minimal scheduler config; overrides replace top-level keys."""
    document = {
        "services_to_stop": [],
        "services_control": {"enabled": False},
        "benchmark": {
            "schedule": {
                "start_hour": 4,
                "end_hour": 11,
                "days": ["mon", "tue", "wed", "thu", "fri"],
            }
        },
    }
    document.update(overrides)
    return document


def write_config(tmp_path: pathlib.Path, document: dict) -> pathlib.Path:
    path = tmp_path / "global.settings.yaml"
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


def build_manager(
    monkeypatch,
    config_path: pathlib.Path,
    *,
    runner=None,
    search_paths=(),
) -> scheduler_manager.SchedulerManager:
    """Build a manager pointed at a tmp config, a fake unit path and a recorder."""
    monkeypatch.setattr(
        scheduler_manager, "global_settings_file", lambda: config_path
    )
    if isinstance(search_paths, (str, pathlib.Path)):
        search_paths = (search_paths,)
    recorder = runner if runner is not None else Recorder()
    return scheduler_manager.SchedulerManager(
        systemctl_runner=recorder, unit_search_paths=tuple(search_paths)
    )


def unit_tree(tmp_path: pathlib.Path) -> pathlib.Path:
    """A fake systemd unit directory: one real unit, one masked, one alias."""
    directory = tmp_path / "units"
    directory.mkdir()
    (directory / "alpha.service").write_text("[Unit]\nDescription=alpha\n")
    (directory / "beta.service").write_text("[Unit]\nDescription=beta\n")
    (directory / "masked.service").symlink_to("/dev/null")
    (directory / "alias.service").symlink_to(directory / "alpha.service")
    return directory


# ── The authority is opt-in ────────────────────────────────────────────


async def test_flag_absent_makes_no_privileged_call_on_enter_or_exit(
    monkeypatch, tmp_path, caplog
):
    """The defect itself: no flag, two configured names, zero spawns."""
    document = base_document(services_to_stop=["alpha", "beta"])
    document.pop("services_control")
    config = write_config(tmp_path, document)
    assert "services_control" not in yaml.safe_load(config.read_text())
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=unit_tree(tmp_path)
    )
    caplog.set_level(logging.INFO, logger="Scheduler")

    await manager.enter_maintenance_mode()
    await manager.exit_maintenance_mode()

    assert recorder.calls == []
    assert manager.service_control_enabled is False


async def test_flag_false_makes_no_privileged_call(monkeypatch, tmp_path, caplog):
    config = write_config(
        tmp_path,
        base_document(
            services_to_stop=["alpha"], services_control={"enabled": False}
        ),
    )
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=unit_tree(tmp_path)
    )
    caplog.set_level(logging.INFO, logger="Scheduler")

    await manager.enter_maintenance_mode()
    await manager.exit_maintenance_mode()

    assert recorder.calls == []


async def test_refusal_names_the_services_and_the_reason(monkeypatch, tmp_path, caplog):
    """The refusal is one informational line per transition, with names + reason."""
    config = write_config(
        tmp_path, base_document(services_to_stop=["caramba-backend", "agent-forge"])
    )
    manager = build_manager(
        monkeypatch, config, search_paths=unit_tree(tmp_path)
    )
    caplog.set_level(logging.INFO, logger="Scheduler")

    await manager.enter_maintenance_mode()
    await manager.exit_maintenance_mode()

    refusals = [
        record.getMessage()
        for record in caplog.records
        if "refusing to" in record.getMessage()
    ]
    assert len(refusals) == 2  # one per transition, not one per loop iteration
    assert all("services_control.enabled is not true" in line for line in refusals)
    assert "caramba-backend" in refusals[0] and "agent-forge" in refusals[0]
    assert "stop" in refusals[0] and "start" in refusals[1]


# ── With the authority on, the existing behaviour still works ──────────


async def test_flag_true_stops_on_enter_and_starts_on_exit(monkeypatch, tmp_path, caplog):
    config = write_config(
        tmp_path,
        base_document(
            services_to_stop=["alpha", "beta"], services_control={"enabled": True}
        ),
    )
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=unit_tree(tmp_path)
    )
    caplog.set_level(logging.INFO, logger="Scheduler")

    await manager.enter_maintenance_mode()
    assert recorder.calls == [("stop", "alpha.service"), ("stop", "beta.service")]

    await manager.exit_maintenance_mode()
    assert recorder.calls == [
        ("stop", "alpha.service"),
        ("stop", "beta.service"),
        ("start", "alpha.service"),
        ("start", "beta.service"),
    ]

    # The action markers smoke_boot relies on (#150) keep their exact shape.
    assert "Stopping service: alpha.service" in caplog.text
    assert "Starting service: beta.service" in caplog.text
    assert "Successfully stopped alpha.service" in caplog.text
    assert "Successfully started beta.service" in caplog.text


async def test_units_without_a_suffix_get_the_service_suffix(monkeypatch, tmp_path):
    config = write_config(
        tmp_path,
        base_document(
            services_to_stop=["alpha"], services_control={"enabled": True}
        ),
    )
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=unit_tree(tmp_path)
    )

    await manager.enter_maintenance_mode()

    assert recorder.calls == [("stop", "alpha.service")]


async def test_explicit_unit_suffix_is_preserved(monkeypatch, tmp_path):
    directory = unit_tree(tmp_path)
    (directory / "backup.timer").write_text("[Unit]\nDescription=backup\n")
    config = write_config(
        tmp_path,
        base_document(
            services_to_stop=["backup.timer"], services_control={"enabled": True}
        ),
    )
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=[directory]
    )

    await manager.enter_maintenance_mode()

    assert recorder.calls == [("stop", "backup.timer")]


def test_default_executor_runs_the_expected_privileged_argv(monkeypatch, tmp_path):
    """The one real command shape, asserted on the argv — with a fake ``run``."""
    recorded = []

    class _Completed:
        returncode = 0

    def _fake_run(argv, **kwargs):
        recorded.append((argv, kwargs))
        return _Completed()

    monkeypatch.setattr(subprocess, "run", _fake_run)
    config = write_config(
        tmp_path,
        base_document(services_to_stop=["alpha"], services_control={"enabled": True}),
    )
    monkeypatch.setattr(
        scheduler_manager, "global_settings_file", lambda: config
    )
    manager = scheduler_manager.SchedulerManager(
        unit_search_paths=unit_tree(tmp_path)
    )

    manager.manage_service("alpha", "stop")

    assert recorded == [
        (
            ["sudo", "systemctl", "stop", "alpha.service"],
            {
                "check": True,
                "capture_output": True,
                "timeout": scheduler_manager.SYSTEMCTL_TIMEOUT_S,
            },
        )
    ]


def test_the_process_tripwire_actually_fires():
    """Guard the guard: the default executor cannot reach a real process here."""
    with pytest.raises(_HostProcessAttempted):
        scheduler_manager.run_systemctl_sync("stop", "alpha.service")


# ── A name that does not exist is skipped, not fired ────────────────────


async def test_missing_unit_is_skipped_with_a_line_and_no_call(
    monkeypatch, tmp_path, caplog
):
    config = write_config(
        tmp_path,
        base_document(
            services_to_stop=["caramba-backend"], services_control={"enabled": True}
        ),
    )
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=unit_tree(tmp_path)
    )
    caplog.set_level(logging.WARNING, logger="Scheduler")

    await manager.enter_maintenance_mode()

    assert recorder.calls == []
    skips = [r.getMessage() for r in caplog.records if "Skipping" in r.getMessage()]
    assert len(skips) == 1
    assert "caramba-backend.service" in skips[0]
    assert "not-found" in skips[0]


async def test_missing_unit_is_skipped_on_the_start_path_too(
    monkeypatch, tmp_path, caplog
):
    config = write_config(
        tmp_path,
        base_document(
            services_to_stop=["agent-forge"], services_control={"enabled": True}
        ),
    )
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=unit_tree(tmp_path)
    )
    caplog.set_level(logging.WARNING, logger="Scheduler")
    manager.active_mode = True

    await manager.exit_maintenance_mode()

    assert recorder.calls == []
    assert any("Skipping agent-forge.service" in r.getMessage() for r in caplog.records)


async def test_masked_unit_is_skipped_and_reported_as_masked(
    monkeypatch, tmp_path, caplog
):
    config = write_config(
        tmp_path,
        base_document(
            services_to_stop=["masked"], services_control={"enabled": True}
        ),
    )
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=unit_tree(tmp_path)
    )
    caplog.set_level(logging.WARNING, logger="Scheduler")

    await manager.enter_maintenance_mode()

    assert recorder.calls == []
    skips = [r.getMessage() for r in caplog.records if "Skipping" in r.getMessage()]
    assert len(skips) == 1
    assert "masked" in skips[0] and "masked by" in skips[0]


async def test_alias_symlink_counts_as_found(monkeypatch, tmp_path):
    config = write_config(
        tmp_path,
        base_document(services_to_stop=["alias"], services_control={"enabled": True}),
    )
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=unit_tree(tmp_path)
    )

    await manager.enter_maintenance_mode()

    assert recorder.calls == [("stop", "alias.service")]


async def test_template_instance_resolves_through_its_template(monkeypatch, tmp_path):
    """PR #161 review finding 1: `worker@blue` + `worker@.service` is a real unit."""
    directory = unit_tree(tmp_path)
    (directory / "worker@.service").write_text("[Unit]\nDescription=templated\n")
    config = write_config(
        tmp_path,
        base_document(
            services_to_stop=["worker@blue"], services_control={"enabled": True}
        ),
    )
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=[directory]
    )

    await manager.enter_maintenance_mode()

    # The installed template is the evidence; the instance is what systemd acts on.
    assert recorder.calls == [("stop", "worker@blue.service")]


def test_template_lookup_is_reported_as_found(tmp_path):
    directory = unit_tree(tmp_path)
    (directory / "worker@.service").write_text("[Unit]\nDescription=templated\n")

    unit = scheduler_manager.lookup_host_unit("worker@blue", [directory])

    assert unit.state == "found"
    assert unit.name == "worker@blue.service"
    assert unit.path == directory / "worker@.service"


def test_zero_byte_unit_file_is_masked(tmp_path):
    """PR #161 review finding 4: an empty unit file loads as `masked`."""
    directory = unit_tree(tmp_path)
    (directory / "empty.service").write_text("")

    unit = scheduler_manager.lookup_host_unit("empty", [directory])

    assert unit.state == "masked"
    assert unit.name == "empty.service"


def test_symlink_to_a_zero_byte_unit_file_is_masked(tmp_path):
    directory = unit_tree(tmp_path)
    (directory / "hollow.service").write_text("")
    (directory / "via-empty.service").symlink_to(directory / "hollow.service")

    unit = scheduler_manager.lookup_host_unit("via-empty", [directory])

    assert unit.state == "masked"
    assert unit.name == "via-empty.service"


@pytest.mark.parametrize("shape", ["empty-file", "symlink-to-empty"])
async def test_masked_by_emptiness_never_reaches_the_executor(
    monkeypatch, tmp_path, caplog, shape
):
    directory = unit_tree(tmp_path)
    if shape == "empty-file":
        (directory / "hollow.service").write_text("")
    else:
        (directory / "target.service").write_text("")
        (directory / "hollow.service").symlink_to(directory / "target.service")
    config = write_config(
        tmp_path,
        base_document(services_to_stop=["hollow"], services_control={"enabled": True}),
    )
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=[directory]
    )
    caplog.set_level(logging.WARNING, logger="Scheduler")

    await manager.enter_maintenance_mode()

    assert recorder.calls == []
    skips = [r.getMessage() for r in caplog.records if "skipping" in r.getMessage().lower()]
    assert skips and "masked" in skips[0]


def test_template_name_of_a_plain_or_template_unit_is_none():
    assert scheduler_manager.template_unit_name("worker@blue.service") == "worker@.service"
    assert scheduler_manager.template_unit_name("worker@.service") is None
    assert scheduler_manager.template_unit_name("worker.service") is None


async def test_instance_without_its_template_is_skipped(monkeypatch, tmp_path, caplog):
    config = write_config(
        tmp_path,
        base_document(
            services_to_stop=["worker@blue"], services_control={"enabled": True}
        ),
    )
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=unit_tree(tmp_path)
    )
    caplog.set_level(logging.WARNING, logger="Scheduler")

    await manager.enter_maintenance_mode()

    assert recorder.calls == []
    assert any(
        "Skipping worker@blue.service" in record.getMessage()
        and "not-found" in record.getMessage()
        for record in caplog.records
    )


async def test_a_symlink_loop_is_skipped_not_a_loop_killer(monkeypatch, tmp_path, caplog):
    """PR #161 review finding 2: an unresolvable symlink must never crash the loop.

    Python answered ``RuntimeError`` for a symlink loop up to 3.12 and
    ``OSError`` since; both are simulated here so the regression is covered on
    any interpreter.
    """
    directory = unit_tree(tmp_path)
    (directory / "looping.service").symlink_to(directory / "looping.service")

    real_resolve = pathlib.Path.resolve

    def _raising_resolve(self, *args, **kwargs):
        if self.name == "looping.service":
            raise RuntimeError("Symlink loop from 'looping.service'")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "resolve", _raising_resolve)
    config = write_config(
        tmp_path,
        base_document(
            services_to_stop=["looping"], services_control={"enabled": True}
        ),
    )
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=[directory]
    )
    caplog.set_level(logging.WARNING, logger="Scheduler")

    await manager.enter_maintenance_mode()

    assert recorder.calls == []
    skips = [record.getMessage() for record in caplog.records if "Skipping" in record.getMessage()]
    assert len(skips) == 1
    assert "looping.service" in skips[0] and "cannot be resolved" in skips[0]


def test_an_os_error_symlink_is_reported_as_unreadable(tmp_path):
    directory = unit_tree(tmp_path)
    (directory / "broken.service").symlink_to(directory / "broken.service")

    real_resolve = pathlib.Path.resolve

    def _raising_resolve(self, *args, **kwargs):
        if self.name == "broken.service":
            raise OSError(40, "Too many levels of symbolic links")
        return real_resolve(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(pathlib.Path, "resolve", _raising_resolve)
        unit = scheduler_manager.lookup_host_unit("broken", [directory])

    assert unit.state == "unreadable"
    assert unit.name == "broken.service"


@pytest.mark.parametrize("name", ["_worker", ":", ".hidden", "_worker@blue"])
async def test_valid_initial_characters_do_reach_the_executor(
    monkeypatch, tmp_path, name
):
    """PR #161 review finding 3: systemd allows `_`, `:` and `.` as the first
    character of the prefix, so the name must not be rejected as invalid."""
    directory = unit_tree(tmp_path)
    unit_file = directory / ("_worker@.service" if "@" in name else f"{name}.service")
    unit_file.write_text("[Unit]\nDescription=underscored\n")
    config = write_config(
        tmp_path,
        base_document(services_to_stop=[name], services_control={"enabled": True}),
    )
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=[directory]
    )

    await manager.enter_maintenance_mode()

    expected = "_worker@blue.service" if "@" in name else f"{name}.service"
    assert recorder.calls == [("stop", expected)]


@pytest.mark.parametrize("name", ["../etc/passwd", "--now", "with space", "/bin/sh"])
async def test_invalid_unit_names_never_reach_the_executor(
    monkeypatch, tmp_path, caplog, name
):
    config = write_config(
        tmp_path,
        base_document(services_to_stop=[name], services_control={"enabled": True}),
    )
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=unit_tree(tmp_path)
    )
    caplog.set_level(logging.WARNING, logger="Scheduler")

    await manager.enter_maintenance_mode()

    assert recorder.calls == []
    assert any("not a systemd unit name" in r.getMessage() for r in caplog.records)


# ── An empty list stays quiet ──────────────────────────────────────────


@pytest.mark.parametrize("enabled", [True, False, _UNSET])
async def test_empty_list_is_quiet_whatever_the_switch_says(
    monkeypatch, tmp_path, caplog, enabled
):
    services_control = {} if enabled is _UNSET else {"enabled": enabled}
    document = base_document(services_to_stop=[], services_control=services_control)
    config = write_config(tmp_path, document)
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=unit_tree(tmp_path)
    )
    caplog.set_level(logging.INFO, logger="Scheduler")

    await manager.enter_maintenance_mode()
    await manager.exit_maintenance_mode()

    assert recorder.calls == []
    assert "refusing to" not in caplog.text
    assert "Skipping" not in caplog.text
    # The announcements are still the window contract (#147/#150).
    assert "Entering Maintenance Mode (Idle Window)" in caplog.text
    assert "Exiting Maintenance Mode" in caplog.text


# ── The flag value is validated loudly ─────────────────────────────────


@pytest.mark.parametrize("value", ["maybe", "true", 1, 0, [], {}, None, ""])
def test_malformed_flag_value_is_rejected_loudly(monkeypatch, tmp_path, value):
    config = write_config(
        tmp_path, base_document(services_control={"enabled": value})
    )
    monkeypatch.setattr(
        scheduler_manager, "global_settings_file", lambda: config
    )

    with pytest.raises(ValueError) as excinfo:
        scheduler_manager.SchedulerManager(unit_search_paths=())

    message = str(excinfo.value)
    assert "services_control.enabled" in message
    assert str(config) in message


@pytest.mark.parametrize("section", ["yes", ["enabled"], 1])
def test_malformed_services_control_section_is_rejected_loudly(
    monkeypatch, tmp_path, section
):
    config = write_config(tmp_path, base_document(services_control=section))
    monkeypatch.setattr(
        scheduler_manager, "global_settings_file", lambda: config
    )

    with pytest.raises(ValueError) as excinfo:
        scheduler_manager.SchedulerManager(unit_search_paths=())

    assert "services_control" in str(excinfo.value)


@pytest.mark.parametrize("enabled,expected", [(True, True), (False, False)])
def test_boolean_flag_values_are_read_as_given(monkeypatch, tmp_path, enabled, expected):
    config = write_config(
        tmp_path, base_document(services_control={"enabled": enabled})
    )
    manager = build_manager(monkeypatch, config, search_paths=())

    assert manager.service_control_enabled is expected


def test_absent_section_and_absent_flag_both_mean_off(monkeypatch, tmp_path):
    for document in (
        base_document(),  # services_control: {enabled: false}
        base_document(services_control={}),
        {k: v for k, v in base_document().items() if k != "services_control"},
    ):
        config = write_config(tmp_path, document)
        manager = build_manager(monkeypatch, config, search_paths=())
        assert manager.service_control_enabled is False


# ── The window evaluation is injectable ────────────────────────────────


@pytest.mark.parametrize(
    "now,expected",
    [
        (datetime.datetime(2026, 11, 30, 4, 0), True),    # Monday, first hour
        (datetime.datetime(2026, 11, 30, 10, 59), True),  # Monday, last minute
        (datetime.datetime(2026, 11, 30, 11, 0), False),  # Monday, end is exclusive
        (datetime.datetime(2026, 11, 30, 3, 59), False),  # Monday, before
        (datetime.datetime(2026, 11, 28, 6, 0), False),   # Saturday
        (datetime.datetime(2026, 11, 29, 6, 0), False),   # Sunday
    ],
)
def test_window_evaluation_takes_an_explicit_clock(monkeypatch, tmp_path, now, expected):
    config = write_config(tmp_path, base_document(services_to_stop=["alpha"]))
    manager = build_manager(monkeypatch, config, search_paths=())

    assert manager.is_idle_window(now) is expected


# ── The repository config itself is pinned ─────────────────────────────


def test_repository_config_ships_an_empty_list_and_the_switch_off():
    """The repo config is what every copy inherits: it must name no unit."""
    document = yaml.safe_load(
        (REPO / "config" / "global.settings.yaml").read_text(encoding="utf-8")
    )
    assert document["services_to_stop"] == []
    assert document["services_control"]["enabled"] is False


async def test_the_repository_config_reaches_no_privileged_path(monkeypatch, caplog):
    """End to end on the real repo config: a weekday inside the window, zero calls.

    The defect fired on exactly this combination (weekday, 04:00-11:00 UTC, the
    repository config) and produced two failing ``sudo systemctl stop`` calls.
    """
    recorded = []

    class _Completed:
        returncode = 0

    def _fake_run(argv, **kwargs):
        recorded.append((argv, kwargs))
        return _Completed()

    monkeypatch.setattr(subprocess, "run", _fake_run)
    repo_config = REPO / "config" / "global.settings.yaml"
    manager = scheduler_manager.SchedulerManager()
    if manager.config_path != repo_config:
        pytest.skip(f"config resolved to {manager.config_path}, not the repo config")

    assert manager.services_to_manage == []
    assert manager.service_control_enabled is False
    assert manager._systemctl is scheduler_manager.run_systemctl_sync
    # Monday 2026-11-30, 06:00 — the day and hour the defect fired on.
    indeed_open = datetime.datetime(2026, 11, 30, 6, 0)
    assert manager.is_idle_window(indeed_open) is True
    caplog.set_level(logging.INFO, logger="Scheduler")

    await manager.enter_maintenance_mode()
    await manager.exit_maintenance_mode()

    assert recorded == []
    assert "Entering Maintenance Mode (Idle Window)" in caplog.text
    assert "Exiting Maintenance Mode" in caplog.text


async def test_no_action_scheduler_lines_never_look_like_backend_contact(
    monkeypatch, tmp_path, caplog
):
    """Announcements, refusals and skips must never match the contact markers.

    #150: the maintenance-mode announcements used to match; the marker list now
    holds only action markers, and every line this path emits is checked.
    """
    config = write_config(
        tmp_path,
        base_document(
            services_to_stop=["caramba-backend", "masked", "--now"],
        ),
    )
    recorder = Recorder()
    manager = build_manager(
        monkeypatch, config, runner=recorder, search_paths=unit_tree(tmp_path)
    )
    caplog.set_level(logging.DEBUG, logger="Scheduler")

    # Authority off: refusal.
    await manager.enter_maintenance_mode()
    # Authority on, units missing/masked/invalid: skips.
    manager.service_control_enabled = True
    await manager.exit_maintenance_mode()

    assert recorder.calls == []
    assert caplog.records, "the test needs some log output to be meaningful"
    # The announcements are part of the checked output, not skipped any more.
    assert "Entering Maintenance Mode (Idle Window)" in caplog.text
    assert "Exiting Maintenance Mode" in caplog.text
    for record in caplog.records:
        message = record.getMessage()
        collisions = [m for m in smoke.BACKEND_CONTACT_MARKERS if m in message]
        assert not collisions, (
            f"a no-action scheduler line would trip smoke_boot's guard: "
            f"{message!r} matches {collisions}"
        )


# ── The read-only lookup itself ────────────────────────────────────────


def test_lookup_reports_found_masked_and_missing(tmp_path):
    directory = unit_tree(tmp_path)

    found = scheduler_manager.lookup_host_unit("alpha", [directory])
    masked = scheduler_manager.lookup_host_unit("masked", [directory])
    missing = scheduler_manager.lookup_host_unit("does-not-exist", [directory])

    assert (found.state, found.name) == ("found", "alpha.service")
    assert masked.state == "masked"
    assert missing.state == "missing"


def test_lookup_prefers_the_higher_precedence_directory(tmp_path):
    etc = tmp_path / "etc-systemd"
    usr = tmp_path / "usr-systemd"
    etc.mkdir()
    usr.mkdir()
    (etc / "alpha.service").write_text("[Unit]\nDescription=etc\n")
    (usr / "alpha.service").write_text("[Unit]\nDescription=usr\n")

    unit = scheduler_manager.lookup_host_unit("alpha", [etc, usr])

    assert unit.path == etc / "alpha.service"
