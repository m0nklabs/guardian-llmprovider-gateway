"""Tests for ``scripts/self_deploy.py``.

Two kinds of coverage, split on purpose:

* **Decision logic against real git.**  Every refusal case (dirty deployment
  code, wrong commit, no fast-forward, a local change the merge would clobber,
  a pending transient unit, a foreign tree, a red gate, a moved ``origin/main``)
  runs in a throwaway repository under ``tmp_path`` with a bare ``origin``.
  Nothing about git is mocked.
* **The external world.**  ``systemd``, ``sudo``, the gate's *execution* and
  the post-restart verifier are faked by one command runner that delegates
  every other command to the real subprocess runner.  The transient unit's
  command line is asserted argument by argument.

A green run here does **not** prove that a real restart works; it proves that
the tool refuses the unsafe cases and constructs the detached command it claims
to construct.  The real restart is exercised only by the transient unit itself,
whose outcome lands in the state file and the journal.
"""

from __future__ import annotations

import dataclasses
import fcntl
import importlib.util
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import threading

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "self_deploy.py"

_SPEC = importlib.util.spec_from_file_location("self_deploy", SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
tool = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("self_deploy", tool)
_SPEC.loader.exec_module(tool)

UNIT = "guardian-llmprovider-gateway"
SYSTEMCTL = str(pathlib.Path(shutil.which("systemctl") or "systemctl").resolve())
SYSTEMD_RUN = str(pathlib.Path(shutil.which("systemd-run") or "systemd-run").resolve())


# ── Throwaway repositories ─────────────────────────────────────────────

#: A hermetic git environment: the host's signing/hook/default-branch config
#: must not leak into the fixtures (or into the tool's inherited subprocesses).
_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Self Deploy Test",
    "GIT_AUTHOR_EMAIL": "self-deploy@example.invalid",
    "GIT_COMMITTER_NAME": "Self Deploy Test",
    "GIT_COMMITTER_EMAIL": "self-deploy@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}


@pytest.fixture(autouse=True)
def hermetic_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """The module's own git subprocesses must inherit the hermetic config too."""
    for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_TERMINAL_PROMPT"):
        monkeypatch.setenv(key, _GIT_ENV[key])


def git(cwd: pathlib.Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, env=_GIT_ENV, check=False
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"
    return proc.stdout.strip()


def commit(work: pathlib.Path, message: str) -> str:
    git(work, "add", "-A")
    git(work, "commit", "-m", message)
    return git(work, "rev-parse", "HEAD")


CONFIG_BASE = """\
proxy:
  port: 11434
queue:
  max_concurrent: 1
"""

CONFIG_DELTA = """\
proxy:
  port: 11434
queue:
  max_concurrent: 2
"""


@dataclasses.dataclass
class Deployment:
    work: pathlib.Path
    seed: pathlib.Path
    origin: pathlib.Path
    base: str
    target: str


def make_deployment(
    tmp_path: pathlib.Path,
    *,
    advance: tuple[str, ...] = ("app/merged.py",),
    delta_path: str = "config/global.settings.yaml",
    delta_text: str = CONFIG_DELTA,
    force_track: tuple[str, ...] = (),
) -> Deployment:
    """The live shape: a clean clone one commit behind ``origin/main`` plus a delta."""
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))

    seed = tmp_path / "seed"
    git(tmp_path, "init", "-b", "main", str(seed))
    (seed / ".gitignore").write_text("data/\nvenv/\n__pycache__/\n")
    (seed / "app").mkdir()
    (seed / "app" / "__init__.py").write_text("")
    (seed / "app" / "main.py").write_text("VALUE = 1\n")
    (seed / "config").mkdir()
    (seed / "config" / "global.settings.yaml").write_text(CONFIG_BASE)
    (seed / "README.md").write_text("# deploy fixture\n")
    (seed / "scripts").mkdir()
    shutil.copy2(REPO / "scripts" / "self_deploy.py", seed / "scripts" / "self_deploy.py")
    shutil.copy2(
        REPO / "scripts" / "pre_restart_check.py",
        seed / "scripts" / "pre_restart_check.py",
    )
    # The verifier is a stub here: the fake runner intercepts execution, and
    # only its presence in the deployed tree is under test.
    (seed / "scripts" / "verify_post_restart.py").write_text('"""test stub"""\n')
    commit(seed, "initial")
    git(seed, "remote", "add", "origin", str(origin))
    git(seed, "push", "-u", "origin", "main")

    work = tmp_path / "work"
    git(tmp_path, "clone", str(origin), str(work))
    base = git(work, "rev-parse", "HEAD")

    for path in advance:
        target_file = seed / path
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_text(f"# merged {path}\n")
    for path in force_track:
        # ``git add -A`` skips ignored paths; the target tracks these anyway.
        git(seed, "add", "-f", path)
    commit(seed, "merged change")
    git(seed, "push", "origin", "main")
    git(work, "fetch", "origin")
    target = git(work, "rev-parse", "origin/main")

    if delta_path:
        delta_file = work / delta_path
        delta_file.parent.mkdir(parents=True, exist_ok=True)
        delta_file.write_text(delta_text)

    return Deployment(work=work, seed=seed, origin=origin, base=base, target=target)


def advance_origin(seed: pathlib.Path, work: pathlib.Path, path: str = "app/later.py") -> str:
    """Move ``origin/main`` while a gate is running, and update the work clone."""
    target_file = seed / path
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_text("# moved during the gate\n")
    moved = commit(seed, "moved during the gate")
    git(seed, "push", "origin", "main")
    git(work, "fetch", "origin")
    return moved


class FakeWorld:
    """Fake only the outside world: systemd, sudo, gate execution, health.

    Every unrecognised command (all git calls) is delegated to the real
    subprocess runner, so the fixtures above are exercised for real.
    """

    def __init__(
        self,
        deployment: Deployment,
        *,
        gate_rc: int = 0,
        schedule_rc: int = 0,
        restart_rcs: list[int] | None = None,
        health_rcs: list[int] | None = None,
        deployed_root: pathlib.Path | None = None,
        transient_active: str = "inactive",
        transient_load: str = "not-found",
        after_gate=None,
    ) -> None:
        self.deployment = deployment
        self.gate_rc = gate_rc
        self.schedule_rc = schedule_rc
        self.restart_rcs = list(restart_rcs or [])
        self.health_rcs = list(health_rcs or [])
        self.deployed_root = deployed_root or deployment.work
        self.transient_active = transient_active
        self.transient_load = transient_load
        self.after_gate = after_gate
        self.gate_calls: list[list[str]] = []
        self.health_calls: list[list[str]] = []
        self.schedule_calls: list[list[str]] = []
        self.restart_calls: list[list[str]] = []
        self.show_calls: list[tuple[str, str]] = []

    # systemd ──────────────────────────────────────────────────────────
    def _show(self, argv: list[str]) -> str:
        prop = argv[argv.index("-p") + 1]
        name = argv[-1]
        self.show_calls.append((prop, name))
        if name == UNIT:
            return {
                "Id": f"{UNIT}.service",
                "LoadState": "loaded",
                "WorkingDirectory": str(self.deployed_root),
                "ActiveState": "active",
            }.get(prop, "")
        if prop == "ActiveState":
            return self.transient_active
        if prop == "LoadState":
            return self.transient_load
        return ""

    def __call__(self, argv, *, cwd=None, timeout=None, env=None):
        argv = [str(part) for part in argv]

        if argv[0] == "systemctl":
            return tool.CommandResult(tuple(argv), 0, self._show(argv), "")

        if argv[0] == "sudo":
            if argv[1:3] == ["-n", "-l"]:
                return tool.CommandResult(
                    tuple(argv),
                    0,
                    "User flip may run the following commands on test-host:\n"
                    "    (ALL : ALL) NOPASSWD: ALL\n",
                    "",
                )
            if any(pathlib.Path(part).name == "systemd-run" for part in argv):
                self.schedule_calls.append(argv)
                return tool.CommandResult(tuple(argv), self.schedule_rc, "", "")
            if (
                any(pathlib.Path(part).name == "systemctl" for part in argv)
                and "restart" in argv
            ):
                self.restart_calls.append(argv)
                code = self.restart_rcs.pop(0) if self.restart_rcs else 0
                return tool.CommandResult(tuple(argv), code, "", "" if code == 0 else "restart failed")
            return tool.CommandResult(tuple(argv), 0, "", "")

        if any(part.endswith("pre_restart_check.py") for part in argv[:2]):
            self.gate_calls.append(argv)
            if self.after_gate is not None:
                self.after_gate()
            return tool.CommandResult(tuple(argv), self.gate_rc, "gate output\n", "")

        if any(part.endswith("verify_post_restart.py") for part in argv[:2]):
            self.health_calls.append(argv)
            code = self.health_rcs.pop(0) if self.health_rcs else 0
            if code == 2:
                checks = [
                    {"check": "service_identity", "status": "PASS", "detail": "ok"},
                    {
                        "check": "privilege_scope_grace",
                        "status": "SKIP",
                        "detail": "grace window closed at 2026-11-11: the legacy key is "
                        "client-only now (403), so no scope-grace line can be emitted",
                    },
                    {
                        "check": "capture_modes",
                        "status": "SKIP",
                        "detail": "no media file was written since the restart during the 3s wait",
                    },
                ]
            elif code == 3:
                checks = []
            elif code == 0:
                checks = [{"check": "service_identity", "status": "PASS", "detail": "ok"}]
            else:
                checks = [{"check": "service_identity", "status": "FAIL", "detail": "failed"}]
            document = {
                "checks": checks,
                "deployed_commit": {"sha": self.deployment.target},
            }
            return tool.CommandResult(tuple(argv), code, json.dumps(document), "")

        return tool.run_command(argv, cwd=cwd, timeout=timeout, env=env)

    def terminal_free(self, argv, *, timeout=None):
        """A terminal-free permission probe succeeds unless a test says otherwise."""
        return tool.CommandResult(tuple(str(part) for part in argv), 0, "", "")


def run_main(args: list[str], world: FakeWorld) -> int:
    return tool.main(args, run=world, sleep=lambda _seconds: None)


def state_path(deployment: Deployment) -> pathlib.Path:
    return deployment.work / "data" / "self-deploy" / "state.json"


def load_state(deployment: Deployment) -> dict:
    return json.loads(state_path(deployment).read_text())


# ── Command construction ──────────────────────────────────────────────


def make_plan(deployment: Deployment, **overrides) -> tool.DeployPlan:
    values = dict(
        repo=deployment.work,
        unit=UNIT,
        transient_unit="guardian-self-deploy",
        previous=deployment.base,
        target=deployment.target,
        origin_main=deployment.target,
        branch="main",
        run_id="20261207T101500123456Z-abcdef123456-deadbeef",
        delay_s=5,
        health_attempts=6,
        health_interval_s=5,
        python="/deployed/venv/bin/python",
        script=deployment.work / "scripts" / "self_deploy.py",
        gate_script=deployment.work / "scripts" / "pre_restart_check.py",
        verifier=deployment.work / "scripts" / "verify_post_restart.py",
        state_path=deployment.work / "data" / "self-deploy" / "state.json",
        patch_path=deployment.work / "data" / "self-deploy" / "local-delta.patch",
        gate_log=deployment.work / "data" / "self-deploy" / "gate.log",
        user="flip",
        group="flip",
    )
    values.update(overrides)
    return tool.DeployPlan(**values)


def test_transient_argv_is_a_detached_timer_with_the_full_worker_pin(tmp_path):
    deployment = make_deployment(tmp_path)
    plan = make_plan(deployment)
    argv = tool.build_transient_argv(plan)

    assert argv[:3] == ["sudo", "-n", SYSTEMD_RUN]
    assert "--unit=guardian-self-deploy" in argv
    assert "--on-active=+5s" in argv
    assert "--collect" in argv
    assert "--uid=flip" in argv and "--gid=flip" in argv
    assert f"--working-directory={deployment.work}" in argv

    execute_at = argv.index("execute")
    worker = argv[execute_at:]
    assert worker == [
        "execute",
        "--repo",
        str(deployment.work),
        "--unit",
        UNIT,
        "--state-file",
        str(plan.state_path),
        "--run-id",
        plan.run_id,
        "--previous",
        deployment.base,
        "--target",
        deployment.target,
        "--patch",
        str(plan.patch_path),
        "--health-attempts",
        "6",
        "--health-interval",
        "5",
        "--python",
        "/deployed/venv/bin/python",
        "--systemctl",
        SYSTEMCTL,
    ]
    # The command is an argv list; nothing is handed to a shell.
    assert all(isinstance(part, str) for part in argv)
    assert ";" not in " ".join(argv) and "&&" not in " ".join(argv)


def test_gate_command_runs_the_gate_in_the_deployed_tree_and_pins_the_target(tmp_path):
    deployment = make_deployment(tmp_path)
    argv = tool.build_gate_argv(deployment.work, "/deployed/venv/bin/python", deployment.target)
    assert argv == [
        "/deployed/venv/bin/python",
        str(deployment.work / "scripts" / "pre_restart_check.py"),
        "--expect-head",
        deployment.target,
    ]


def test_health_command_uses_the_post_restart_verifier_not_a_parallel_check(tmp_path):
    deployment = make_deployment(tmp_path)
    argv = tool.build_health_argv(deployment.work, "/deployed/venv/bin/python", UNIT)
    assert argv == [
        "/deployed/venv/bin/python",
        str(deployment.work / "scripts" / "verify_post_restart.py"),
        "--json",
        "--unit",
        UNIT,
    ]


def test_health_command_leaves_the_probe_target_to_the_verifier(tmp_path):
    """#242: the verifier derives the listener from the deployed configuration."""
    deployment = make_deployment(tmp_path)
    argv = tool.build_health_argv(deployment.work, "/deployed/venv/bin/python", UNIT)
    assert "--url" not in argv
    assert "--ca" not in argv


def test_restart_command_is_non_interactive_sudo_not_an_inline_shell(tmp_path):
    argv = tool.build_restart_argv(UNIT)
    assert argv == ["sudo", "-n", SYSTEMCTL, "restart", UNIT]


def test_the_fast_forward_never_overwrites_ignored_files():
    """``git merge`` overwrites ignored files unless the flag is explicit."""
    assert tool.build_merge_argv("abc123") == [
        "merge",
        "--ff-only",
        "--no-overwrite-ignore",
        "abc123",
    ]


NOPASSWD_LISTING = """\
User flip may run the following commands on test-host:
{body}
"""


def _nopasswd(body: str, command_argv: list[str]) -> bool:
    return tool._nopasswd_covers(NOPASSWD_LISTING.format(body=body), command_argv)


@pytest.mark.parametrize(
    ("body", "command_argv", "expected"),
    [
        # A whole-command grant authorizes any argument list.
        ("    (root) NOPASSWD: /usr/bin/systemd-run", [SYSTEMD_RUN, "--unit=x"], True),
        ("    (ALL : ALL) NOPASSWD: ALL", [SYSTEMCTL, "restart", UNIT], True),
        # The worker's sudo runs as root; a non-root runas list grants nothing.
        (
            f"    (backup) NOPASSWD: /usr/bin/systemctl restart {UNIT}",
            [SYSTEMCTL, "restart", UNIT],
            False,
        ),
        (
            f"    (root, backup) NOPASSWD: /usr/bin/systemctl restart {UNIT}",
            [SYSTEMCTL, "restart", UNIT],
            True,
        ),
        (
            f"    (!root, ALL) NOPASSWD: /usr/bin/systemctl restart {UNIT}",
            [SYSTEMCTL, "restart", UNIT],
            False,
        ),
        # An argument-restricted grant must match the complete command we run.
        (
            f"    (root) NOPASSWD: /usr/bin/systemctl restart {UNIT}",
            [SYSTEMCTL, "restart", UNIT],
            True,
        ),
        # Sudo matches executable paths, not basenames.
        (
            f"    (root) NOPASSWD: /opt/admin/systemctl restart {UNIT}",
            [SYSTEMCTL, "restart", UNIT],
            False,
        ),
        (
            f"    (root) NOPASSWD: /opt/admin/systemctl restart {UNIT}",
            ["/opt/admin/systemctl", "restart", UNIT],
            True,
        ),
        (
            "    (root) NOPASSWD: /usr/bin/systemctl restart other-unit",
            [SYSTEMCTL, "restart", UNIT],
            False,
        ),
        # ``systemctl status`` must never stand in for ``systemctl restart``.
        (
            f"    (root) NOPASSWD: /usr/bin/systemctl status {UNIT}",
            [SYSTEMCTL, "restart", UNIT],
            False,
        ),
        (
            f"    (root) NOPASSWD: /usr/bin/systemd-run, /usr/bin/systemctl status {UNIT}",
            [SYSTEMCTL, "restart", UNIT],
            False,
        ),
        # A command that is not granted at all grants nothing.
        ("    (root) NOPASSWD: /usr/bin/systemd-run", [SYSTEMCTL, "restart", UNIT], False),
        # No NOPASSWD tag means a password (or a stale ticket) is required.
        (f"    (root) /usr/bin/systemctl restart {UNIT}", [SYSTEMCTL, "restart", UNIT], False),
        # Unprovable argument patterns (sudo's own wildcards, ``""``) fail closed.
        ("    (root) NOPASSWD: /usr/bin/systemctl restart *", [SYSTEMCTL, "restart", UNIT], False),
        ("    (root) NOPASSWD: /usr/bin/systemctl \"\"", [SYSTEMCTL, "restart", UNIT], False),
        # A negated grant wins over a permissive one.
        (
            "    (root) NOPASSWD: ALL, !/usr/bin/systemctl",
            [SYSTEMCTL, "restart", UNIT],
            False,
        ),
        (
            "    (root) NOPASSWD: ALL, !/usr/bin/systemctl restart *",
            [SYSTEMCTL, "restart", UNIT],
            False,
        ),
        # A later matching PASSWD rule overrides an earlier broad grant.
        (
            f"    (root) NOPASSWD: ALL, PASSWD: /usr/bin/systemctl restart {UNIT}",
            [SYSTEMCTL, "restart", UNIT],
            False,
        ),
        (
            "    (root) NOPASSWD: ALL\n"
            f"    (root) PASSWD: /usr/bin/systemctl restart {UNIT}",
            [SYSTEMCTL, "restart", UNIT],
            False,
        ),
        (
            f"    (root) PASSWD: /usr/bin/systemctl restart {UNIT}\n"
            "    (root) NOPASSWD: ALL",
            [SYSTEMCTL, "restart", UNIT],
            True,
        ),
    ],
)
def test_nopasswd_matching_requires_the_complete_command(body, command_argv, expected):
    assert _nopasswd(body, command_argv) is expected


# ── Refusals: real git, faked systemd only ───────────────────────────


def test_refuses_when_app_or_scripts_is_dirty(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    (deployment.work / "app" / "main.py").write_text("VALUE = 2\n")
    world = FakeWorld(deployment)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    assert "REFUSED [dirty_deployment_code]" in capsys.readouterr().err
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert not state_path(deployment).exists()
    assert world.gate_calls == [] and world.schedule_calls == []


def test_refuses_untracked_files_under_scripts(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    (deployment.work / "scripts" / "sneaky.py").write_text("# untracked\n")
    world = FakeWorld(deployment)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    assert "REFUSED [dirty_deployment_code]" in capsys.readouterr().err
    assert world.gate_calls == []


def test_refuses_a_commit_that_is_not_the_origin_main_tip(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    world = FakeWorld(deployment)

    code = run_main(
        ["run", "--repo", str(deployment.work), "--commit", deployment.base], world
    )

    assert code == tool.EXIT_REFUSED
    assert "REFUSED [origin_main_mismatch]" in capsys.readouterr().err
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert world.gate_calls == [] and world.schedule_calls == []


def test_refuses_when_head_is_not_an_ancestor_of_main(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    (deployment.work / "app" / "main.py").write_text("VALUE = 99\n")
    commit(deployment.work, "local unpushed work")
    world = FakeWorld(deployment)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    assert "REFUSED [not_a_fast_forward]" in capsys.readouterr().err
    assert world.gate_calls == [] and world.schedule_calls == []


def test_refuses_when_the_fast_forward_would_clobber_a_local_change(tmp_path, capsys):
    deployment = make_deployment(tmp_path, advance=("README.md",), delta_path="README.md")
    (deployment.work / "README.md").write_text("# local operator edit\n")
    world = FakeWorld(deployment)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [local_changes_would_be_overwritten]" in error
    assert "README.md" in error
    assert world.gate_calls == [] and world.schedule_calls == []


def test_refuses_to_deploy_when_head_is_already_the_target(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    git(deployment.work, "merge", "--ff-only", deployment.target)
    world = FakeWorld(deployment)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    assert "REFUSED [already_at_target]" in capsys.readouterr().err
    assert world.gate_calls == [] and world.schedule_calls == []


def test_refuses_when_a_transient_deploy_is_still_pending(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    world = FakeWorld(deployment, transient_active="active")

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_PENDING
    assert "REFUSED [deploy_pending]" in capsys.readouterr().err
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert world.gate_calls == [] and world.schedule_calls == []


def test_refuses_a_stale_transient_unit_with_the_reset_hint(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    world = FakeWorld(deployment, transient_active="inactive", transient_load="loaded")

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [transient_unit_stale]" in error
    assert "reset-failed" in error
    assert world.schedule_calls == []


def test_refuses_from_a_worktree_that_is_not_the_deployed_tree(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    world = FakeWorld(deployment, deployed_root=elsewhere)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [not_deployment_tree]" in error
    assert str(elsewhere) in error and str(deployment.work) in error
    assert world.gate_calls == [] and world.schedule_calls == []


def test_refuses_when_non_interactive_sudo_is_unavailable(tmp_path, capsys):
    deployment = make_deployment(tmp_path)

    class NoSudo(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            argv = [str(part) for part in argv]
            if argv[:3] == ["sudo", "-n", "-l"]:
                return tool.CommandResult(tuple(argv), 1, "", "a password is required")
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    world = NoSudo(deployment)
    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    assert "REFUSED [sudo_unavailable]" in capsys.readouterr().err
    assert world.schedule_calls == []


def test_refuses_a_sudo_policy_that_requires_a_terminal(tmp_path, capsys):
    """A terminal-only policy cannot authorize the detached worker's restarts."""
    deployment = make_deployment(tmp_path)

    class RequireTTY(FakeWorld):
        def terminal_free(self, argv, *, timeout=None):
            return tool.CommandResult(
                tuple(str(part) for part in argv),
                1,
                "",
                "sudo: a terminal is required to authenticate",
            )

    world = RequireTTY(deployment)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [sudo_tty_required]" in error
    assert "terminal" in error
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert world.schedule_calls == []


def test_refuses_a_cached_sudo_ticket_the_detached_worker_cannot_use(tmp_path, capsys):
    """``sudo -n true`` passes on a terminal ticket the worker never inherits."""
    deployment = make_deployment(tmp_path)

    class CachedTicket(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            argv = [str(part) for part in argv]
            if argv[:3] == ["sudo", "-n", "-l"]:
                return tool.CommandResult(
                    tuple(argv),
                    0,
                    "User flip may run the following commands on test-host:\n"
                    "    (ALL : ALL) ALL\n",
                    "",
                )
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    world = CachedTicket(deployment)
    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [sudo_password_required]" in error
    assert "systemd-run" in error and "systemctl" in error
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert world.schedule_calls == []


def test_refuses_passwordless_sudo_that_does_not_cover_the_restart(tmp_path, capsys):
    deployment = make_deployment(tmp_path)

    class PartialSudo(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            argv = [str(part) for part in argv]
            if argv[:3] == ["sudo", "-n", "-l"]:
                return tool.CommandResult(
                    tuple(argv),
                    0,
                    "User flip may run the following commands on test-host:\n"
                    "    (root) NOPASSWD: /usr/bin/systemd-run\n"
                    "    (root) /usr/bin/systemctl restart guardian-llmprovider-gateway\n",
                    "",
                )
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    world = PartialSudo(deployment)
    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [sudo_password_required]" in error
    assert "systemctl" in error
    assert world.schedule_calls == []


def _sudo_listing_world(deployment: Deployment, body: str) -> FakeWorld:
    class Listing(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            argv = [str(part) for part in argv]
            if argv[:3] == ["sudo", "-n", "-l"]:
                return tool.CommandResult(
                    tuple(argv),
                    0,
                    "User flip may run the following commands on test-host:\n" + body,
                    "",
                )
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    return Listing(deployment)


def test_refuses_a_passwordless_systemctl_status_grant_for_the_restart(tmp_path, capsys):
    """``NOPASSWD: systemctl status`` must not authorize ``systemctl restart``.

    The parser used to split arguments into separate tokens, so any NOPASSWD
    clause naming ``/usr/bin/systemctl`` (even only for ``status``) covered the
    restart; the worker then could not restart anything after advancing the tree.
    """
    deployment = make_deployment(tmp_path)
    world = _sudo_listing_world(
        deployment,
        "    (root) NOPASSWD: /usr/bin/systemd-run, "
        f"/usr/bin/systemctl status {UNIT}\n",
    )

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [sudo_password_required]" in error
    assert "systemctl" in error
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert world.schedule_calls == []


def test_accepts_a_passwordless_grant_for_the_complete_restart_command(tmp_path):
    """An argument-restricted rule counts when it names the exact command we run."""
    deployment = make_deployment(tmp_path)
    world = _sudo_listing_world(
        deployment,
        "    (root) NOPASSWD: /usr/bin/systemd-run\n"
        f"    (root) NOPASSWD: /usr/bin/systemctl restart {UNIT}\n",
    )

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_OK
    assert len(world.schedule_calls) == 1
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.target


def test_refuses_a_complete_grant_that_names_a_different_unit(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    world = _sudo_listing_world(
        deployment,
        "    (root) NOPASSWD: /usr/bin/systemd-run\n"
        "    (root) NOPASSWD: /usr/bin/systemctl restart some-other-unit\n",
    )

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    assert "REFUSED [sudo_password_required]" in capsys.readouterr().err
    assert world.schedule_calls == []


def test_refuses_a_grant_for_a_different_executable_with_the_same_basename(tmp_path, capsys):
    """Sudo matches executable paths; ``/opt/admin/systemctl`` cannot cover the pinned path."""
    deployment = make_deployment(tmp_path)
    world = _sudo_listing_world(
        deployment,
        f"    (root) NOPASSWD: {SYSTEMD_RUN}\n"
        f"    (root) NOPASSWD: /opt/admin/systemctl restart {UNIT}\n",
    )

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [sudo_password_required]" in error
    assert "systemctl" in error
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert world.schedule_calls == []


def test_refuses_a_restart_grant_scoped_to_a_non_root_runas_user(tmp_path, capsys):
    """The worker's ``sudo -n`` runs as root; a ``(backup)`` grant cannot authorize it."""
    deployment = make_deployment(tmp_path)
    world = _sudo_listing_world(
        deployment,
        "    (root) NOPASSWD: /usr/bin/systemd-run\n"
        f"    (backup) NOPASSWD: /usr/bin/systemctl restart {UNIT}\n",
    )

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [sudo_password_required]" in error
    assert "systemctl" in error
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert world.schedule_calls == []


def test_refuses_a_wildcard_exclusion_that_may_cover_the_restart(tmp_path, capsys):
    """A wildcard exclusion may exclude the worker's command, so it fails closed."""
    deployment = make_deployment(tmp_path)
    world = _sudo_listing_world(
        deployment,
        "    (root) NOPASSWD: ALL, !/usr/bin/systemctl restart *\n",
    )

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [sudo_password_required]" in error
    assert "systemctl" in error
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert world.schedule_calls == []


@pytest.mark.parametrize(
    "body",
    [
        f"    (root) NOPASSWD: ALL, PASSWD: /usr/bin/systemctl restart {UNIT}\n",
        "    (root) NOPASSWD: ALL\n"
        f"    (root) PASSWD: /usr/bin/systemctl restart {UNIT}\n",
    ],
)
def test_refuses_a_password_override_after_a_broad_nopasswd_grant(
    tmp_path, capsys, body
):
    """Sudo applies the later matching PASSWD rule, so the worker cannot restart."""
    deployment = make_deployment(tmp_path)
    world = _sudo_listing_world(deployment, body)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [sudo_password_required]" in error
    assert "systemctl" in error
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert world.schedule_calls == []


# ── The successful path and its rollback ─────────────────────────────


def test_run_fast_forwards_gates_and_schedules_the_detached_unit(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    world = FakeWorld(deployment)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_OK
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.target
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    assert len(world.gate_calls) == 1
    gate_argv = world.gate_calls[0]
    assert gate_argv[-2:] == ["--expect-head", deployment.target]
    assert len(world.schedule_calls) == 1
    scheduled = world.schedule_calls[0]
    assert "--on-active=+5s" in scheduled
    assert "--unit=guardian-self-deploy" in scheduled
    assert "execute" in scheduled
    assert scheduled[scheduled.index("--previous") + 1] == deployment.base
    assert scheduled[scheduled.index("--target") + 1] == deployment.target

    document = load_state(deployment)
    record = document["runs"][-1]
    assert record["status"] == "scheduled"
    assert record["gate"]["exit_code"] == 0 and record["gate"]["passed"] is True
    assert record["local_delta"]["bytes"] > 0
    assert pathlib.Path(record["local_delta"]["path"]).is_file()
    assert stat.S_IMODE(pathlib.Path(record["local_delta"]["path"]).stat().st_mode) == 0o600
    assert stat.S_IMODE(state_path(deployment).stat().st_mode) == 0o600
    output = capsys.readouterr().out
    assert "SCHEDULED" in output and "Plan (nothing has changed yet)" in output


def _modes_during_fsync(monkeypatch: pytest.MonkeyPatch, directory: pathlib.Path) -> list:
    """Every mode *directory* holds at each ``os.fsync`` the writer performs.

    ``os.fsync`` runs after the content is written and before the mode is
    tightened, so this observes exactly the window a concurrent user could read.
    """
    seen: list[tuple[str, int]] = []
    real_fsync = os.fsync

    def spy(descriptor):
        for entry in directory.iterdir():
            seen.append((entry.name, stat.S_IMODE(entry.stat().st_mode)))
        return real_fsync(descriptor)

    monkeypatch.setattr(tool.os, "fsync", spy)
    return seen


def _modes_before_chmod(monkeypatch: pytest.MonkeyPatch) -> list:
    """Modes of each path at the moment the tool tightens it."""
    seen: list[tuple[str, int]] = []
    real_chmod = os.chmod

    def spy(path, mode, *args, **kwargs):
        target = pathlib.Path(path)
        try:
            seen.append((target.name, stat.S_IMODE(target.stat().st_mode)))
        except OSError:
            pass
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(tool.os, "chmod", spy)
    return seen


@pytest.mark.parametrize("name", ["local-delta-x.patch", "gate-x.log"])
def test_private_files_never_exist_with_the_umask_mode(tmp_path, monkeypatch, name):
    """Under umask 022 a plain ``open()`` leaves the capture 0644 before the chmod."""
    shared = tmp_path / "shared"
    shared.mkdir()
    seen = _modes_during_fsync(monkeypatch, shared)
    previous = os.umask(0o022)
    try:
        tool._write_private(shared / name, "config: operator secret\n")
    finally:
        os.umask(previous)

    assert seen, "the write never reached fsync"
    assert all(mode == 0o600 for _entry, mode in seen), seen
    assert stat.S_IMODE((shared / name).stat().st_mode) == 0o600


def test_state_file_never_exists_with_the_umask_mode(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    shared.mkdir()
    store = tool.StateStore(shared / "state.json")
    seen = _modes_during_fsync(monkeypatch, shared)
    previous = os.umask(0o022)
    try:
        store.save({"schema": 1, "runs": [{"run_id": "run-1", "status": "planned"}]})
    finally:
        os.umask(previous)

    assert seen and all(mode == 0o600 for _entry, mode in seen), seen
    assert stat.S_IMODE((shared / "state.json").stat().st_mode) == 0o600


def test_the_state_directory_is_created_private_not_tightened_later(tmp_path, monkeypatch):
    state_directory = tmp_path / "fresh" / "self-deploy"
    store = tool.StateStore(state_directory / "state.json")
    seen = _modes_before_chmod(monkeypatch)
    previous = os.umask(0o022)
    try:
        store.ensure_directory()
    finally:
        os.umask(previous)

    assert stat.S_IMODE(state_directory.stat().st_mode) == 0o700
    assert seen and all(mode == 0o700 for _entry, mode in seen), seen


def test_a_red_gate_restores_the_previous_commit_and_the_local_delta(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    world = FakeWorld(deployment, gate_rc=1)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [gate_failed]" in error
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    assert world.schedule_calls == []
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "gate_failed"
    assert record["gate"]["exit_code"] == 1
    assert record["rollback"]["head"] == deployment.base
    assert record["rollback"]["patch_applied"] is True


def test_refuses_an_assume_unchanged_delta_before_capturing(tmp_path, capsys):
    """A hidden tracked edit would be discarded without entering the patch."""
    deployment = make_deployment(tmp_path)
    config = deployment.work / "config" / "global.settings.yaml"
    git(
        deployment.work,
        "update-index",
        "--assume-unchanged",
        "config/global.settings.yaml",
    )
    world = FakeWorld(deployment, gate_rc=1)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [assume_unchanged_tracked]" in error
    assert config.read_text() == CONFIG_DELTA
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert world.schedule_calls == []


def test_a_crlf_delta_is_captured_and_restored_byte_for_byte(tmp_path, capsys):
    """A text-mode diff drops CR from the patch, so applying it loses CRLF."""
    crlf_delta = CONFIG_DELTA.replace("\n", "\r\n")
    deployment = make_deployment(tmp_path, delta_text=crlf_delta)
    config = deployment.work / "config" / "global.settings.yaml"
    expected = crlf_delta.encode("utf-8")
    assert config.read_bytes() == expected
    world = FakeWorld(deployment, gate_rc=1)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    assert config.read_bytes() == expected
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "gate_failed"
    assert record["rollback"]["patch_applied"] is True
    assert b"\r\n" in pathlib.Path(record["local_delta"]["path"]).read_bytes()


def test_a_textconv_driver_cannot_hide_a_comment_only_delta(tmp_path, capsys):
    """A converter that strips comments must not make the rollback lose the edit."""
    comment_delta = CONFIG_BASE + "# operator note\n"
    deployment = make_deployment(tmp_path, delta_text=comment_delta)
    config = deployment.work / "config" / "global.settings.yaml"
    (deployment.work / ".gitattributes").write_text(
        "config/global.settings.yaml diff=strip-comments\n"
    )
    git(
        deployment.work,
        "config",
        "diff.strip-comments.textconv",
        "sed '/^#/d'",
    )
    world = FakeWorld(deployment, gate_rc=1)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    assert config.read_text() == comment_delta
    record = load_state(deployment)["runs"][-1]
    assert record["local_delta"]["bytes"] > 0
    assert record["rollback"]["patch_applied"] is True


def test_a_noprefix_diff_config_cannot_break_delta_restore(tmp_path, capsys):
    """Captured paths need the ``a/``/``b/`` prefixes that ``git apply`` strips."""
    deployment = make_deployment(tmp_path)
    config = deployment.work / "config" / "global.settings.yaml"
    git(deployment.work, "config", "diff.noprefix", "true")
    world = FakeWorld(deployment, gate_rc=1)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    assert config.read_text() == CONFIG_DELTA
    record = load_state(deployment)["runs"][-1]
    assert record["local_delta"]["bytes"] > 0
    assert record["rollback"]["patch_applied"] is True


def test_a_colored_diff_config_cannot_corrupt_the_delta(tmp_path, capsys):
    """ANSI color bytes make the captured patch unappliable to the real tree."""
    deployment = make_deployment(tmp_path)
    config = deployment.work / "config" / "global.settings.yaml"
    git(deployment.work, "config", "color.diff", "always")
    world = FakeWorld(deployment, gate_rc=1)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    assert config.read_text() == CONFIG_DELTA
    record = load_state(deployment)["runs"][-1]
    assert record["local_delta"]["bytes"] > 0
    assert b"\x1b[" not in pathlib.Path(record["local_delta"]["path"]).read_bytes()
    assert record["rollback"]["patch_applied"] is True


@pytest.mark.parametrize("whitespace", ["fix", "error"])
def test_configured_apply_whitespace_cannot_alter_or_reject_the_delta(
    tmp_path, capsys, whitespace
):
    """The captured bytes must be restored exactly, not fixed up by git apply."""
    spaced_delta = CONFIG_BASE + "note: value   \n"
    deployment = make_deployment(tmp_path, delta_text=spaced_delta)
    config = deployment.work / "config" / "global.settings.yaml"
    git(deployment.work, "config", "apply.whitespace", whitespace)
    world = FakeWorld(deployment, gate_rc=1)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    assert config.read_bytes() == spaced_delta.encode()
    record = load_state(deployment)["runs"][-1]
    assert record["rollback"]["patch_applied"] is True


def test_a_gate_failure_does_not_reset_over_an_edit_staged_during_the_gate(tmp_path, capsys):
    """The captured snapshot covers only the unstaged delta, never a later index."""
    deployment = make_deployment(tmp_path)
    config = deployment.work / "config" / "global.settings.yaml"
    newer = CONFIG_DELTA + "# staged while the gate ran\n"

    def stage_edit() -> None:
        config.write_text(newer)
        git(deployment.work, "add", "config/global.settings.yaml")

    world = FakeWorld(deployment, gate_rc=1, after_gate=stage_edit)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [gate_failed]" in error
    assert config.read_text() == newer
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.target
    assert git(deployment.work, "diff", "--cached", "--name-only") == "config/global.settings.yaml"
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "gate_failed"
    assert record["rollback"]["refused"] is True
    assert "index holds staged change" in record["rollback"]["detail"]
    assert world.schedule_calls == []


def test_an_interrupted_gate_restores_the_checkout_and_the_local_delta(tmp_path, capsys):
    """Ctrl-C after the fast-forward left the checkout advanced and nothing scheduled."""
    deployment = make_deployment(tmp_path)

    def interrupt() -> None:
        raise KeyboardInterrupt

    world = FakeWorld(deployment, after_gate=interrupt)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == 130
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    assert world.schedule_calls == []
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "gate_interrupted"
    assert record["rollback"]["head"] == deployment.base
    assert record["rollback"]["patch_applied"] is True


def test_a_gate_log_write_error_restores_the_checkout(tmp_path, monkeypatch, capsys):
    deployment = make_deployment(tmp_path)
    real_write = tool._write_private

    def broken_write(path, text):
        if str(path).endswith(".log"):
            raise OSError("no space left on device")
        return real_write(path, text)

    monkeypatch.setattr(tool, "_write_private", broken_write)
    world = FakeWorld(deployment)

    with pytest.raises(OSError):
        run_main(["run", "--repo", str(deployment.work)], world)

    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    assert world.schedule_calls == []
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "gate_interrupted"
    assert record["rollback"]["head"] == deployment.base


def test_an_interrupted_post_gate_fetch_restores_the_checkout(tmp_path, capsys):
    """Ctrl-C during the re-fetch after the gate must not leave the tree advanced."""
    deployment = make_deployment(tmp_path)

    class InterruptedFetch(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            argv = [str(part) for part in argv]
            if argv[0] == "git" and "fetch" in argv and self.gate_calls:
                raise KeyboardInterrupt
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    world = InterruptedFetch(deployment)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == 130
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    assert world.schedule_calls == []
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "interrupted_before_schedule"
    assert record["rollback"]["head"] == deployment.base
    assert record["rollback"]["patch_applied"] is True


def test_an_interrupted_head_probe_after_the_fast_forward_restores_the_checkout(tmp_path, capsys):
    """Ctrl-C during the HEAD probe right after a successful merge must roll back."""
    deployment = make_deployment(tmp_path)

    class InterruptedHeadProbe(FakeWorld):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.merged = False
            self.interrupted = False

        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            argv = [str(part) for part in argv]
            if argv[0] == "git" and "merge" in argv and "--ff-only" in argv:
                result = super().__call__(argv, cwd=cwd, timeout=timeout, env=env)
                self.merged = self.merged or result.returncode == 0
                return result
            if (
                self.merged
                and not self.interrupted
                and argv[0] == "git"
                and "rev-parse" in argv
                and "HEAD" in argv
            ):
                self.interrupted = True
                raise KeyboardInterrupt
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    world = InterruptedHeadProbe(deployment)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == 130
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    assert world.schedule_calls == []
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "interrupted_before_schedule"
    assert record["rollback"]["head"] == deployment.base
    assert record["rollback"]["patch_applied"] is True
    assert "interrupted during the fast-forward" in capsys.readouterr().out


def test_an_interrupted_state_write_before_submitting_the_unit_restores_the_checkout(
    tmp_path, capsys, monkeypatch
):
    """Nothing is scheduled yet, so an interruption here must restore the tree."""
    deployment = make_deployment(tmp_path)
    real_update = tool.StateStore.update

    def interrupt_at_gated(self, run_id, *, base=None, **changes):
        if changes.get("status") == "gated":
            raise KeyboardInterrupt
        return real_update(self, run_id, base=base, **changes)

    monkeypatch.setattr(tool.StateStore, "update", interrupt_at_gated)
    world = FakeWorld(deployment)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == 130
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    assert world.schedule_calls == []
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "interrupted_before_schedule"
    assert record["rollback"]["head"] == deployment.base


def test_origin_main_moving_during_the_gate_stops_the_schedule(tmp_path, capsys):
    deployment = make_deployment(tmp_path)

    def move_main() -> None:
        advance_origin(deployment.seed, deployment.work)

    world = FakeWorld(deployment, after_gate=move_main)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    assert "REFUSED [origin_main_moved]" in capsys.readouterr().err
    assert world.schedule_calls == []
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "origin_main_moved"
    assert record["origin_main_now"] != deployment.target


def test_schedule_failure_rolls_the_checkout_back_and_never_restarts(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    world = FakeWorld(deployment, schedule_rc=1)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_ERROR
    assert "ERROR: systemd-run refused" in capsys.readouterr().err
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "schedule_failed"
    assert world.restart_calls == []


@pytest.mark.parametrize(
    "removed",
    [
        "scripts/self_deploy.py",
        "scripts/pre_restart_check.py",
        "scripts/verify_post_restart.py",
    ],
)
def test_refuses_a_target_that_lacks_required_tooling(tmp_path, capsys, removed):
    """The fast-forwarded target must contain the worker, gate and verifier."""
    deployment = make_deployment(tmp_path)
    (deployment.seed / removed).unlink()
    commit(deployment.seed, f"remove {removed}")
    git(deployment.seed, "push", "origin", "main")
    git(deployment.work, "fetch", "origin")
    world = FakeWorld(deployment)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [deployment_tooling_missing]" in error
    assert removed in error
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert world.gate_calls == [] and world.schedule_calls == []


def test_a_timed_out_submission_is_uncertain_and_is_not_rolled_back(tmp_path, capsys):
    """systemd may accept the timer before the client times out; never claim otherwise."""
    deployment = make_deployment(tmp_path)

    class AcceptedThenTimedOut(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            parts = [str(part) for part in argv]
            if any(pathlib.Path(part).name == "systemd-run" for part in parts):
                self.schedule_calls.append(parts)
                self.transient_active = "active"
                self.transient_load = "loaded"
                return tool.CommandResult(tuple(parts), 124, "", "timed out after 60s")
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    world = AcceptedThenTimedOut(deployment)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_ERROR
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.target
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    assert world.restart_calls == []
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "schedule_uncertain"
    assert record["scheduled"]["exit_code"] == 124
    assert record["scheduled"]["submission"] == "present"
    assert record.get("rollback") is None
    error = capsys.readouterr().err
    assert "uncertain" in error.lower()
    assert "nothing will restart" not in error


def test_dry_run_is_write_free_and_prints_the_detached_command(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    world = FakeWorld(deployment)

    code = run_main(["run", "--repo", str(deployment.work), "--dry-run"], world)

    assert code == tool.EXIT_OK
    output = capsys.readouterr().out
    assert "DRY RUN" in output
    assert "--on-active=+5s" in output and "execute" in output
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert world.gate_calls == [] and world.schedule_calls == []
    assert not state_path(deployment).exists()
    assert not (deployment.work / "data").exists()


# ── Preflight ─────────────────────────────────────────────────────────


def test_preflight_runs_the_gate_on_the_deployable_tree(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    git(deployment.work, "merge", "--ff-only", deployment.target)
    world = FakeWorld(deployment)

    code = run_main(["preflight", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_OK
    assert len(world.gate_calls) == 1
    assert "preflight: OK" in capsys.readouterr().out


def test_preflight_reports_a_red_gate_without_scheduling(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    git(deployment.work, "merge", "--ff-only", deployment.target)
    world = FakeWorld(deployment, gate_rc=1)

    code = run_main(["preflight", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    assert "gate failed" in capsys.readouterr().out
    assert world.schedule_calls == []


def test_preflight_refuses_to_grade_a_tree_that_is_not_on_main(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    world = FakeWorld(deployment)

    code = run_main(["preflight", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    assert "REFUSED [not_on_origin_main]" in capsys.readouterr().err
    assert world.gate_calls == []


def test_preflight_refuses_a_foreign_tree_before_running_the_gate(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    world = FakeWorld(deployment, deployed_root=elsewhere)

    code = run_main(["preflight", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    assert "REFUSED [not_deployment_tree]" in capsys.readouterr().err
    assert world.gate_calls == []


# ── The detached worker ──────────────────────────────────────────────


def scheduled_execute_argv(deployment: Deployment) -> list[str]:
    world = FakeWorld(deployment)
    assert run_main(["run", "--repo", str(deployment.work)], world) == tool.EXIT_OK
    argv = world.schedule_calls[0]
    return argv[argv.index("execute") :]


def test_worker_deploys_when_the_health_check_passes(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    world = FakeWorld(deployment, restart_rcs=[0], health_rcs=[0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_OK
    assert len(world.restart_calls) == 1
    assert world.restart_calls[0][-1] == UNIT
    assert len(world.health_calls) == 1
    assert world.health_calls[0][-2:] == ["--unit", UNIT]
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "deployed"
    assert record["execution"]["failed_stage"] is None
    assert record["execution"]["first_health"]["ok"] is True
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.target
    assert "deployed:" in capsys.readouterr().out


def _health_poll_runner(codes: list[int], *, target: str):
    """A verifier stub returning *codes* in order, with skip-only JSON for exit 2."""
    pending = list(codes)
    calls: list[list[str]] = []

    def run(argv, *, cwd=None, timeout=None):
        argv = [str(part) for part in argv]
        calls.append(argv)
        code = pending.pop(0) if pending else codes[-1]
        if code == 2:
            checks = [
                {"check": "service_identity", "status": "PASS", "detail": "ok"},
                {
                    "check": "privilege_scope_grace",
                    "status": "SKIP",
                    "detail": "grace window closed at 2026-11-11: the legacy key is "
                    "client-only now (403)",
                },
                {
                    "check": "capture_modes",
                    "status": "SKIP",
                    "detail": "no media file was written since the restart yet",
                },
            ]
            document = {"checks": checks, "deployed_commit": {"sha": target}}
            return tool.CommandResult(tuple(argv), code, json.dumps(document), "")
        if code == 3:
            return tool.CommandResult(tuple(argv), code, "", "refused: not the deployed tree")
        status = "PASS" if code == 0 else "FAIL"
        document = {"checks": [{"check": "service_identity", "status": status}], "deployed_commit": {"sha": target}}
        return tool.CommandResult(tuple(argv), code, json.dumps(document), "")

    return run, calls


def test_health_summary_accepts_exit_two_and_records_cleaned_skip_reasons():
    long_reason = "no media file was written\nsince the restart   " + "x" * 400
    output = json.dumps(
        {
            "checks": [
                {"check": "service_identity", "status": "PASS"},
                {
                    "check": "privilege_scope_grace",
                    "status": "SKIP",
                    "detail": "grace window closed:\n the legacy key is   client-only",
                },
                {"check": "capture_modes", "status": "SKIP", "detail": long_reason},
            ],
            "deployed_commit": {"sha": "abc"},
        }
    )

    summary = tool._health_summary(output, 2)

    assert summary["ok"] is True
    assert summary["passed"] == 1
    assert summary["failed"] == []
    assert [item["name"] for item in summary["skipped"]] == [
        "privilege_scope_grace",
        "capture_modes",
    ]
    assert summary["skipped"][0]["reason"] == "grace window closed: the legacy key is client-only"
    assert len(summary["skipped"][1]["reason"]) == 200
    assert "\n" not in summary["skipped"][1]["reason"]
    assert summary["deployed_commit"] == {"sha": "abc"}
    assert tool._health_summary(output, 1)["ok"] is False
    assert tool._health_summary(output, 3)["ok"] is False


def test_health_summary_rejects_exit_two_without_a_skip_document():
    no_skip = json.dumps({"checks": [{"check": "service_identity", "status": "PASS"}]})
    for output in ("", "not-json", '{"checks": "not-a-list"}', no_skip):
        summary = tool._health_summary(output, 2)
        assert summary["ok"] is False, output


def test_poll_health_rejects_exit_two_with_non_json_stdout(tmp_path):
    deployment = make_deployment(tmp_path)
    spec = tool._execution_spec(
        make_plan(deployment, health_attempts=2, health_interval_s=0)
    )

    def run(argv, *, cwd=None, timeout=None):
        return tool.CommandResult(
            tuple(str(part) for part in argv),
            2,
            "usage: verify_post_restart.py: error: unrecognized arguments\n",
            "",
        )

    result = tool.poll_health(spec, run=run, sleep=lambda seconds: None)

    assert result.ok is False
    assert result.last_exit_code == 2
    assert [attempt["ok"] for attempt in result.attempts] == [False, False]
    assert all("skipped" not in attempt for attempt in result.attempts)


def test_poll_health_rejects_exit_two_whose_document_has_a_fail(tmp_path):
    deployment = make_deployment(tmp_path)
    spec = tool._execution_spec(
        make_plan(deployment, health_attempts=2, health_interval_s=0)
    )
    output = json.dumps(
        {
            "checks": [
                {"check": "service_identity", "status": "PASS", "detail": "ok"},
                {
                    "check": "privilege_scope_grace",
                    "status": "SKIP",
                    "detail": "grace window closed",
                },
                {"check": "capture_modes", "status": "FAIL", "detail": "wrong mode"},
            ]
        }
    )

    def run(argv, *, cwd=None, timeout=None):
        return tool.CommandResult(tuple(str(part) for part in argv), 2, output, "")

    result = tool.poll_health(spec, run=run, sleep=lambda seconds: None)

    assert result.ok is False
    assert result.last_exit_code == 2
    last = result.last()
    assert last["ok"] is False
    assert last["failed"] == ["capture_modes"]
    assert [item["name"] for item in last["skipped"]] == ["privilege_scope_grace"]
    assert tool._health_summary(output, 2)["ok"] is False


def test_poll_health_treats_a_skip_only_exit_two_as_healthy(tmp_path):
    deployment = make_deployment(tmp_path)
    spec = tool._execution_spec(
        make_plan(deployment, health_attempts=3, health_interval_s=0)
    )
    run, calls = _health_poll_runner([2, 2, 2], target=deployment.target)

    result = tool.poll_health(spec, run=run, sleep=lambda seconds: None)

    assert result.ok is True
    assert result.last_exit_code == tool.VERIFIER_SKIP
    assert [attempt["exit_code"] for attempt in result.attempts] == [2, 2, 2]
    assert all(attempt["ok"] is True for attempt in result.attempts)
    assert [item["name"] for item in result.last()["skipped"]] == [
        "privilege_scope_grace",
        "capture_modes",
    ]
    assert len(calls) == 3


@pytest.mark.parametrize("verdict", [1, 3])
def test_poll_health_keeps_exit_one_and_three_failing(tmp_path, verdict):
    deployment = make_deployment(tmp_path)
    spec = tool._execution_spec(
        make_plan(deployment, health_attempts=2, health_interval_s=0)
    )
    run, _calls = _health_poll_runner([verdict, verdict], target=deployment.target)

    result = tool.poll_health(spec, run=run, sleep=lambda seconds: None)

    assert result.ok is False
    assert result.last_exit_code == verdict
    assert [attempt["exit_code"] for attempt in result.attempts] == [verdict, verdict]


@pytest.mark.parametrize(
    ("codes", "expected_ok"),
    (
        ([2, 1], False),
        ([1, 2], True),
        ([2, 1, 2], True),
        ([2, 3], False),
    ),
)
def test_poll_health_final_attempt_decides_after_earlier_verdicts(
    tmp_path, codes, expected_ok
):
    deployment = make_deployment(tmp_path)
    spec = tool._execution_spec(
        make_plan(deployment, health_attempts=len(codes), health_interval_s=0)
    )
    run, _calls = _health_poll_runner(list(codes), target=deployment.target)

    result = tool.poll_health(spec, run=run, sleep=lambda seconds: None)

    assert result.ok is expected_ok
    assert [attempt["exit_code"] for attempt in result.attempts] == list(codes)


@pytest.mark.parametrize("codes", ([3], [2, 3]))
def test_poll_health_fails_when_the_final_attempt_is_a_refusal(tmp_path, codes):
    deployment = make_deployment(tmp_path)
    spec = tool._execution_spec(
        make_plan(deployment, health_attempts=len(codes), health_interval_s=0)
    )
    run, _calls = _health_poll_runner(list(codes), target=deployment.target)

    result = tool.poll_health(spec, run=run, sleep=lambda seconds: None)

    assert result.ok is False
    assert result.last_exit_code == 3
    assert [attempt["exit_code"] for attempt in result.attempts] == list(codes)


def test_poll_health_final_malformed_exit_two_after_a_valid_skip_is_unhealthy(tmp_path):
    deployment = make_deployment(tmp_path)
    spec = tool._execution_spec(
        make_plan(deployment, health_attempts=2, health_interval_s=0)
    )
    skip_document = json.dumps(
        {
            "checks": [
                {
                    "check": "privilege_scope_grace",
                    "status": "SKIP",
                    "detail": "grace window closed",
                }
            ]
        }
    )
    calls = {"count": 0}

    def run(argv, *, cwd=None, timeout=None):
        calls["count"] += 1
        stdout = skip_document if calls["count"] == 1 else "usage: error: bad argument\n"
        return tool.CommandResult(tuple(str(part) for part in argv), 2, stdout, "")

    result = tool.poll_health(spec, run=run, sleep=lambda seconds: None)

    assert result.ok is False
    assert result.last_exit_code == 2
    assert [attempt["ok"] for attempt in result.attempts] == [True, False]


def test_worker_deploys_when_a_transient_fail_is_followed_by_skip_only_passes(
    tmp_path, capsys
):
    """Issue #245: a fresh restart's transient FAIL then exit 2 skips is healthy."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    execute_argv = execute_argv + ["--health-attempts", "3", "--health-interval", "0"]
    world = FakeWorld(deployment, restart_rcs=[0], health_rcs=[1, 2, 2])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_OK
    assert len(world.restart_calls) == 1
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "deployed"
    health = record["execution"]["first_health"]
    assert health["ok"] is True
    assert health["last_exit_code"] == 2
    assert [attempt["exit_code"] for attempt in health["attempts"]] == [1, 2, 2]
    skipped = health["attempts"][-1]["skipped"]
    assert [item["name"] for item in skipped] == ["privilege_scope_grace", "capture_modes"]
    assert "client-only" in skipped[0]["reason"]
    output = capsys.readouterr().out
    assert "deployed:" in output
    assert "health accepted 2 skipped check(s)" in output
    assert "privilege_scope_grace" in output

    assert run_main(["status", "--repo", str(deployment.work)], FakeWorld(deployment)) == tool.EXIT_OK
    status_output = capsys.readouterr().out
    assert "skipped privilege_scope_grace:" in status_output
    assert "client-only" in status_output


@pytest.mark.parametrize("mode", ["edit", "commit"])
def test_worker_does_not_record_deployed_after_a_successful_probe_changed_code(
    tmp_path, capsys, mode
):
    """The post-probe checkout must still be the gated tree."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    app = deployment.work / "app" / "main.py"

    class ChangeDuringHealth(FakeWorld):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.changed = False

        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            parts = [str(part) for part in argv]
            if (
                not self.changed
                and any(part.endswith("verify_post_restart.py") for part in parts[:2])
            ):
                self.changed = True
                app.write_text("VALUE = 999\n")
                if mode == "commit":
                    git(deployment.work, "add", "app/main.py")
                    git(deployment.work, "commit", "-m", "operator commit during health")
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    world = ChangeDuringHealth(deployment, health_rcs=[0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_ERROR
    assert len(world.restart_calls) == 1
    assert app.read_text() == "VALUE = 999\n"
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "deployment_unverified"
    assert record["execution"]["first_health"]["ok"] is True
    assert record["execution"]["rollback"] is None
    if mode == "edit":
        assert git(deployment.work, "rev-parse", "HEAD") == deployment.target
        assert record["execution"]["failed_stage"] == "post_health_dirty_deployment_code"
    else:
        assert git(deployment.work, "rev-parse", "HEAD") != deployment.target
        assert record["execution"]["failed_stage"] == "post_health_head_changed"
    assert f"deployed: {UNIT} restarted" not in capsys.readouterr().out


def test_worker_refuses_hidden_deployment_code_before_restart(tmp_path, capsys):
    """An assume-unchanged edit after scheduling must not be restarted."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    app = deployment.work / "app" / "main.py"
    git(deployment.work, "update-index", "--assume-unchanged", "app/main.py")
    app.write_text("VALUE = 999\n")
    world = FakeWorld(deployment, health_rcs=[0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_REFUSED
    assert world.restart_calls == []
    assert app.read_text() == "VALUE = 999\n"
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.target
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "failed_before_restart"
    assert record["execution"]["failed_stage"] == "hidden_index"
    assert "app/main.py" in record["execution"]["paths"]


def test_worker_refuses_combined_hidden_flags_before_restart(tmp_path, capsys):
    """skip-worktree plus assume-unchanged is reported by ls-files as lowercase s."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    app = deployment.work / "app" / "main.py"
    git(deployment.work, "update-index", "--skip-worktree", "app/main.py")
    git(deployment.work, "update-index", "--assume-unchanged", "app/main.py")
    assert git(deployment.work, "ls-files", "-v", "app/main.py").startswith("s ")
    app.write_text("VALUE = 999\n")
    world = FakeWorld(deployment, health_rcs=[0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_REFUSED
    assert world.restart_calls == []
    assert app.read_text() == "VALUE = 999\n"
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "failed_before_restart"
    assert record["execution"]["failed_stage"] == "hidden_index"
    assert "app/main.py" in record["execution"]["paths"]


def test_worker_does_not_rollback_while_a_timed_out_restart_job_is_pending(
    tmp_path, monkeypatch, capsys
):
    """A killed systemctl client does not cancel systemd's restart job."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)

    class PendingRestart(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            parts = [str(part) for part in argv]
            if parts[:2] == ["systemctl", "list-jobs"]:
                return tool.CommandResult(
                    tuple(parts), 0, f"123 {UNIT}.service restart running\n", ""
                )
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    monkeypatch.setattr(tool, "RESTART_SETTLE_TIMEOUT_S", 0.15)
    monkeypatch.setattr(tool, "RESTART_SETTLE_INTERVAL_S", 0.02)
    world = PendingRestart(deployment, restart_rcs=[124])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_ERROR
    assert len(world.restart_calls) == 1
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.target
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "restart_uncertain"
    assert record["execution"]["failed_stage"] == "restart_timed_out"
    assert record["execution"]["rollback"] is None
    assert "no rollback was attempted" in capsys.readouterr().out


def test_worker_reconciles_a_non_timeout_restart_error_before_recovery(
    tmp_path, monkeypatch, capsys
):
    """A lost bus connection can fail nonzero after systemd accepted the job."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)

    class PendingAfterBusError(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            parts = [str(part) for part in argv]
            if parts[:2] == ["systemctl", "list-jobs"]:
                return tool.CommandResult(
                    tuple(parts), 0, f"123 {UNIT}.service restart running\n", ""
                )
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    monkeypatch.setattr(tool, "RESTART_SETTLE_TIMEOUT_S", 0.15)
    monkeypatch.setattr(tool, "RESTART_SETTLE_INTERVAL_S", 0.02)
    world = PendingAfterBusError(deployment, restart_rcs=[1, 0], health_rcs=[0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_ERROR
    assert len(world.restart_calls) == 1
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.target
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "restart_uncertain"
    assert record["execution"]["failed_stage"] == "restart_failed"
    assert record["execution"]["rollback"] is None
    assert "no rollback was attempted" in capsys.readouterr().out


def test_worker_resolves_a_unit_alias_before_matching_pending_jobs(
    tmp_path, monkeypatch, capsys
):
    """list-jobs reports the canonical unit, not the alias passed to --unit."""
    deployment = make_deployment(tmp_path)
    alias = "guardian-llmprovider-gateway-alias"
    canonical = f"{UNIT}.service"
    execute_argv = scheduled_execute_argv(deployment) + ["--unit", alias]

    class AliasRestart(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            parts = [str(part) for part in argv]
            if parts[:3] == ["systemctl", "show", "-p"]:
                prop = parts[parts.index("-p") + 1]
                if prop == "Id" and parts[-1] == alias:
                    return tool.CommandResult(tuple(parts), 0, canonical, "")
            if parts[:2] == ["systemctl", "list-jobs"]:
                return tool.CommandResult(
                    tuple(parts), 0, f"123 {canonical} restart running\n", ""
                )
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    monkeypatch.setattr(tool, "RESTART_SETTLE_TIMEOUT_S", 0.15)
    monkeypatch.setattr(tool, "RESTART_SETTLE_INTERVAL_S", 0.02)
    world = AliasRestart(deployment, restart_rcs=[124, 0], health_rcs=[0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_ERROR
    assert len(world.restart_calls) == 1
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.target
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "restart_uncertain"
    assert record["execution"]["rollback"] is None
    assert "no rollback was attempted" in capsys.readouterr().out


def test_worker_refuses_recovery_when_the_unit_id_cannot_be_resolved(
    tmp_path, monkeypatch, capsys
):
    """An unreadable canonical Id leaves the outstanding job unidentifiable."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)

    class UnresolvableAlias(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            parts = [str(part) for part in argv]
            if parts[:3] == ["systemctl", "show", "-p"]:
                return tool.CommandResult(
                    tuple(parts), 1, "", "unit id lookup failed"
                )
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    monkeypatch.setattr(tool, "RESTART_SETTLE_TIMEOUT_S", 0.15)
    monkeypatch.setattr(tool, "RESTART_SETTLE_INTERVAL_S", 0.02)
    world = UnresolvableAlias(deployment, restart_rcs=[124, 0], health_rcs=[0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_ERROR
    assert len(world.restart_calls) == 1
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.target
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "restart_uncertain"
    assert record["execution"]["rollback"] is None
    assert "no rollback was attempted" in capsys.readouterr().out


def test_worker_waits_for_a_timed_out_restart_job_before_rolling_back(
    tmp_path, monkeypatch, capsys
):
    """Once the job is gone recovery may proceed; it must not race startup."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)

    class SettlingRestart(FakeWorld):
        job_queries = 0

        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            parts = [str(part) for part in argv]
            if parts[:2] == ["systemctl", "list-jobs"]:
                type(self).job_queries += 1
                if type(self).job_queries == 1:
                    return tool.CommandResult(
                        tuple(parts), 0, f"123 {UNIT}.service restart running\n", ""
                    )
                return tool.CommandResult(tuple(parts), 0, "", "")
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    monkeypatch.setattr(tool, "RESTART_SETTLE_TIMEOUT_S", 0.5)
    monkeypatch.setattr(tool, "RESTART_SETTLE_INTERVAL_S", 0.02)
    world = SettlingRestart(deployment, restart_rcs=[124, 0], health_rcs=[0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_REFUSED
    assert len(world.restart_calls) == 2
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "rolled_back"
    assert record["execution"]["restart_job"]["observations"]
    assert len(record["execution"]["restart_job"]["observations"]) >= 2
    assert "rolled_back" in capsys.readouterr().out


def test_worker_waits_for_the_scheduling_lock_instead_of_exiting_pending(tmp_path, capsys):
    """With ``--delay 1`` the timer can fire before ``run`` released the lock."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    lock_path = state_path(deployment).with_name("state.json.lock")
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    timer = threading.Timer(0.5, lambda: fcntl.flock(descriptor, fcntl.LOCK_UN))
    timer.start()
    try:
        world = FakeWorld(deployment, health_rcs=[0])
        code = run_main(execute_argv, world)
    finally:
        timer.cancel()
        timer.join()
        os.close(descriptor)

    assert code == tool.EXIT_OK
    assert len(world.restart_calls) == 1
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "deployed"


def test_a_second_state_file_cannot_mutate_the_same_checkout(tmp_path, capsys):
    """The repository lock arbitrates runs even when --state-file differs."""
    deployment = make_deployment(tmp_path)
    other_state = tmp_path / "other" / "state.json"
    lock_path = deployment.work / "data" / ".self-deploy-checkout.lock"
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        world = FakeWorld(deployment)
        code = run_main(
            [
                "run",
                "--repo",
                str(deployment.work),
                "--state-file",
                str(other_state),
            ],
            world,
        )
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)

    assert code == tool.EXIT_PENDING
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert world.gate_calls == [] and world.schedule_calls == []


def test_worker_waits_for_the_repository_checkout_lock(tmp_path, capsys):
    """The worker must serialize against run through the repository lock too."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    lock_path = deployment.work / "data" / ".self-deploy-checkout.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    released = threading.Event()

    class ObservingWorld(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            parts = [str(part) for part in argv]
            if "restart" in parts and any(
                pathlib.Path(part).name == "systemctl" for part in parts
            ):
                self.restart_after_release = released.is_set()
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    def release() -> None:
        released.set()
        fcntl.flock(descriptor, fcntl.LOCK_UN)

    timer = threading.Timer(0.5, release)
    timer.start()
    world = ObservingWorld(deployment, health_rcs=[0])
    world.restart_after_release = False
    try:
        code = run_main(execute_argv, world)
    finally:
        timer.cancel()
        timer.join()
        os.close(descriptor)

    assert code == tool.EXIT_OK
    assert world.restart_after_release is True
    assert len(world.restart_calls) == 1


def test_worker_lock_wait_outlasts_the_scheduler_holding_the_lock():
    """``run`` holds the lock across submission and ambiguous reconciliation.

    A wait shorter than either bound recreates the race the bounded wait closes.
    """
    assert tool.EXECUTE_LOCK_WAIT_S >= (
        tool.SCHEDULE_TIMEOUT_S + 4 * tool.SYSTEMCTL_TIMEOUT_S
    )


def test_worker_lock_wait_survives_a_slow_reconciliation(tmp_path, monkeypatch):
    """A submitted timer plus four slow probes must not outlast the worker's wait."""
    store = tool.StateStore(tmp_path / "state.json")
    clock = {"now": 0.0}
    held_until = tool.SCHEDULE_TIMEOUT_S + 4 * tool.SYSTEMCTL_TIMEOUT_S - 5.0

    def fake_monotonic() -> float:
        return clock["now"]

    def fake_sleep(seconds: float) -> None:
        clock["now"] += seconds

    def fake_flock(_descriptor: int, _operation: int) -> None:
        if clock["now"] < held_until:
            raise BlockingIOError

    monkeypatch.setattr(tool.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(tool.time, "sleep", fake_sleep)
    monkeypatch.setattr(tool.fcntl, "flock", fake_flock)

    with store.locked(wait_s=tool.EXECUTE_LOCK_WAIT_S):
        assert clock["now"] >= held_until


def test_worker_rolls_back_the_commit_and_the_local_delta_when_health_fails(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    # The scheduled argv carries the default 6 attempts; the last occurrence wins.
    execute_argv = execute_argv + ["--health-attempts", "2", "--health-interval", "0"]
    world = FakeWorld(deployment, restart_rcs=[0, 0], health_rcs=[1, 1, 0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_REFUSED
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    assert len(world.restart_calls) == 2
    assert len(world.health_calls) == 3
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "rolled_back"
    assert record["execution"]["failed_stage"] == "health_failed"
    assert record["execution"]["rollback"]["head"] == deployment.base
    assert record["execution"]["rollback"]["patch_applied"] is True
    assert record["execution"]["rollback_health"]["ok"] is True
    assert "rolled_back" in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["edit", "commit"])
def test_worker_does_not_record_rolled_back_when_recovery_health_changes_code(
    tmp_path, capsys, mode
):
    """A change during the recovery probe invalidates the restored snapshot."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    execute_argv = execute_argv + ["--health-attempts", "1", "--health-interval", "0"]
    app = deployment.work / "app" / "main.py"

    class ChangeDuringRecoveryHealth(FakeWorld):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.health_count = 0

        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            parts = [str(part) for part in argv]
            if any(part.endswith("verify_post_restart.py") for part in parts[:2]):
                self.health_count += 1
                if self.health_count == 2:
                    app.write_text("VALUE = 999\n")
                    if mode == "commit":
                        git(deployment.work, "add", "app/main.py")
                        git(
                            deployment.work,
                            "commit",
                            "-m",
                            "operator commit during recovery health",
                        )
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    world = ChangeDuringRecoveryHealth(
        deployment, restart_rcs=[0, 0], health_rcs=[1, 0]
    )

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_ERROR
    assert len(world.restart_calls) == 2
    assert app.read_text() == "VALUE = 999\n"
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "rollback_failed"
    assert record["execution"]["rollback"]["head"] == deployment.base
    assert "recovery_recheck" in record["execution"]
    if mode == "edit":
        assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
        assert (
            record["execution"]["recovery_state"]["paths"] == ["app/main.py"]
        )
    else:
        assert git(deployment.work, "rev-parse", "HEAD") != deployment.base
        assert record["execution"]["recovery_state"]["head"] != deployment.base
    assert "rolled_back" not in capsys.readouterr().out


def test_worker_refuses_to_restart_a_tree_that_is_not_on_the_gated_commit(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    git(deployment.work, "reset", "--hard", deployment.base)
    world = FakeWorld(deployment, restart_rcs=[0], health_rcs=[0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_REFUSED
    assert world.restart_calls == [] and world.health_calls == []
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "failed_before_restart"
    assert record["execution"]["failed_stage"] == "head_check"
    assert "refusing to restart" in capsys.readouterr().out


def test_worker_refuses_to_restart_code_changed_after_the_gate(tmp_path, capsys):
    """The gate graded the tree, but the timer fires later: recheck right before restart."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    (deployment.work / "app" / "main.py").write_text("VALUE = 2\n")
    world = FakeWorld(deployment, restart_rcs=[0], health_rcs=[0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_REFUSED
    assert world.restart_calls == [] and world.health_calls == []
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "failed_before_restart"
    assert record["execution"]["failed_stage"] == "dirty_deployment_code"
    assert "app/main.py" in capsys.readouterr().out


def test_worker_refuses_to_restart_when_the_tree_cannot_be_inspected(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)

    class Uninspectable(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            argv = [str(part) for part in argv]
            if "status" in argv and "--porcelain" in argv:
                return tool.CommandResult(tuple(argv), 128, "", "fatal: index file unreadable")
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    world = Uninspectable(deployment, restart_rcs=[0], health_rcs=[0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_REFUSED
    assert world.restart_calls == [] and world.health_calls == []
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "failed_before_restart"
    assert record["execution"]["failed_stage"] == "cleanliness_unverifiable"
    assert "cannot inspect" in capsys.readouterr().out


def test_worker_refuses_to_restart_when_the_gate_path_list_cannot_be_loaded(
    tmp_path, capsys, monkeypatch
):
    """An unloadable gate module must be a recorded refusal, not a crash before restart."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)

    def broken_paths(repo):
        raise RuntimeError("the gate module cannot be loaded")

    monkeypatch.setattr(tool, "deployment_code_paths", broken_paths)
    world = FakeWorld(deployment, restart_rcs=[0], health_rcs=[0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_REFUSED
    assert world.restart_calls == [] and world.health_calls == []
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "failed_before_restart"
    assert record["execution"]["failed_stage"] == "cleanliness_unverifiable"


def test_worker_records_a_failed_rollback_when_the_previous_commit_does_not_heal(
    tmp_path, capsys
):
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    execute_argv = execute_argv + ["--health-attempts", "1", "--health-interval", "0"]
    world = FakeWorld(deployment, restart_rcs=[0, 1], health_rcs=[1, 1])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_ERROR
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "rollback_failed"
    assert record["execution"]["rollback"]["head"] == deployment.base
    assert record["execution"]["rollback_restart"]["returncode"] == 1
    assert "rollback_failed" in capsys.readouterr().out


def test_worker_does_not_restart_after_a_failed_reset(tmp_path, capsys):
    """A partial reset must not be restarted into production."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    execute_argv = execute_argv + ["--health-attempts", "1", "--health-interval", "0"]

    class ResetFails(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            parts = [str(part) for part in argv]
            if "reset" in parts and "--hard" in parts:
                return tool.CommandResult(tuple(parts), 1, "", "simulated reset failure")
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    world = ResetFails(deployment, restart_rcs=[0, 0], health_rcs=[1, 1, 0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_ERROR
    assert len(world.restart_calls) == 1
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "rollback_failed"
    rollback = record["execution"]["rollback"]
    assert rollback["reset_code"] == 1
    assert rollback["head_matches_previous"] is False
    assert record["execution"]["rollback_restart"] is None
    assert record["execution"]["rollback_health"] is None
    assert "not restarting" in capsys.readouterr().out


def test_worker_does_not_restart_after_a_failed_patch_application(tmp_path, capsys):
    """A successful reset without the operator's delta is still unsafe to restart."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    execute_argv = execute_argv + ["--health-attempts", "1", "--health-interval", "0"]

    class ApplyFails(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            parts = [str(part) for part in argv]
            if "apply" in parts and "--binary" in parts:
                return tool.CommandResult(tuple(parts), 1, "", "simulated apply failure")
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    world = ApplyFails(deployment, restart_rcs=[0, 0], health_rcs=[1, 1, 0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_ERROR
    assert len(world.restart_calls) == 1
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "rollback_failed"
    rollback = record["execution"]["rollback"]
    assert rollback["reset_code"] == 0
    assert rollback["head_matches_previous"] is True
    assert rollback["patch_applied"] is False
    assert record["execution"]["rollback_restart"] is None
    assert record["execution"]["rollback_health"] is None
    assert "not restarting" in capsys.readouterr().out


def test_worker_refuses_to_reset_over_an_assume_unchanged_delta(tmp_path, capsys):
    """A hidden tracked edit is not in the snapshot, so reset must be refused."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    execute_argv = execute_argv + ["--health-attempts", "1", "--health-interval", "0"]
    config = deployment.work / "config" / "global.settings.yaml"

    class HideAfterRestart(FakeWorld):
        hidden = False

        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            parts = [str(part) for part in argv]
            result = super().__call__(argv, cwd=cwd, timeout=timeout, env=env)
            if (
                not self.hidden
                and "restart" in parts
                and any(pathlib.Path(part).name == "systemctl" for part in parts)
            ):
                self.hidden = True
                git(
                    deployment.work,
                    "update-index",
                    "--assume-unchanged",
                    "config/global.settings.yaml",
                )
            return result

    world = HideAfterRestart(deployment, health_rcs=[1])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_ERROR
    assert config.read_text() == CONFIG_DELTA
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.target
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "rollback_failed"
    rollback = record["execution"]["rollback"]
    assert rollback["refused"] is True
    assert "assume-unchanged" in rollback["detail"]
    assert record["execution"]["rollback_restart"] is None
    assert len(world.restart_calls) == 1


def test_worker_does_not_report_an_incomplete_rollback_as_success(tmp_path, capsys):
    """A corrupted capture must not make the rollback destroy the intact delta."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    execute_argv = execute_argv + ["--health-attempts", "2", "--health-interval", "0"]
    patch_path = pathlib.Path(load_state(deployment)["runs"][-1]["local_delta"]["path"])
    assert patch_path.is_file()
    patch_path.write_text("this is not a git patch\n")  # e.g. a corrupted capture
    world = FakeWorld(deployment, restart_rcs=[0, 0], health_rcs=[1, 1, 0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_ERROR
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.target
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "rollback_failed"
    rollback = record["execution"]["rollback"]
    assert rollback["refused"] is True
    assert rollback["patch_applied"] is None
    assert "captured local delta" in rollback["detail"]
    assert record["execution"]["rollback_restart"] is None
    assert record["execution"]["rollback_health"] is None
    assert len(world.restart_calls) == 1
    output = capsys.readouterr().out
    assert "rollback_failed" in output
    assert "delta restored: False" in output


@pytest.mark.parametrize("damage", ["delete", "truncate"])
def test_worker_does_not_treat_a_lost_capture_as_nothing_to_restore(tmp_path, capsys, damage):
    """A deleted or emptied patch must not read as "no delta was required"."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    execute_argv = execute_argv + ["--health-attempts", "2", "--health-interval", "0"]
    recorded = load_state(deployment)["runs"][-1]["local_delta"]
    patch_path = pathlib.Path(recorded["path"])
    assert recorded["bytes"] > 0 and patch_path.is_file()
    if damage == "delete":
        patch_path.unlink()
    else:
        patch_path.write_text("")
    world = FakeWorld(deployment, restart_rcs=[0, 0], health_rcs=[1, 1, 0])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_ERROR
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.target
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "rollback_failed"
    rollback = record["execution"]["rollback"]
    assert rollback["refused"] is True
    assert rollback["patch_applied"] is None
    assert "captured local delta" in rollback["detail"]
    assert record["execution"]["delta_restored"] is False
    assert record["execution"]["rollback_restart"] is None
    assert record["execution"]["rollback_health"] is None
    assert len(world.restart_calls) == 1
    output = capsys.readouterr().out
    assert "rollback_failed" in output
    assert "delta restored: False" in output


def test_worker_refuses_to_reset_when_the_captured_patch_was_replaced(tmp_path, capsys):
    """A different valid patch must not be applied over the intact working delta."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    execute_argv = execute_argv + ["--health-attempts", "1", "--health-interval", "0"]
    recorded = load_state(deployment)["runs"][-1]["local_delta"]
    patch_path = pathlib.Path(recorded["path"])
    config = deployment.work / "config" / "global.settings.yaml"
    original = config.read_bytes()

    config.write_text(CONFIG_BASE.replace("max_concurrent: 1", "max_concurrent: 3"))
    diff = subprocess.run(
        ["git", "-C", str(deployment.work), "diff", "--binary", "HEAD"],
        capture_output=True,
        env=_GIT_ENV,
        check=False,
    )
    assert diff.returncode == 0, diff.stderr
    replacement = diff.stdout
    config.write_bytes(original)
    assert config.read_bytes() == original
    assert len(replacement) == recorded["bytes"]
    assert replacement != patch_path.read_bytes()
    patch_path.write_bytes(replacement)
    world = FakeWorld(deployment, health_rcs=[1])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_ERROR
    assert config.read_bytes() == original
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.target
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "rollback_failed"
    rollback = record["execution"]["rollback"]
    assert rollback["refused"] is True
    assert "changed after capture" in rollback["detail"]
    assert rollback["patch_applied"] is None
    assert record["execution"]["rollback_restart"] is None
    assert record["execution"]["rollback_health"] is None
    assert len(world.restart_calls) == 1
    assert "rollback refused" in capsys.readouterr().out


def test_worker_refuses_to_discard_edits_made_after_the_delta_capture(tmp_path, capsys):
    """An edit during the health retries is not in the captured patch.

    ``git reset --hard`` would replace it with the older snapshot, so the
    rollback must refuse the destructive recovery and leave the newer contents
    in place.
    """
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    execute_argv = execute_argv + ["--health-attempts", "1", "--health-interval", "0"]
    config = deployment.work / "config" / "global.settings.yaml"
    newer = CONFIG_DELTA + "# newer operator edit during the health retries\n"

    class OperatorEdit(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            argv = [str(part) for part in argv]
            if (
                any(part.endswith("verify_post_restart.py") for part in argv)
                and config.read_text() == CONFIG_DELTA
            ):
                config.write_text(newer)
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    world = OperatorEdit(deployment, health_rcs=[1])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_ERROR
    assert config.read_text() == newer
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.target
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "rollback_failed"
    rollback = record["execution"]["rollback"]
    assert rollback["refused"] is True
    assert "tracked delta changed after capture" in rollback["detail"]
    assert record["execution"]["delta_restored"] is False
    assert len(world.restart_calls) == 1
    assert "rollback refused" in capsys.readouterr().out


def test_worker_refuses_to_reset_over_a_commit_made_during_the_health_retries(tmp_path, capsys):
    """A new HEAD is not the captured deployment state, even when the delta matches."""
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    execute_argv = execute_argv + ["--health-attempts", "1", "--health-interval", "0"]
    moved: dict[str, str] = {}

    class OperatorCommit(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            argv = [str(part) for part in argv]
            if any(part.endswith("verify_post_restart.py") for part in argv) and not moved:
                git(deployment.work, "commit", "--allow-empty", "-m", "operator commit")
                moved["head"] = git(deployment.work, "rev-parse", "HEAD")
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    world = OperatorCommit(deployment, health_rcs=[1])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_ERROR
    assert moved["head"] != deployment.target
    assert git(deployment.work, "rev-parse", "HEAD") == moved["head"]
    assert (deployment.work / "config" / "global.settings.yaml").read_text() == CONFIG_DELTA
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "rollback_failed"
    assert record["execution"]["rollback"]["refused"] is True
    assert "neither the previous commit" in record["execution"]["rollback"]["detail"]
    assert len(world.restart_calls) == 1


@pytest.mark.parametrize("shape", ["file", "directory", "ignored-file"])
def test_worker_refuses_to_overwrite_a_target_deleted_path_recreated_during_health(
    tmp_path, capsys, shape
):
    """Restoring the previous tree would overwrite the recreated untracked content."""
    deployment = make_deployment(tmp_path)
    readme = deployment.work / "README.md"
    if shape == "ignored-file":
        gitignore = deployment.seed / ".gitignore"
        gitignore.write_text(gitignore.read_text() + "README.md\n")
    (deployment.seed / "README.md").unlink()
    commit(deployment.seed, "delete README.md")
    git(deployment.seed, "push", "origin", "main")
    git(deployment.work, "fetch", "origin")
    deployment.target = git(deployment.work, "rev-parse", "origin/main")
    execute_argv = scheduled_execute_argv(deployment)
    execute_argv = execute_argv + ["--health-attempts", "1", "--health-interval", "0"]
    assert not readme.exists()
    newer = "# operator recreation during the health retries\n"
    recreated = readme / "notes.txt" if shape == "directory" else readme

    def recreate() -> None:
        if readme.exists():
            return
        if shape == "directory":
            readme.mkdir()
            (readme / "notes.txt").write_text(newer)
        else:
            readme.write_text(newer)

    class RecreateAfterTargetDeletion(FakeWorld):
        def __call__(self, argv, *, cwd=None, timeout=None, env=None):
            argv = [str(part) for part in argv]
            if any(part.endswith("verify_post_restart.py") for part in argv):
                recreate()
            return super().__call__(argv, cwd=cwd, timeout=timeout, env=env)

    world = RecreateAfterTargetDeletion(deployment, health_rcs=[1])

    code = run_main(execute_argv, world)

    assert code == tool.EXIT_ERROR
    assert recreated.read_text() == newer
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.target
    record = load_state(deployment)["runs"][-1]
    assert record["status"] == "rollback_failed"
    rollback = record["execution"]["rollback"]
    assert rollback["refused"] is True
    assert "untracked or ignored" in rollback["detail"]
    assert "README.md" in rollback["detail"]
    assert record["execution"]["delta_restored"] is False
    assert len(world.restart_calls) == 1


# ── Status ───────────────────────────────────────────────────────────


def test_status_reports_the_planned_run_and_its_unrecorded_outcome(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    world = FakeWorld(deployment)
    assert run_main(["run", "--repo", str(deployment.work)], world) == tool.EXIT_OK
    capsys.readouterr()

    code = run_main(["status", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_OK
    output = capsys.readouterr().out
    assert "scheduled" in output
    assert "outcome not recorded" in output
    assert deployment.target[:12] in output


def test_status_json_is_machine_readable_and_records_the_execution(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    execute_argv = scheduled_execute_argv(deployment)
    assert run_main(execute_argv, FakeWorld(deployment, health_rcs=[0])) == tool.EXIT_OK
    capsys.readouterr()

    code = run_main(["status", "--repo", str(deployment.work), "--json"], FakeWorld(deployment))

    assert code == tool.EXIT_OK
    document = json.loads(capsys.readouterr().out)
    record = document["runs"][-1]
    assert record["status"] == "deployed"
    assert record["target_commit"] == deployment.target
    assert record["execution"]["first_health"]["ok"] is True


def test_status_without_state_is_not_an_error(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    code = run_main(["status", "--repo", str(deployment.work)], FakeWorld(deployment))
    assert code == tool.EXIT_OK
    assert "no deploy has been planned" in capsys.readouterr().out


def test_status_history_zero_prints_no_older_runs(tmp_path, capsys):
    deployment = make_deployment(tmp_path)
    store = tool.StateStore(state_path(deployment))
    for index in range(4):
        store.append({"run_id": f"run-{index}", "status": "planned"})

    code = run_main(
        ["status", "--repo", str(deployment.work), "--history", "0"],
        FakeWorld(deployment),
    )

    out = capsys.readouterr().out
    assert code == tool.EXIT_OK
    assert "run-3 — planned" in out
    assert "previous runs" not in out
    for index in range(3):
        assert f"run-{index} —" not in out


def test_state_history_is_bounded(tmp_path):
    deployment = make_deployment(tmp_path)
    store = tool.StateStore(state_path(deployment))
    for index in range(tool.HISTORY_LIMIT + 5):
        store.append({"run_id": f"run-{index}", "status": "planned"})
    document = store.load()
    assert len(document["runs"]) == tool.HISTORY_LIMIT
    assert document["runs"][-1]["run_id"] == f"run-{tool.HISTORY_LIMIT + 4}"


def test_refuses_when_the_fast_forward_would_overwrite_an_untracked_file(tmp_path, capsys):
    deployment = make_deployment(tmp_path, advance=("docs/new.md",), delta_path="")
    (deployment.work / "docs").mkdir(exist_ok=True)
    (deployment.work / "docs" / "new.md").write_text("# untracked operator file\n")
    world = FakeWorld(deployment)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [untracked_would_be_overwritten]" in error
    assert "docs/new.md" in error
    assert world.gate_calls == [] and world.schedule_calls == []


def test_refuses_when_the_target_tracks_a_locally_ignored_file(tmp_path, capsys):
    """``git status`` hides the ignored file, so ``git merge`` overwrites it silently.

    The merge never reached the gate: the operator's contents were replaced by
    the target's version and the captured delta cannot represent them.
    """
    deployment = make_deployment(
        tmp_path,
        advance=("data/operator-notes.txt",),
        force_track=("data/operator-notes.txt",),
    )
    notes = deployment.work / "data" / "operator-notes.txt"
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text("operator notes no patch captures\n")
    # The defect exists because this proof is blind: status omits the file.
    assert (
        "data/operator-notes.txt"
        not in git(deployment.work, "status", "--porcelain", "--untracked-files=all")
    )
    world = FakeWorld(deployment)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [ignored_would_be_overwritten]" in error
    assert "data/operator-notes.txt" in error
    assert notes.read_text() == "operator notes no patch captures\n"
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert world.gate_calls == [] and world.schedule_calls == []


def test_refuses_a_tracked_file_replaced_by_a_directory_of_untracked_data(tmp_path, capsys):
    """A rollback's ``reset --hard`` would delete the untracked contents.

    ``git diff --binary HEAD`` only records the tracked deletion of
    ``README.md``; the directory that replaced it is invisible to the patch, so
    restoring the previous commit destroys what is inside it.
    """
    deployment = make_deployment(tmp_path)
    readme = deployment.work / "README.md"
    readme.unlink()
    readme.mkdir()
    (readme / "notes.txt").write_text("operator data no patch captures\n")
    world = FakeWorld(deployment)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [untracked_under_deleted_path]" in error
    assert "README.md" in error
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert not state_path(deployment).exists()
    assert world.gate_calls == [] and world.schedule_calls == []


def test_refuses_staged_changes_the_delta_patch_cannot_capture(tmp_path, capsys):
    """``git diff HEAD`` sees the worktree, not the index.

    A staged edit whose working copy is back at ``HEAD`` produces an empty
    delta, and a rollback's ``git reset --hard`` then discards the index.
    """
    deployment = make_deployment(tmp_path)
    readme = deployment.work / "README.md"
    readme.write_text("# staged operator edit\n")
    git(deployment.work, "add", "README.md")
    readme.write_text("# deploy fixture\n")  # working copy restored to HEAD
    assert "MM README.md" in git(deployment.work, "status", "--porcelain").splitlines()
    world = FakeWorld(deployment)

    code = run_main(["run", "--repo", str(deployment.work)], world)

    assert code == tool.EXIT_REFUSED
    error = capsys.readouterr().err
    assert "REFUSED [staged_changes_not_preserved]" in error
    assert "README.md" in error
    assert git(deployment.work, "rev-parse", "HEAD") == deployment.base
    assert git(deployment.work, "diff", "--cached", "--name-only") == "README.md"
    assert world.gate_calls == [] and world.schedule_calls == []
