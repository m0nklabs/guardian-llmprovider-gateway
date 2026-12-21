#!/usr/bin/env python3
"""Self-deploy the Guardian checkout through a detached transient systemd unit.

The Guardian loop owns the deploy duty for this repository, but a deploy must
never happen inline in an agent turn: the restart drops the agent's own model
traffic.  This tool splits the work in two halves with a hard boundary:

* ``preflight`` and ``run`` do the safe, local half — prove the target commit,
  fast-forward the checkout, run the pre-restart gate in the tree that will be
  deployed, and then hand the restart to a **detached** transient unit.
* ``execute`` is the internal half that the transient unit runs a few seconds
  later: restart the unit, poll ``scripts/verify_post_restart.py``, and roll
  back to the previous commit (then restart again) when the health check fails.

Hard rules encoded here:

* the target must be exactly the current ``origin/main`` tip (reviewed and
  merged; nothing unpushed and nothing old);
* the checkout must fast-forward cleanly, with no uncommitted change under
  ``app/`` or ``scripts/`` and no local change the fast-forward would clobber,
  no staged index and no untracked data under a path a rollback would restore
  (the captured patch cannot represent those);
* a locally **ignored** file the target starts tracking is refused too:
  ``git status`` hides it, so the proof inspects the changed paths against
  ``HEAD`` and the working tree directly, and the merge itself runs with
  ``--no-overwrite-ignore``;
* ``scripts/pre_restart_check.py`` must pass **in the deployed tree**, pinned
  with ``--expect-head``, before anything is scheduled; ``0`` is the gate's own
  "all blocking gates passed" verdict, and its WARN/SKIP lines stay visible in
  the saved log rather than being re-judged here;
* the post-restart health probe accepts the verifier's exit ``0`` (every check
  passed) and exit ``2`` (no check FAILED, some were SKIPPED) as healthy —
  issue #245, Option A — but exit ``2`` counts only when its parsed checks
  document confirms at least one SKIP and zero FAIL, never from the bare exit
  code.  The skip names and cleaned, bounded reasons are recorded in the state
  summary.  Exit ``1`` (at least one FAIL) and exit ``3`` (refused) never
  prove health, and a failure observed in a later attempt is not masked by an
  earlier skip-only attempt;
* every interruption after the fast-forward but before the timer is submitted
  (a red gate, Ctrl-C during the gate, the re-fetch or the state write) restores
  the previous checkout and the captured delta, so a retry is not refused as
  ``already_at_target``;
* checkout mutations are serialized by a repository-scoped lock shared by
  ``run`` and the detached worker, independent of the selected ``--state-file``;
  a second run against the same tree refuses instead of resetting a checkout
  another run is about to schedule;
* a restart is never executed in this process; ``systemd-run`` is the only
  path, and the unit is created with a short ``--on-active`` delay so the
  operator can see the plan before it fires.  Its worker waits longer for the
  scheduling lock than ``run`` can hold it;
* a failed ``systemd-run`` is reconciled before any rollback: a timeout is
  ambiguous because systemd may have accepted the timer first, so only a
  non-timeout failure whose timer and service are both proven absent and
  inactive rolls back; any other failure records ``schedule_uncertain`` and
  leaves the checkout on the target for the operator to inspect;
* the worker re-checks ``HEAD``, assume-unchanged/skip-worktree entries and the
  deployment-code paths immediately before restarting, so code changed after
  the gate is neither restarted nor reported as deployed;
* any failed ``systemctl restart``, including a timeout or a lost bus
  connection after systemd accepted the job, is reconciled before recovery:
  the worker resolves the canonical unit id, waits for any outstanding job to
  disappear before destructive rollback, and records ``restart_uncertain``
  without resetting when completion cannot be proven;
* the previous commit and the local (gitignored) config delta are captured
  before the fast-forward, so a failed health check can return the checkout to
  the code that was running and restore the operator's delta.  A rollback first
  proves that the captured patch still has the recorded size and digest, that
  HEAD, the index and the current tracked delta are still the captured
  deployment state, and that no untracked or ignored path would be overwritten
  by restoring the previous tree, and refuses the destructive reset otherwise.
  An operator edit made after the capture is therefore never silently
  overwritten.  Recovery counts as complete only when both the checkout and the
  delta are restored; a capture the state records as non-empty must still exist
  and apply, or the outcome is ``rollback_failed``.  The service is restarted
  again only after a successful reset, a HEAD that equals the previous commit
  and a restored delta, and the recovered checkout is rechecked after the
  recovery health probe before ``rolled_back`` is recorded; a partial or stale
  recovery records ``rollback_failed`` and leaves the repair to the operator
  instead of deploying the partial tree;
* the state file, gate log and delta patch are created ``0600`` exclusively
  (and the state directory ``0700``) before any content is written, so a
  shared ``--state-file`` directory and a permissive umask cannot expose them.
  The delta patch is captured, hashed and re-applied as exact bytes, so CRLF
  and binary content survive the round trip;
* passwordless sudo must cover the **complete** ``systemd-run`` and
  ``systemctl restart <unit>`` commands the worker runs, at the **executable
  paths** preflight pinned (sudo matches paths, not basenames): a cached ticket
  does not survive the detached unit, an argument-restricted grant covers only
  the exact argv it names, a rule scoped to another runas user does not
  authorize the worker's root invocation, a later matching ``PASSWD:`` rule
  overrides an earlier ``NOPASSWD:`` grant, and an exclusion whose match cannot
  be decided (such as a wildcard) fails closed.

State lives in ``data/self-deploy/`` (gitignored): ``state.json`` records every
planned and executed deploy, ``gate-*.log`` keeps the gate output and
``local-delta-*.patch`` keeps the operator's tracked-but-uncommitted changes so
the rollback can put them back.  The next loop run reports the outcome with
``status``; the session that scheduled the deploy usually does not survive it.

Exit codes: ``0`` success/healthy, ``1`` refused or gate failed (or, for
``execute``, a completed rollback), ``2`` operational error or a failed
rollback, ``3`` another self-deploy is already pending or holds the state lock.

The systemd interaction is deliberately isolated behind :func:`build_transient_argv`
and the injected command runner.  Tests assert the argv and the decision logic;
they do **not** prove that a real restart succeeds — that is what the health
check in the transient unit is for.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import fcntl
import hashlib
import json
import os
import pathlib
import pwd
import grp
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from typing import Callable, Iterator, Mapping, Sequence, TextIO

#: The systemd unit that runs the deployed checkout.
DEFAULT_UNIT = "guardian-llmprovider-gateway"

#: The transient unit name shared by the timer and the service it starts.
DEFAULT_TRANSIENT_UNIT = "guardian-self-deploy"

#: Seconds between ``run`` returning and the transient unit firing.  Long
#: enough for the operator to read the plan, short enough to stay unattended.
DEFAULT_DELAY_S = 5

#: Health probes after a restart.  The verifier's exit ``0`` (every check
#: passed) and exit ``2`` (no FAIL, SKIP only, confirmed by the parsed checks
#: document) both count as healthy — issue #245, Option A: skips are tolerated,
#: failures are not.  Exit ``1`` (a FAIL) and exit ``3`` (refused) fail, a
#: non-JSON exit ``2`` or one carrying a FAIL check fails, and a failure in a
#: later attempt is never masked by an earlier skip.  The skip reasons land in
#: the state summary.
DEFAULT_HEALTH_ATTEMPTS = 6
DEFAULT_HEALTH_INTERVAL_S = 5

#: Repo-relative state directory; gitignored through ``data/``.
DEFAULT_STATE_RELATIVE = "data/self-deploy/state.json"

GIT_TIMEOUT_S = 30.0
FETCH_TIMEOUT_S = 30.0
SYSTEMCTL_TIMEOUT_S = 15.0
SUDO_TIMEOUT_S = 10.0
GATE_TIMEOUT_S = 3600.0
HEALTH_TIMEOUT_S = 180.0
SCHEDULE_TIMEOUT_S = 60.0
RESTART_TIMEOUT_S = 300.0
RESTART_SETTLE_TIMEOUT_S = 30.0
RESTART_SETTLE_INTERVAL_S = 1.0

#: The detached worker can fire while ``run`` still holds the state lock, e.g.
#: ``--delay 1`` with a slow schedule/state write.  It waits this long for the
#: scheduler to finish instead of exiting pending with nothing left to retry.
#: ``run`` holds the lock across the ``systemd-run`` call (ceiling
#: ``SCHEDULE_TIMEOUT_S``) and then across reconciliation, which can make four
#: ``systemctl show`` probes of up to ``SYSTEMCTL_TIMEOUT_S`` each.  The wait
#: must outlast both phases plus state writes; a shorter one recreates the race
#: for an accepted submission whose client timed out.
EXECUTE_LOCK_WAIT_S = SCHEDULE_TIMEOUT_S + 4 * SYSTEMCTL_TIMEOUT_S + 30.0
LOCK_RETRY_INTERVAL_S = 0.1

STATE_SCHEMA = 1
HISTORY_LIMIT = 20

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_ERROR = 2
EXIT_PENDING = 3

#: A transient timer/service in one of these states is still doing something.
ACTIVE_UNIT_STATES = frozenset({"active", "activating", "reloading", "deactivating"})

#: Verifier verdicts: ``0`` all checks passed, ``2`` no FAIL with at least one
#: SKIP, ``3`` refused (not the deployed tree).  Exit ``2`` proves the
#: deployment healthy under issue #245 Option A only after the parsed checks
#: document confirms at least one SKIP and zero FAIL (see ``_health_summary``).
VERIFIER_PASS = 0
VERIFIER_SKIP = 2
VERIFIER_REFUSED = 3


class SelfDeployError(RuntimeError):
    """An operational failure that is not a policy refusal."""


class Refusal(Exception):
    """A safety precondition failed; nothing may be deployed."""

    def __init__(self, reason: str, message: str, details: Mapping[str, object] | None = None):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.details = dict(details or {})


@dataclasses.dataclass(frozen=True)
class CommandResult:
    """The observable result of one external command."""

    argv: tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""
    #: Exact stdout bytes, kept for Git patches: text decoding must not
    #: normalize CRLF or binary content.
    stdout_bytes: bytes | None = None

    def tail(self, lines: int = 20) -> str:
        """Return the last *lines* of stdout+stderr, for logs and state."""
        text = "\n".join(part for part in (self.stdout.strip(), self.stderr.strip()) if part)
        return "\n".join(text.splitlines()[-lines:])


def _command_result_state(result: CommandResult) -> dict:
    """The JSON-safe state view; raw patch bytes never enter the state file."""
    return {
        "argv": list(result.argv),
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }


CommandRunner = Callable[..., CommandResult]


def run_command(
    argv: Sequence[str],
    *,
    cwd: pathlib.Path | None = None,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
    stdin: int | None = None,
    start_new_session: bool = False,
) -> CommandResult:
    """Run *argv* without a shell; never raise for a missing binary or timeout."""
    argv_list = [str(part) for part in argv]
    try:
        proc = subprocess.run(
            argv_list,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            # Bytes, not text: ``text=True`` rewrites embedded CRLF (and can
            # mangle binary data), which corrupts a captured Git patch.
            text=False,
            timeout=timeout,
            env=dict(env) if env is not None else None,
            stdin=stdin,
            start_new_session=start_new_session,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stdout_bytes = _as_bytes(exc.stdout)
        return CommandResult(
            tuple(argv_list),
            124,
            _as_text(stdout_bytes),
            f"timed out after {timeout}s",
            stdout_bytes,
        )
    except OSError as exc:
        return CommandResult(tuple(argv_list), 127, "", str(exc))
    return CommandResult(
        tuple(argv_list),
        proc.returncode,
        _as_text(proc.stdout),
        _as_text(proc.stderr),
        proc.stdout or b"",
    )


def _as_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return "" if value is None else str(value)


def _as_bytes(value: object) -> bytes:
    if isinstance(value, bytes):
        return value
    if value is None:
        return b""
    return str(value).encode("utf-8")


def utc_now() -> str:
    """The state timestamps are UTC and second-granular; that is enough here."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


# ── Git state ──────────────────────────────────────────────────────────


class Git:
    """Small, read-mostly git facade; every call goes through the injected runner."""

    def __init__(self, repo: pathlib.Path, run: CommandRunner = run_command):
        self.repo = pathlib.Path(repo)
        self.run = run

    def exec(self, *args: str, timeout: float = GIT_TIMEOUT_S) -> CommandResult:
        return self.run(["git", "-C", str(self.repo), *args], timeout=timeout)

    def out(self, *args: str, timeout: float = GIT_TIMEOUT_S) -> str:
        result = self.exec(*args, timeout=timeout)
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
            raise SelfDeployError(f"git {' '.join(args)} failed: {detail}")
        return result.stdout.strip()


@dataclasses.dataclass(frozen=True)
class StatusEntry:
    """One ``git status --porcelain`` entry, with both sides of a rename."""

    code: str
    path: str
    old_path: str = ""

    @property
    def untracked(self) -> bool:
        return self.code == "??"


@dataclasses.dataclass(frozen=True)
class RepoFacts:
    """Everything ``run`` needs to know about the checkout before touching it."""

    repo: pathlib.Path
    head: str
    branch: str
    origin_main: str
    target: str
    head_is_ancestor: bool
    status: tuple[StatusEntry, ...]
    changed_paths: tuple[str, ...]
    staged_paths: tuple[str, ...]
    unmerged: tuple[str, ...]
    ignored_collisions: tuple[str, ...] = ()


def _unquote_status_path(path: str) -> str:
    """Undo the simple quoting ``git status`` applies; repo paths here are ASCII."""
    path = path.strip()
    if len(path) >= 2 and path.startswith('"') and path.endswith('"'):
        return path[1:-1]
    return path


def _parse_status(output: str) -> tuple[StatusEntry, ...]:
    entries: list[StatusEntry] = []
    for line in output.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        rest = line[3:]
        if " -> " in rest:
            old_path, path = rest.split(" -> ", 1)
            entries.append(
                StatusEntry(code, _unquote_status_path(path), _unquote_status_path(old_path))
            )
        else:
            entries.append(StatusEntry(code, _unquote_status_path(rest)))
    return tuple(entries)


def fetch_origin_main(repo: pathlib.Path, run: CommandRunner = run_command) -> str:
    """Fetch and return ``origin/main``; a stale or missing ref is a refusal.

    The explicit refspec updates the remote-tracking ref deterministically even
    when the local clone has no default refspec for ``main``.  It is called
    again after the gate so a main that moved mid-run cannot be scheduled.
    """
    fetched = Git(repo, run).exec(
        "fetch",
        "--quiet",
        "--no-tags",
        "origin",
        "+refs/heads/main:refs/remotes/origin/main",
        timeout=FETCH_TIMEOUT_S,
    )
    if fetched.returncode != 0:
        detail = fetched.stderr.strip() or f"exit {fetched.returncode}"
        raise Refusal(
            "fetch_failed",
            f"could not fetch origin/main ({detail}); a stale ref is not proof of the "
            "reviewed target",
        )
    probe = Git(repo, run).exec("rev-parse", "--verify", "origin/main^{commit}")
    if probe.returncode != 0:
        raise Refusal(
            "origin_main_unresolved",
            "origin/main cannot be resolved, so there is no reviewed target to deploy",
        )
    return probe.stdout.strip()


def collect_repo_facts(
    repo: pathlib.Path,
    *,
    intended: str | None = None,
    run: CommandRunner = run_command,
) -> RepoFacts:
    """Read the checkout state and refuse when it cannot be proven.

    The fetch is an explicit refspec for ``main`` so the remote-tracking ref is
    either updated deterministically or reported as a failure; a stale ref is
    never silently treated as current.
    """
    repo = pathlib.Path(repo)
    git = Git(repo, run)

    probe = git.exec("rev-parse", "--git-dir")
    if probe.returncode != 0:
        raise Refusal(
            "not_a_repository",
            f"{repo} is not a git checkout, so the tree that would be deployed cannot be proven",
        )
    head = git.out("rev-parse", "HEAD")
    branch = git.out("rev-parse", "--abbrev-ref", "HEAD")
    if branch == "HEAD":
        branch = ""

    fetch_origin_main(repo, run)
    origin_probe = git.exec("rev-parse", "--verify", "origin/main^{commit}")
    if origin_probe.returncode != 0:
        raise Refusal(
            "origin_main_unresolved",
            "origin/main cannot be resolved, so there is no reviewed target to deploy",
        )
    origin_main = origin_probe.stdout.strip()

    target = origin_main
    if intended:
        intended_probe = git.exec("rev-parse", "--verify", f"{intended}^{{commit}}")
        if intended_probe.returncode != 0:
            raise Refusal("unknown_commit", f"--commit {intended!r} is not a commit in this checkout")
        target = intended_probe.stdout.strip()

    if target != origin_main:
        raise Refusal(
            "origin_main_mismatch",
            f"the intended commit {target[:12]} is not the current origin/main tip "
            f"{origin_main[:12]}; only a reviewed and merged main tip may be deployed",
            {"intended": target, "origin_main": origin_main},
        )

    ancestry = git.exec("merge-base", "--is-ancestor", head, target)
    if ancestry.returncode == 0:
        head_is_ancestor = True
    elif ancestry.returncode == 1:
        head_is_ancestor = False
    else:
        detail = ancestry.stderr.strip() or f"exit {ancestry.returncode}"
        raise SelfDeployError(f"could not decide whether HEAD is an ancestor of origin/main: {detail}")

    status_proc = git.exec("status", "--porcelain", "--untracked-files=all")
    if status_proc.returncode != 0:
        detail = status_proc.stderr.strip() or f"exit {status_proc.returncode}"
        raise SelfDeployError(f"git status failed: {detail}")

    changed_proc = git.exec("diff", "--name-only", "--no-renames", head, target)
    if changed_proc.returncode != 0:
        detail = changed_proc.stderr.strip() or f"exit {changed_proc.returncode}"
        raise SelfDeployError(f"could not diff {head[:12]}..{target[:12]}: {detail}")

    unmerged_proc = git.exec("diff", "--name-only", "--diff-filter=U")
    if unmerged_proc.returncode != 0:
        detail = unmerged_proc.stderr.strip() or f"exit {unmerged_proc.returncode}"
        raise SelfDeployError(f"could not list unmerged paths: {detail}")

    staged_proc = git.exec("diff", "--cached", "--name-only", "--no-renames")
    if staged_proc.returncode != 0:
        detail = staged_proc.stderr.strip() or f"exit {staged_proc.returncode}"
        raise SelfDeployError(f"could not list staged paths: {detail}")

    changed_paths = tuple(line for line in changed_proc.stdout.splitlines() if line)
    return RepoFacts(
        repo=repo,
        head=head,
        branch=branch,
        origin_main=origin_main,
        target=target,
        head_is_ancestor=head_is_ancestor,
        status=_parse_status(status_proc.stdout),
        changed_paths=changed_paths,
        staged_paths=tuple(line for line in staged_proc.stdout.splitlines() if line),
        unmerged=tuple(line for line in unmerged_proc.stdout.splitlines() if line),
        ignored_collisions=_ignored_paths_the_fast_forward_would_overwrite(
            repo, changed_paths, git
        ),
    )


def _ignored_paths_the_fast_forward_would_overwrite(
    repo: pathlib.Path, changed_paths: Sequence[str], git: Git
) -> tuple[str, ...]:
    """Locally ignored files the fast-forward would silently overwrite.

    ``git status`` omits ignored files, so the untracked precondition cannot see
    them, and ``git merge`` overwrites an ignored file by default when the
    target starts tracking it (the merge is also run with
    ``--no-overwrite-ignore``).  A path counts only when the target changes it,
    ``HEAD`` does not track it and the working tree holds it, which keeps the
    proof independent of status output shapes.
    """
    if not changed_paths:
        return ()
    tracked_proc = git.exec("ls-tree", "-r", "-z", "--name-only", "HEAD")
    if tracked_proc.returncode != 0:
        detail = tracked_proc.stderr.strip() or f"exit {tracked_proc.returncode}"
        raise SelfDeployError(f"could not list the tracked paths at HEAD: {detail}")
    tracked = set(tracked_proc.stdout.split("\0"))
    collisions: set[str] = set()
    for path in changed_paths:
        if not path or path in tracked:
            continue
        if not os.path.lexists(str(pathlib.Path(repo) / path)):
            continue
        probe = git.exec("check-ignore", "--quiet", "--", path)
        # 0 is "ignored", 1 is "not ignored"; anything else cannot be proven,
        # so it counts as ignored and the refusal wins.
        if probe.returncode != 1:
            collisions.add(path)
    return tuple(sorted(collisions))


def _matches_prefix(path: str, prefixes: Sequence[str]) -> bool:
    return any(path == prefix.rstrip("/") or path.startswith(prefix) for prefix in prefixes)


def _untracked_under_deleted_paths(facts: RepoFacts) -> list[str]:
    """Untracked data that a rollback's ``git reset --hard`` would destroy.

    The checkout can delete a tracked path and put a directory in its place
    (or replace a tracked directory with a file).  Git then reports the tracked
    deletion plus untracked entries, and :func:`capture_local_delta` captures
    only the deletion: restoring the previous commit would remove the untracked
    content.  Both directions are detected so either shape is refused.
    """
    deleted = sorted(
        {
            path
            for entry in facts.status
            if "D" in entry.code
            for path in (entry.path, entry.old_path)
            if path
        }
    )
    if not deleted:
        return []
    obstructed: set[str] = set()
    for entry in facts.status:
        if not entry.untracked or not entry.path:
            continue
        for path in deleted:
            if (
                entry.path == path
                or entry.path.startswith(path.rstrip("/") + "/")
                or path.startswith(entry.path.rstrip("/") + "/")
            ):
                obstructed.add(entry.path)
    for path in deleted:
        # An empty directory is invisible to ``git status`` but still blocks
        # the rollback's checkout of the tracked file.
        if (pathlib.Path(facts.repo) / path).is_dir():
            obstructed.add(path)
    return sorted(obstructed)


def validate_preconditions(
    facts: RepoFacts,
    deployment_code_paths: Sequence[str],
    *,
    allow_already_at_target: bool = False,
) -> None:
    """Refuse every state in which a fast-forward deploy would be unsafe.

    ``preflight`` sets *allow_already_at_target* because being on the target is
    exactly the state it needs to grade; ``run`` refuses it as a no-op deploy.
    """
    if facts.unmerged:
        shown = ", ".join(facts.unmerged[:5])
        raise Refusal(
            "unmerged_paths",
            f"the checkout has unresolved merge conflicts: {shown}",
            {"paths": list(facts.unmerged)},
        )

    obstructed = _untracked_under_deleted_paths(facts)
    if obstructed:
        shown = ", ".join(obstructed[:5])
        more = f" (+{len(obstructed) - 5} more)" if len(obstructed) > 5 else ""
        raise Refusal(
            "untracked_under_deleted_path",
            f"the checkout replaces tracked path(s) with untracked content: {shown}{more}; "
            "the captured patch records only the tracked deletion, so a rollback's "
            "`git reset --hard` would delete that content. Move it out of the checkout first",
            {"paths": obstructed},
        )

    if facts.ignored_collisions:
        shown = ", ".join(facts.ignored_collisions[:5])
        more = (
            f" (+{len(facts.ignored_collisions) - 5} more)"
            if len(facts.ignored_collisions) > 5
            else ""
        )
        raise Refusal(
            "ignored_would_be_overwritten",
            f"the fast-forward would overwrite locally ignored file(s): {shown}{more}; "
            "`git status` hides ignored files and `git merge` overwrites them, so the "
            "operator's contents would be lost before the gate even runs. Move them out "
            "of the checkout first",
            {"paths": list(facts.ignored_collisions)},
        )

    if facts.staged_paths:
        shown = ", ".join(facts.staged_paths[:5])
        more = f" (+{len(facts.staged_paths) - 5} more)" if len(facts.staged_paths) > 5 else ""
        raise Refusal(
            "staged_changes_not_preserved",
            f"the index holds staged change(s) the delta capture does not represent: "
            f"{shown}{more}; `git diff HEAD` sees only the working tree and a rollback "
            "resets the index, so commit or unstage them first",
            {"paths": list(facts.staged_paths)},
        )

    dirty_code = sorted(
        {
            path
            for entry in facts.status
            for path in (entry.path, entry.old_path)
            if path and _matches_prefix(path, deployment_code_paths)
        }
    )
    if dirty_code:
        shown = ", ".join(dirty_code[:5])
        more = f" (+{len(dirty_code) - 5} more)" if len(dirty_code) > 5 else ""
        raise Refusal(
            "dirty_deployment_code",
            f"{len(dirty_code)} uncommitted change(s) under {', '.join(deployment_code_paths)} "
            f"would be deployed: {shown}{more}",
            {"paths": dirty_code},
        )

    if facts.head == facts.target and not allow_already_at_target:
        raise Refusal(
            "already_at_target",
            f"HEAD is already the target commit {facts.target[:12]}; there is nothing to "
            "fast-forward, so this is not a deploy",
        )

    if not facts.head_is_ancestor:
        raise Refusal(
            "not_a_fast_forward",
            f"HEAD {facts.head[:12]} is not an ancestor of origin/main {facts.target[:12]}; "
            "the checkout has diverged, and this tool never merges or force-updates",
            {"head": facts.head, "target": facts.target},
        )

    changed = set(facts.changed_paths)
    for entry in facts.status:
        candidates = [entry.path] if entry.untracked else [entry.path, entry.old_path]
        for path in candidates:
            if path and path in changed:
                reason = "untracked_would_be_overwritten" if entry.untracked else (
                    "local_changes_would_be_overwritten"
                )
                raise Refusal(
                    reason,
                    f"the fast-forward would overwrite local {path!r}; commit, move or revert "
                    "it first (or reconcile it with scripts/prepare_deployment.py)",
                    {"path": path},
                )


def deployment_code_paths(repo: pathlib.Path) -> tuple[str, ...]:
    """Reuse the gate's own list of paths whose dirt blocks a deploy.

    The gate remains the authority; this import only lets ``run`` refuse early,
    before it fast-forwards a tree the gate would reject anyway.
    """
    gate_file = pathlib.Path(repo) / "scripts" / "pre_restart_check.py"
    try:
        # ``scripts/`` is not a package, so load the sibling module by path.
        import importlib.util

        spec = importlib.util.spec_from_file_location("_guardian_pre_restart_check", gate_file)
        if spec is None or spec.loader is None:
            raise ImportError("no loader")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        paths = tuple(getattr(module, "DEPLOYMENT_CODE_PATHS"))
        if paths:
            return paths
    except (ImportError, AttributeError, OSError, SyntaxError):
        pass
    # The gate still decides; this fallback only keeps the early refusal useful.
    return ("app/", "scripts/")


def deployment_code_dirt(
    repo: pathlib.Path, run: CommandRunner = run_command
) -> tuple[str, ...] | None:
    """Dirty deployment-code paths in *repo*, or ``None`` when unprovable.

    The worker calls this immediately before restarting: the gate graded the
    tree earlier, and a change made in between must not be deployed.
    """
    status_proc = Git(repo, run).exec("status", "--porcelain", "--untracked-files=all")
    if status_proc.returncode != 0:
        return None
    try:
        prefixes = deployment_code_paths(repo)
    except Exception:
        # The gate's list is the authority; an unloadable module means the
        # deployment-code paths cannot be proven, so let the caller record an
        # unverifiable refusal instead of crashing before the restart.
        return None
    return tuple(
        sorted(
            {
                path
                for entry in _parse_status(status_proc.stdout)
                for path in (entry.path, entry.old_path)
                if path and _matches_prefix(path, prefixes)
            }
        )
    )


# ── Environment and command construction ──────────────────────────────


def systemctl_show(prop: str, name: str, run: CommandRunner = run_command) -> str:
    result = run(["systemctl", "show", "-p", prop, "--value", name], timeout=SYSTEMCTL_TIMEOUT_S)
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise Refusal("systemctl_unavailable", f"systemctl show {prop} {name} failed: {detail}")
    return result.stdout.strip()


#: Commands the detached worker runs as root; both must be covered by a
#: ``NOPASSWD`` sudoers rule, because the worker inherits no terminal ticket.
PASSWORDLESS_SUDO_COMMANDS = ("systemd-run", "systemctl")


def _pin_executable(name: str) -> str:
    """Resolve *name* once; sudo matches an executable path, not its basename."""
    path = shutil.which(name)
    if not path:
        raise Refusal(
            "executable_missing",
            f"{name} cannot be resolved on PATH, so the detached restart command cannot "
            "be identified for its sudoers rule",
        )
    return str(pathlib.Path(path).resolve())


def _sudo_arguments(argv: Sequence[str]) -> list[str]:
    """The command ``sudo`` would run, from a ``sudo -n <command> ...`` argv."""
    parts = [str(part) for part in argv]
    return parts[2:] if parts[:2] == ["sudo", "-n"] else parts


def passwordless_sudo_requirements(plan: "DeployPlan") -> dict[str, tuple[str, ...]]:
    """The complete commands the detached worker needs without a password."""
    invocations = {
        "systemd-run": build_transient_argv(plan),
        "systemctl": build_restart_argv(plan.unit, plan.systemctl or None),
    }
    return {
        command: tuple(_sudo_arguments(invocations[command]))
        for command in PASSWORDLESS_SUDO_COMMANDS
    }


_SUDOERS_TAG_NAMES = frozenset(
    {
        "EXEC",
        "NOEXEC",
        "FOLLOW",
        "NOFOLLOW",
        "LOG_INPUT",
        "NOLOG_INPUT",
        "LOG_OUTPUT",
        "NOLOG_OUTPUT",
        "MAIL",
        "NOMAIL",
        "PASSWD",
        "NOPASSWD",
        "SETENV",
        "NOSETENV",
    }
)

#: Runas principals that permit the worker's unqualified ``sudo -n`` call.
_ROOT_RUNAS_PRINCIPALS = frozenset({"root", "ALL"})


def _split_sudoers_specs(text: str) -> list[str]:
    """Split a sudoers command list on the commas between specifications.

    Commas inside a ``(user : group)`` Runas_Spec separate its members, not
    command specifications, so parentheses are tracked while splitting.
    """
    specs: list[str] = []
    current: list[str] = []
    escaped = False
    depth = 0
    for character in text:
        if escaped:
            current.append(character)
            escaped = False
        elif character == "\\":
            current.append(character)
            escaped = True
        elif character == "(":
            depth += 1
            current.append(character)
        elif character == ")":
            depth = max(0, depth - 1)
            current.append(character)
        elif character == "," and depth == 0:
            specs.append("".join(current))
            current = []
        else:
            current.append(character)
    specs.append("".join(current))
    return [spec.strip() for spec in specs if spec.strip()]


def _split_runas_spec(spec: str, current: str | None) -> tuple[str, str | None]:
    """Split a leading ``(user[:group])`` Runas_Spec from *spec*.

    A Runas_Spec sets the default for the commands that follow it in the same
    ``Cmnd_Spec_List``, so *current* is carried forward when the chunk has no
    leading parentheses.  A malformed runas list becomes ``""`` (which
    authorizes nothing) instead of silently falling back to root.
    """
    stripped = spec.strip()
    if not stripped.startswith("("):
        return stripped, current
    depth = 0
    for index, character in enumerate(stripped):
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                return stripped[index + 1 :].strip(), stripped[1:index]
    return stripped, ""


def _runas_authorizes_root(runas: str | None) -> bool:
    """Whether a runas list permits the worker's unqualified ``sudo -n`` call.

    The worker passes neither ``-u`` nor ``-g``, so sudo uses the default runas
    user (root).  An absent Runas_Spec authorizes root; otherwise the user list
    must name the literal ``root`` or ``ALL`` and must not contain a negation,
    which could exclude that principal.  UID and group-only members are not
    provable here and do not count on their own.  The group list only permits
    ``-g`` values and does not restrict an invocation without ``-g``
    (sudoers(5)), so it is not part of this decision.
    """
    if runas is None:
        return True
    user_list = runas.split(":", 1)[0]
    members = [member.strip() for member in user_list.split(",") if member.strip()]
    if not members or any(member.startswith("!") for member in members):
        return False
    return any(member in _ROOT_RUNAS_PRINCIPALS for member in members)


def _strip_sudoers_tags(spec: str, nopasswd: bool) -> tuple[str, bool]:
    """Strip leading ``TAG:`` prefixes and update the inherited NOPASSWD state."""
    remaining = spec.strip()
    while True:
        marker = remaining.find(":")
        if marker <= 0:
            return remaining, nopasswd
        tag = remaining[:marker].strip()
        if tag not in _SUDOERS_TAG_NAMES:
            return remaining, nopasswd
        if tag == "NOPASSWD":
            nopasswd = True
        elif tag == "PASSWD":
            nopasswd = False
        remaining = remaining[marker + 1 :].strip()


def _sudoers_command_specs(listing: str) -> Iterator[tuple[str, bool, bool]]:
    """Every root-applicable ``(spec, negated, nopasswd)`` in listing order.

    A ``sudo -n -l`` line is a ``Cmnd_Spec_List``: both the Runas_Spec and the
    tag attach to the command they precede and are inherited by later commands
    on that line until overridden.  Specs whose runas list does not permit root
    are skipped, because the worker's ``sudo -n`` invocation runs as root and
    such a rule cannot authorize it.  Every command specification is yielded,
    including password-required ones: a later matching rule overrides the
    authentication tag of an earlier one, also when the rules are printed on
    separate lines.
    """
    for line in listing.replace("\\\n", " ").splitlines():
        runas: str | None = None
        nopasswd = False
        for chunk in _split_sudoers_specs(line):
            spec, runas = _split_runas_spec(chunk, runas)
            spec, nopasswd = _strip_sudoers_tags(spec, nopasswd)
            if not spec or not _runas_authorizes_root(runas):
                continue
            negated = spec.startswith("!")
            if negated:
                spec = spec[1:].strip()
            if spec:
                yield spec, negated, nopasswd


def _nopasswd_specs(listing: str) -> Iterator[tuple[str, bool]]:
    """Every ``(spec, negated)`` whose inherited tag at that point is NOPASSWD."""
    for spec, negated, nopasswd in _sudoers_command_specs(listing):
        if nopasswd:
            yield spec, negated


def _spec_arguments(spec: str) -> tuple[str, tuple[str, ...]]:
    """The complete command path and argument list a sudoers specification authorizes."""
    parts = spec.split()
    if not parts:
        return "", ()
    return parts[0], tuple(parts[1:])


def _spec_covers(spec: str, command: str, needed: tuple[str, ...]) -> bool | None:
    """Whether one sudoers command spec matches the command we run.

    ``True``/``False`` are proven matches and non-matches; ``None`` means the
    spec cannot be decided here (sudo's own wildcards, a wildcarded command
    name, or an unparsable spec).  Callers must treat ``None`` as "not a grant"
    and, for a negated spec, as "a denial that may apply".
    """
    parts = spec.split()
    if not parts:
        return None
    if any(character in parts[0] for character in "*?["):
        # A wildcarded command name may match anything, including our command.
        return None
    name, arguments = _spec_arguments(spec)
    if name == "ALL":
        return True if not arguments else None
    if name != command:
        return False
    if not arguments:
        return True
    if arguments == ('""',):
        # ``/usr/bin/x ""`` authorizes the command with no arguments only.
        return not needed
    if any(character in "".join(arguments) for character in "*?["):
        return None
    return arguments == needed


def _nopasswd_covers(listing: str, command_argv: Sequence[str]) -> bool:
    """Whether a ``sudo -n -l`` listing grants *command_argv* as root without a password.

    ``sudo -n true`` only proves that this terminal's cached ticket works; the
    transient unit runs without that terminal, so the policy itself is what
    counts.  The match is on the **complete** command specification: a grant for
    the whole command covers any argument list, an argument-restricted grant
    covers only the exact argument list it names, and anything unprovable
    (sudo's own wildcards, ``""``, an unparsable listing) grants nothing.  Token
    splitting used to let ``NOPASSWD: /usr/bin/systemctl status <unit>``
    authorize ``systemctl restart <unit>``; this fails closed instead.  A
    negated spec that cannot be decided may still exclude the command, so it
    counts as a denial rather than being skipped.  Matching specifications are
    resolved in listing order: the last proven match decides whether the
    command is passwordless, and an undecidable later password-required spec
    fails closed because it may override an earlier broad grant.
    """
    argv = [str(part) for part in command_argv]
    if not argv:
        return False
    command = argv[0]
    if not command.startswith("/"):
        # A bare name cannot be matched reliably: sudo resolves it through its
        # own PATH while the listing names an absolute executable path.
        return False
    needed = tuple(argv[1:])
    covered: bool | None = None
    denied = False
    for spec, negated, nopasswd in _sudoers_command_specs(listing):
        covers = _spec_covers(spec, command, needed)
        if negated:
            if covers is None or covers:
                denied = True
        elif covers is True:
            covered = nopasswd
        elif covers is None and not nopasswd:
            # A later password requirement that might match would override the
            # earlier grant; leave the command unproven rather than grant it.
            covered = False
    return bool(covered) and not denied


def _probe_sudo_without_a_tty(plan: "DeployPlan", run: CommandRunner) -> None:
    """Prove the exact grants work without the operator's terminal.

    The detached worker has no tty.  A ``requiretty`` policy can still allow
    ``sudo -n -l`` and the matching NOPASSWD rules from this terminal, while
    denying the worker's restart and recovery restart.  Probe each required
    command from a new session with stdin closed and fail before any mutation.
    """
    terminal_free = getattr(run, "terminal_free", None)
    for command, command_argv in passwordless_sudo_requirements(plan).items():
        argv = ["sudo", "-n", "-l", *command_argv]
        if terminal_free is not None:
            result = terminal_free(argv, timeout=SUDO_TIMEOUT_S)
        elif run is run_command:
            result = run_command(
                argv,
                timeout=SUDO_TIMEOUT_S,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        else:
            # A caller-supplied runner has no terminal-free channel; let it
            # decide while the production path above remains tty-free.
            result = run(argv, timeout=SUDO_TIMEOUT_S)
        if result.returncode != 0:
            detail = (
                result.stderr.strip()
                or result.stdout.strip()
                or f"exit {result.returncode}"
            )
            raise Refusal(
                "sudo_tty_required",
                f"the detached worker cannot use the {command} grant without a terminal "
                f"({detail}); a requiretty policy would deny both restart attempts after the "
                "checkout had already advanced",
            )


def check_environment(plan: "DeployPlan", run: CommandRunner = run_command) -> None:
    """Prove the checkout is the deployed tree, the unit exists and nothing is pending."""
    load_state = systemctl_show("LoadState", plan.unit, run)
    if load_state != "loaded":
        raise Refusal(
            "unit_not_loaded",
            f"systemd unit {plan.unit!r} is not loaded (LoadState={load_state!r}); a restart "
            "would not deploy anything",
        )

    working_directory = systemctl_show("WorkingDirectory", plan.unit, run).lstrip("-")
    if not working_directory:
        raise Refusal(
            "deployment_tree_unknown",
            f"systemd reports no WorkingDirectory for {plan.unit!r}, so the deployed tree is "
            "unknown; refusing to deploys from a tree that may not be the one running",
        )
    if os.path.realpath(working_directory) != os.path.realpath(plan.repo):
        raise Refusal(
            "not_deployment_tree",
            f"this tool targets {plan.repo}, but {plan.unit!r} runs from {working_directory}; "
            "a deploy here would restart unchanged production code",
            {"requested": str(plan.repo), "deployed": working_directory},
        )

    for name in (f"{plan.transient_unit}.timer", f"{plan.transient_unit}.service"):
        active = systemctl_show("ActiveState", name, run)
        if active in ACTIVE_UNIT_STATES:
            raise Refusal(
                "deploy_pending",
                f"transient unit {name} is {active}; wait for it to finish or inspect "
                f"`systemctl status {plan.transient_unit}`",
                {"unit": name, "state": active},
            )
        load = systemctl_show("LoadState", name, run)
        if load not in ("", "not-found"):
            raise Refusal(
                "transient_unit_stale",
                f"transient unit {name} still exists in state {active!r} (LoadState={load!r}); "
                f"reset it first: sudo systemctl reset-failed {plan.transient_unit}.timer "
                f"{plan.transient_unit}.service",
                {"unit": name, "state": active, "load_state": load},
            )

    listing = run(["sudo", "-n", "-l"], timeout=SUDO_TIMEOUT_S)
    if listing.returncode != 0:
        detail = listing.stderr.strip() or f"exit {listing.returncode}"
        raise Refusal(
            "sudo_unavailable",
            f"non-interactive sudo policy cannot be read ({detail}); the detached unit needs "
            f"passwordless {', '.join(PASSWORDLESS_SUDO_COMMANDS)}",
        )
    missing = [
        command
        for command, command_argv in passwordless_sudo_requirements(plan).items()
        if not _nopasswd_covers(listing.stdout, command_argv)
    ]
    if missing:
        raise Refusal(
            "sudo_password_required",
            f"sudo requires a password for {', '.join(missing)}; a cached terminal ticket does "
            "not reach the detached unit, so both restart attempts would fail after the "
            "checkout had already advanced. Grant NOPASSWD for the complete command(s): an "
            "argument-restricted rule must name exactly the argv the worker runs",
            {"missing": missing},
        )
    _probe_sudo_without_a_tty(plan, run)


def default_python(repo: pathlib.Path) -> str:
    """Prefer the deployed checkout's venv, which is also the service interpreter."""
    candidate = pathlib.Path(repo) / "venv" / "bin" / "python"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return sys.executable


def _user_and_group() -> tuple[str, str]:
    try:
        user = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        user = str(os.getuid())
    try:
        group = grp.getgrgid(os.getgid()).gr_name
    except KeyError:
        group = str(os.getgid())
    return user, group


@dataclasses.dataclass(frozen=True)
class DeployPlan:
    """The immutable description of one planned deploy."""

    repo: pathlib.Path
    unit: str
    transient_unit: str
    previous: str
    target: str
    origin_main: str
    branch: str
    run_id: str
    delay_s: int
    health_attempts: int
    health_interval_s: int
    python: str
    script: pathlib.Path
    gate_script: pathlib.Path
    verifier: pathlib.Path
    state_path: pathlib.Path
    patch_path: pathlib.Path
    gate_log: pathlib.Path
    user: str
    group: str
    systemd_run: str = ""
    systemctl: str = ""


def build_transient_argv(plan: DeployPlan) -> list[str]:
    """The exact detached command: a transient timer, not an inline restart.

    ``--on-active`` creates ``<unit>.timer`` which fires ``<unit>.service``
    once after the delay; ``--collect`` unloads it even when it fails, so the
    fixed unit name stays reusable.  ``--uid``/``--gid`` keep the worker (and
    its git rollback) owned by the invoking user instead of root.
    """
    systemd_run = plan.systemd_run or _pin_executable("systemd-run")
    systemctl = plan.systemctl or _pin_executable("systemctl")
    return [
        "sudo",
        "-n",
        systemd_run,
        f"--unit={plan.transient_unit}",
        f"--on-active=+{plan.delay_s}s",
        "--collect",
        "--quiet",
        f"--uid={plan.user}",
        f"--gid={plan.group}",
        f"--working-directory={plan.repo}",
        f"--description=Guardian self-deploy {plan.target[:12]}",
        plan.python,
        str(plan.script),
        "execute",
        "--repo",
        str(plan.repo),
        "--unit",
        plan.unit,
        "--state-file",
        str(plan.state_path),
        "--run-id",
        plan.run_id,
        "--previous",
        plan.previous,
        "--target",
        plan.target,
        "--patch",
        str(plan.patch_path),
        "--health-attempts",
        str(plan.health_attempts),
        "--health-interval",
        str(plan.health_interval_s),
        "--python",
        plan.python,
        "--systemctl",
        systemctl,
    ]


def build_gate_argv(repo: pathlib.Path, python: str, target: str) -> list[str]:
    """Run the gate in the tree being deployed and pin the intended commit."""
    return [python, str(pathlib.Path(repo) / "scripts" / "pre_restart_check.py"), "--expect-head", target]


def build_health_argv(repo: pathlib.Path, python: str, unit: str) -> list[str]:
    """The post-restart verifier is the only health authority used here."""
    return [
        python,
        str(pathlib.Path(repo) / "scripts" / "verify_post_restart.py"),
        "--json",
        "--unit",
        unit,
    ]


def build_restart_argv(unit: str, systemctl: str | None = None) -> list[str]:
    """The restart, pinned to the same executable path preflight checked."""
    return ["sudo", "-n", systemctl or _pin_executable("systemctl"), "restart", unit]


def build_merge_argv(target: str) -> list[str]:
    """The fast-forward, with ignored files protected from silent overwrite.

    ``git merge`` overwrites a locally ignored file when the target starts
    tracking it (``--overwrite-ignore`` is the default) and ``git status``
    cannot warn about it; the explicit flag turns that into a failed merge.
    :func:`validate_preconditions` refuses the same shape before any mutation,
    so this is the guarantee rather than the first line of defence.
    """
    return ["merge", "--ff-only", "--no-overwrite-ignore", target]


def _create_private_file(path: pathlib.Path) -> int:
    """Create *path* exclusively with mode 0600 and return its descriptor."""
    path = pathlib.Path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    for _attempt in range(3):
        try:
            return os.open(path, flags, 0o600)
        except FileExistsError:
            # A crashed run can leave the fixed temporary name behind.  Unlinking
            # removes that name (a symlink is not followed) and the next attempt
            # creates a fresh 0600 file.
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
    raise SelfDeployError(f"cannot create a private temporary file at {path}")


def _open_private_temp(path: pathlib.Path) -> TextIO:
    """Create *path* exclusively with mode 0600 before any content is written.

    ``path.open("w")`` inherits the umask, so under ``022`` a captured delta or
    gate log exists as 0644 until the later ``chmod``; an interruption in that
    window leaves the operator's configuration readable by every user.  Creating
    the file exclusively also refuses to follow a pre-existing symlink.
    """
    return os.fdopen(_create_private_file(path), "w", encoding="utf-8")


# ── State store ───────────────────────────────────────────────────────


class StateStore:
    """A bounded JSON history with atomic writes, 0600 files and a run lock."""

    def __init__(self, path: pathlib.Path):
        self.path = pathlib.Path(path)
        self.directory = self.path.parent

    def ensure_directory(self) -> None:
        if self.directory.exists():
            return
        # The mode is set at creation, not tightened afterwards: under umask 022
        # a later chmod leaves a window where the state and its captures are 0755.
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)

    def load(self) -> dict:
        if not self.path.exists():
            return {"schema": STATE_SCHEMA, "runs": []}
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                document = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            raise SelfDeployError(
                f"cannot read self-deploy state {self.path}: {exc}; inspect or move the file "
                "before retrying"
            ) from exc
        if not isinstance(document, dict) or not isinstance(document.get("runs"), list):
            raise SelfDeployError(f"self-deploy state {self.path} has an unexpected shape")
        return document

    def save(self, document: dict) -> None:
        self.ensure_directory()
        document["schema"] = STATE_SCHEMA
        runs = document.get("runs")
        if isinstance(runs, list) and len(runs) > HISTORY_LIMIT:
            del runs[: len(runs) - HISTORY_LIMIT]
        temporary = self.path.with_name(self.path.name + ".tmp")
        with _open_private_temp(temporary) as handle:
            json.dump(document, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.path)
        _fsync_directory(self.directory)

    def append(self, record: dict) -> dict:
        document = self.load()
        document.setdefault("runs", []).append(record)
        self.save(document)
        return record

    def find(self, run_id: str) -> dict | None:
        for record in self.load().get("runs", []):
            if record.get("run_id") == run_id:
                return record
        return None

    def update(self, run_id: str, *, base: dict | None = None, **changes) -> dict:
        document = self.load()
        runs = document.setdefault("runs", [])
        for record in runs:
            if record.get("run_id") == run_id:
                record.update(changes)
                self.save(document)
                return record
        if base is None:
            raise SelfDeployError(f"no state record for run {run_id!r}")
        base.update(changes)
        runs.append(base)
        self.save(document)
        return base

    @contextmanager
    def locked(self, *, wait_s: float = 0.0) -> Iterator[None]:
        """Exclusive lock; non-blocking by default, bounded wait when asked.

        ``run`` keeps the default so two simultaneous deploys refuse each
        other.  The detached worker passes a bounded wait because its timer may
        fire before the scheduling process has released the lock.
        """
        self.ensure_directory()
        lock_path = self.path.with_name(self.path.name + ".lock")
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.chmod(lock_path, 0o600)
            deadline = time.monotonic() + max(0.0, wait_s)
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise Refusal(
                            "state_locked",
                            f"another self-deploy operation holds {lock_path}; wait for it to finish",
                        ) from exc
                    time.sleep(min(LOCK_RETRY_INTERVAL_S, remaining))
            yield
        finally:
            os.close(descriptor)


@contextmanager
def locked_checkout(repo: pathlib.Path, *, wait_s: float = 0.0) -> Iterator[None]:
    """Serialize checkout mutations for one repository, independent of state path.

    Two ``run`` invocations may legitimately use different ``--state-file``
    values, but they still share one working tree.  The state lock cannot
    arbitrate that because it follows the state path; this repository-scoped
    lock is acquired by ``run`` and by the detached worker around every
    checkout mutation, so a second deploy cannot reset a tree another run is
    about to schedule.
    """
    path = pathlib.Path(repo) / "data" / ".self-deploy-checkout.lock"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.chmod(path, 0o600)
        deadline = time.monotonic() + max(0.0, wait_s)
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Refusal(
                        "checkout_locked",
                        f"another self-deploy operation holds the checkout lock {path}; "
                        "wait for it to finish",
                    ) from exc
                time.sleep(min(LOCK_RETRY_INTERVAL_S, remaining))
        yield
    finally:
        os.close(descriptor)


def _fsync_directory(directory: pathlib.Path) -> None:
    """Best-effort directory fsync so an atomic rename survives a crash."""
    try:
        descriptor = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _write_private(path: pathlib.Path, text: str) -> None:
    """Write a 0600 file atomically; state and gate logs may contain local config."""
    path = pathlib.Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with _open_private_temp(temporary) as handle:
        handle.write(text)
        if text and not text.endswith("\n"):
            handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    _fsync_directory(path.parent)


def _write_private_bytes(path: pathlib.Path, data: bytes) -> None:
    """Write *data* byte-for-byte to a 0600 file atomically.

    The captured delta is a Git patch, not text: newline translation or an
    appended newline corrupts CRLF content and binary hunks, and the patch must
    apply exactly against the tree the operator edited.
    """
    path = pathlib.Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    descriptor = _create_private_file(temporary)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    _fsync_directory(path.parent)


# ── Gate, fast-forward, rollback ──────────────────────────────────────


@dataclasses.dataclass(frozen=True)
class GateResult:
    argv: tuple[str, ...]
    exit_code: int
    log_path: pathlib.Path | None
    output: str

    @property
    def passed(self) -> bool:
        return self.exit_code == 0


def run_gate(
    plan: DeployPlan,
    run: CommandRunner = run_command,
    *,
    log_path: pathlib.Path | None = None,
    echo: bool = False,
) -> GateResult:
    """Run ``pre_restart_check.py`` in the deployed tree, pinned to the target."""
    argv = build_gate_argv(plan.repo, plan.python, plan.target)
    result = run(argv, cwd=plan.repo, timeout=GATE_TIMEOUT_S)
    output = "\n".join(part for part in (result.stdout.strip(), result.stderr.strip()) if part)
    if echo:
        if output:
            print(output)
        print(f"gate exit code: {result.returncode}")
    if log_path is not None:
        _write_private(log_path, output + f"\n[exit {result.returncode}]\n")
    return GateResult(tuple(argv), result.returncode, log_path, output)


def _hidden_index_paths(git: Git) -> tuple[tuple[str, ...] | None, str | None]:
    """Tracked paths hidden by assume-unchanged or skip-worktree flags.

    Both flags make ``git status`` and ``git diff`` ignore the working-tree
    content.  A patch captured under either flag can be empty while a real
    operator edit exists, and ``reset --hard`` would then discard that edit.
    ``None`` is an unverifiable index, not an empty one.
    """
    probe = git.exec("ls-files", "-v")
    if probe.returncode != 0:
        detail = probe.stderr.strip() or f"exit {probe.returncode}"
        return None, (
            f"could not inspect assume-unchanged or skip-worktree entries ({detail})"
        )
    hidden: list[str] = []
    for line in probe.stdout.splitlines():
        if len(line) >= 3 and line[0] in ("h", "s", "S"):
            hidden.append(line[2:])
    return tuple(hidden), None


def _capture_local_delta(plan: DeployPlan, git: Git) -> tuple[int, str]:
    """Capture the delta and return its size plus the digest of the exact diff bytes."""
    hidden, index_problem = _hidden_index_paths(git)
    if index_problem:
        raise SelfDeployError(
            f"{index_problem}; refusing to capture a delta that may omit edits"
        )
    if hidden:
        raise SelfDeployError(
            "assume-unchanged or skip-worktree tracked path(s) hide changes: "
            + ", ".join(hidden[:5])
            + "; refusing to capture a delta that may omit them"
        )
    # ``--no-textconv --no-ext-diff``: a configured converter can hide an edit
    # (or make the patch unrestorable); the capture must be the real tree delta.
    result = git.exec(
        "diff",
        "--binary",
        "--no-textconv",
        "--no-ext-diff",
        "--no-color",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "HEAD",
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise SelfDeployError(f"could not capture the local delta: {detail}")
    raw = result.stdout_bytes if result.stdout_bytes is not None else result.stdout.encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    if not raw:
        return 0, digest
    _write_private_bytes(plan.patch_path, raw)
    return len(raw), digest


def capture_local_delta(plan: DeployPlan, git: Git) -> int:
    """Save tracked-but-uncommitted changes so a rollback can put them back.

    ``git reset --hard`` restores the previous commit but discards the
    operator's local delta (notably ``config/global.settings.yaml``).  The
    binary patch is captured before the fast-forward and re-applied after the
    reset; untracked files are untouched by both operations.
    """
    return _capture_local_delta(plan, git)[0]


@dataclasses.dataclass(frozen=True)
class RollbackResult:
    """The outcome of a recovery attempt; ``refused`` means no reset was run."""

    reset_code: int
    head: str
    head_matches_previous: bool
    patch_applied: bool | None
    detail: str
    refused: bool = False


def _rollback_summary(plan: DeployPlan, result: RollbackResult) -> str:
    """One clear line about what a rollback did, or why it did not reset."""
    if result.refused:
        return (
            f"rollback refused: {result.detail}; checkout left at "
            f"{result.head[:12] or 'unknown'} (nothing was reset)"
        )
    return (
        f"checkout restored to {result.head[:12] or plan.previous[:12]}; "
        f"local delta re-applied: {result.patch_applied}"
    )


def _untracked_paths_the_reset_would_destroy(
    spec: "ExecutionSpec", git: Git
) -> tuple[tuple[str, ...] | None, str]:
    """Untracked or ignored paths restoring *previous* would overwrite.

    ``git reset --hard`` writes the previous tree over whatever occupies its
    paths.  ``git status`` hides ignored files, and the tracked/index checks see
    neither shape, so both lists come from ``git ls-files`` and are compared
    with the previous tree on whole path components.  A file at a path the
    previous commit tracks, a file where that tree needs a directory, and a
    file inside a path the previous tree tracks as a file all count.
    Returns ``(paths, refusal_detail)``; empty paths with no detail means safe.
    """
    tree_probe = git.exec("ls-tree", "-r", "-z", "--name-only", spec.previous)
    if tree_probe.returncode != 0:
        detail = tree_probe.stderr.strip() or f"exit {tree_probe.returncode}"
        return None, (
            f"could not inspect the previous tree ({detail}); refusing destructive recovery"
        )
    tracked = {path for path in tree_probe.stdout.split("\0") if path}
    tracked_directories: set[str] = set()
    for path in tracked:
        parts = path.split("/")
        for index in range(1, len(parts)):
            tracked_directories.add("/".join(parts[:index]))

    candidates: set[str] = set()
    for arguments in (
        ("ls-files", "--others", "--exclude-standard", "-z"),
        ("ls-files", "--others", "--ignored", "--exclude-standard", "-z"),
    ):
        probe = git.exec(*arguments)
        if probe.returncode != 0:
            detail = probe.stderr.strip() or f"exit {probe.returncode}"
            return None, (
                f"could not inspect untracked or ignored paths ({detail}); "
                "refusing destructive recovery"
            )
        candidates.update(path for path in probe.stdout.split("\0") if path)

    destroyed: list[str] = []
    for candidate in sorted(candidates):
        normalized = candidate.rstrip("/")
        if not normalized:
            continue
        parts = normalized.split("/")
        if (
            normalized in tracked
            or normalized in tracked_directories
            or any("/".join(parts[:index]) in tracked for index in range(1, len(parts)))
        ):
            destroyed.append(normalized)
    return tuple(destroyed), ""


def _snapshot_reset_refusal(
    spec: "ExecutionSpec",
    git: Git,
    *,
    expected_delta_bytes: int,
    expected_delta_sha256: str | None,
) -> tuple[str, str]:
    """Prove the checkout still matches the captured deployment state.

    ``git reset --hard`` destroys the working tree and the index.  The
    deployment captured the tree at *previous* and then fast-forwarded it to
    *target*, so a safe rollback must find the captured patch unchanged, one of
    those two commits at HEAD, an index that still matches HEAD, a tracked
    working-tree delta identical to the captured snapshot, and no
    untracked/ignored content the reset would overwrite.  Any other state may
    contain an operator edit made after the capture (for example during the
    health retries) or a replaced capture; the reset would silently restore
    something else, so the rollback refuses instead.  Returns
    ``(current_head, refusal_detail)``; an empty detail means the reset is safe.
    """
    head_probe = git.exec("rev-parse", "HEAD")
    head = head_probe.stdout.strip() if head_probe.returncode == 0 else ""
    if head_probe.returncode != 0:
        detail = head_probe.stderr.strip() or f"exit {head_probe.returncode}"
        return head, f"could not read HEAD before resetting ({detail}); refusing destructive recovery"
    if head not in (spec.previous, spec.target):
        return head, (
            f"HEAD {head[:12]} is neither the previous commit {spec.previous[:12]} nor the "
            f"target {spec.target[:12]}; refusing to reset over an unexpected checkout"
        )
    hidden, index_problem = _hidden_index_paths(git)
    if index_problem:
        return head, f"{index_problem}; refusing destructive recovery"
    if hidden:
        shown = ", ".join(hidden[:5])
        more = f" (+{len(hidden) - 5} more)" if len(hidden) > 5 else ""
        return head, (
            f"assume-unchanged or skip-worktree tracked path(s) hide changes from the "
            f"captured snapshot: {shown}{more}; refusing destructive recovery"
        )

    index_probe = git.exec("diff", "--cached", "--name-only", "--no-renames")
    if index_probe.returncode != 0:
        detail = index_probe.stderr.strip() or f"exit {index_probe.returncode}"
        return head, (
            f"could not inspect the index before resetting ({detail}); refusing destructive recovery"
        )
    staged = [line for line in index_probe.stdout.splitlines() if line]
    if staged:
        shown = ", ".join(staged[:5])
        more = f" (+{len(staged) - 5} more)" if len(staged) > 5 else ""
        return head, (
            f"the index holds staged change(s) not in the captured snapshot: {shown}{more}; "
            "refusing to reset over them"
        )
    unmerged_probe = git.exec("ls-files", "--unmerged")
    if unmerged_probe.returncode != 0:
        detail = unmerged_probe.stderr.strip() or f"exit {unmerged_probe.returncode}"
        return head, (
            f"could not inspect unmerged index entries ({detail}); refusing destructive recovery"
        )
    unmerged = [line for line in unmerged_probe.stdout.splitlines() if line]
    if unmerged:
        return head, (
            f"the index holds {len(unmerged)} unmerged entry/entries not in the captured "
            "snapshot; refusing to reset over them"
        )

    destroyed, path_refusal = _untracked_paths_the_reset_would_destroy(spec, git)
    if path_refusal:
        return head, path_refusal
    if destroyed:
        shown = ", ".join(destroyed[:5])
        more = f" (+{len(destroyed) - 5} more)" if len(destroyed) > 5 else ""
        return head, (
            f"restoring {spec.previous[:12]} would overwrite untracked or ignored "
            f"path(s): {shown}{more}; refusing destructive recovery"
        )

    expected_sha = expected_delta_sha256
    if expected_sha is None:
        if expected_delta_bytes > 0:
            return head, (
                "no captured delta digest was recorded, so the current tracked delta cannot "
                "be proven unchanged; refusing destructive recovery"
            )
        expected_sha = hashlib.sha256(b"").hexdigest()

    patch_path = pathlib.Path(spec.patch_path)
    if expected_delta_bytes > 0:
        try:
            captured_patch = patch_path.read_bytes()
        except OSError as exc:
            return head, (
                f"the captured local delta at {patch_path} cannot be read ({exc}); "
                "refusing destructive recovery"
            )
        if len(captured_patch) != expected_delta_bytes:
            return head, (
                f"the captured local delta at {patch_path} changed size (recorded "
                f"{expected_delta_bytes} bytes, found {len(captured_patch)}); refusing "
                "destructive recovery"
            )
        patch_sha = hashlib.sha256(captured_patch).hexdigest()
        if patch_sha != expected_sha:
            return head, (
                f"the captured local delta at {patch_path} changed after capture (recorded "
                f"{expected_sha[:12]}, found {patch_sha[:12]}); refusing destructive recovery"
            )
    else:
        try:
            unexpected_patch_size = patch_path.stat().st_size
        except FileNotFoundError:
            unexpected_patch_size = 0
        except OSError as exc:
            return head, (
                f"could not inspect the local-delta path {patch_path} ({exc}); refusing "
                "destructive recovery"
            )
        if unexpected_patch_size:
            return head, (
                f"the state records no local delta but {patch_path} contains "
                f"{unexpected_patch_size} bytes; refusing destructive recovery"
            )

    diff_probe = git.exec(
        "diff",
        "--binary",
        "--no-textconv",
        "--no-ext-diff",
        "--no-color",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "HEAD",
    )
    if diff_probe.returncode != 0:
        detail = diff_probe.stderr.strip() or f"exit {diff_probe.returncode}"
        return head, (
            f"could not inspect the current tracked delta ({detail}); refusing destructive recovery"
        )
    diff_bytes = (
        diff_probe.stdout_bytes
        if diff_probe.stdout_bytes is not None
        else diff_probe.stdout.encode("utf-8")
    )
    current_sha = hashlib.sha256(diff_bytes).hexdigest()
    if current_sha != expected_sha:
        return head, (
            f"the current tracked delta changed after capture (captured {expected_sha[:12]}, "
            f"found {current_sha[:12]}); refusing to reset over the newer edits"
        )
    return head, ""


def rollback(
    spec: "ExecutionSpec",
    git: Git,
    *,
    expected_delta_bytes: int = 0,
    expected_delta_sha256: str | None = None,
) -> RollbackResult:
    """Return the checkout to *previous* and restore the captured local delta.

    *expected_delta_bytes* is the size the state file recorded for the capture.
    A positive size means the patch must exist and apply: a deleted or emptied
    patch is a lost delta, not "nothing to restore", and must not be reported as
    a completed rollback.  *expected_delta_sha256* is the digest recorded for
    the same capture; the reset is refused when the patch's size or digest does
    not match it, or when HEAD, the index or the current tracked delta no longer
    match that captured state.  A refusal changes nothing on disk:
    ``reset_code`` is ``-1``, ``patch_applied`` stays ``None`` and ``refused``
    is true.
    """
    head_before, refusal = _snapshot_reset_refusal(
        spec,
        git,
        expected_delta_bytes=expected_delta_bytes,
        expected_delta_sha256=expected_delta_sha256,
    )
    if refusal:
        return RollbackResult(
            reset_code=-1,
            head=head_before,
            head_matches_previous=head_before == spec.previous,
            patch_applied=None,
            detail=refusal,
            refused=True,
        )
    reset = git.exec("reset", "--hard", spec.previous)
    patch_path = pathlib.Path(spec.patch_path)
    patch_applied: bool | None = None
    detail_parts: list[str] = []
    if reset.returncode != 0:
        detail_parts.append(reset.stderr.strip() or f"reset exit {reset.returncode}")
    if (
        expected_delta_bytes > 0
        and patch_path.is_file()
        and patch_path.stat().st_size > 0
    ):
        applied = git.exec(
            "apply", "--binary", "--whitespace=nowarn", str(patch_path)
        )
        patch_applied = applied.returncode == 0
        if not patch_applied:
            detail_parts.append(
                applied.stderr.strip() or f"patch apply exit {applied.returncode}"
            )
    elif expected_delta_bytes > 0:
        patch_applied = False
        detail_parts.append(
            f"the recorded local delta ({expected_delta_bytes} bytes) is missing or "
            f"empty at {patch_path}"
        )
    else:
        detail_parts.append("no local-delta patch to re-apply")

    head_probe = git.exec("rev-parse", "HEAD")
    head = head_probe.stdout.strip() if head_probe.returncode == 0 else ""
    return RollbackResult(
        reset_code=reset.returncode,
        head=head,
        head_matches_previous=head == spec.previous,
        patch_applied=patch_applied,
        detail="; ".join(part for part in detail_parts if part),
    )


# ── Planning and the in-process half ──────────────────────────────────


def resolve_repo(value: str | None) -> pathlib.Path:
    if value:
        return pathlib.Path(value).expanduser().resolve()
    return pathlib.Path(__file__).resolve().parent.parent


def resolve_state_path(value: str | None, repo: pathlib.Path) -> pathlib.Path:
    if value:
        return pathlib.Path(value).expanduser().resolve()
    return repo / DEFAULT_STATE_RELATIVE


def make_plan(
    facts: RepoFacts,
    args: argparse.Namespace,
    *,
    run_id: str,
) -> DeployPlan:
    repo = facts.repo
    state_path = resolve_state_path(getattr(args, "state_file", None), repo)
    state_directory = state_path.parent
    user, group = _user_and_group()
    python = getattr(args, "python", None) or default_python(repo)
    return DeployPlan(
        repo=repo,
        unit=args.unit,
        transient_unit=getattr(args, "transient_unit", DEFAULT_TRANSIENT_UNIT),
        previous=facts.head,
        target=facts.target,
        origin_main=facts.origin_main,
        branch=facts.branch,
        run_id=run_id,
        delay_s=getattr(args, "delay", DEFAULT_DELAY_S),
        health_attempts=getattr(args, "health_attempts", DEFAULT_HEALTH_ATTEMPTS),
        health_interval_s=getattr(args, "health_interval", DEFAULT_HEALTH_INTERVAL_S),
        python=python,
        script=repo / "scripts" / "self_deploy.py",
        gate_script=repo / "scripts" / "pre_restart_check.py",
        verifier=repo / "scripts" / "verify_post_restart.py",
        state_path=state_path,
        patch_path=state_directory / f"local-delta-{run_id}.patch",
        gate_log=state_directory / f"gate-{run_id}.log",
        user=user,
        group=group,
        systemd_run=_pin_executable("systemd-run"),
        systemctl=_pin_executable("systemctl"),
    )


def new_run_id(target: str) -> str:
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{stamp}-{target[:12]}-{uuid.uuid4().hex[:6]}"


def describe_plan(plan: DeployPlan) -> str:
    return (
        f"repo:        {plan.repo}\n"
        f"unit:        {plan.unit} (transient: {plan.transient_unit})\n"
        f"checkout:    {plan.previous[:12]} -> {plan.target[:12]} "
        f"(origin/main {plan.origin_main[:12]}, branch {plan.branch or 'detached'})\n"
        f"gate:        {plan.gate_script} --expect-head {plan.target[:12]}\n"
        f"state:       {plan.state_path}\n"
        f"local delta: {plan.patch_path}\n"
        f"restart:     detached, +{plan.delay_s}s, health {plan.health_attempts}x/"
        f"{plan.health_interval_s}s, rollback to {plan.previous[:12]}"
    )


def print_dry_run(plan: DeployPlan) -> None:
    print("DRY RUN — nothing below is executed.")
    print(describe_plan(plan))
    print("\nwould fast-forward:")
    print(f"  git -C {plan.repo} merge --ff-only {plan.target}")
    print("\nwould run the pre-restart gate in the deployed tree:")
    print("  " + " ".join(build_gate_argv(plan.repo, plan.python, plan.target)))
    print("\nwould schedule the detached restart (the only path that restarts):")
    for argv in (build_transient_argv(plan),):
        print("  " + " ".join(argv))
    print("\nThe real run captures the local delta first, records the plan in the state "
          "file, fast-forwards, gates, and only then schedules.")


def _record_base(plan: DeployPlan) -> dict:
    return {
        "run_id": plan.run_id,
        "unit": plan.unit,
        "repo": str(plan.repo),
        "branch": plan.branch,
        "previous_commit": plan.previous,
        "target_commit": plan.target,
        "origin_main": plan.origin_main,
        "transient_unit": plan.transient_unit,
        "delay_s": plan.delay_s,
        "created_at": utc_now(),
        "status": "planned",
        "gate": None,
        "local_delta": None,
        "scheduled": None,
        "execution": None,
    }


def _prepare(args: argparse.Namespace, run: CommandRunner) -> tuple[RepoFacts, DeployPlan]:
    repo = resolve_repo(args.repo)
    facts = collect_repo_facts(repo, intended=args.commit, run=run)
    plan = make_plan(facts, args, run_id=new_run_id(facts.target))
    validate_preconditions(facts, deployment_code_paths(repo))
    check_environment(plan, run)
    return facts, plan


def cmd_preflight(args: argparse.Namespace, run: CommandRunner = run_command) -> int:
    """Prove the environment and gate the tree when it is at main.

    No checkout, state or service is changed; the only write is the git fetch
    that refreshes the origin/main ref, which the gate itself also performs.
    """
    repo = resolve_repo(args.repo)
    print(f"Self-deploy preflight for {repo}")
    facts = collect_repo_facts(repo, intended=args.commit, run=run)
    plan = make_plan(facts, args, run_id=new_run_id(facts.target))
    validate_preconditions(
        facts, deployment_code_paths(repo), allow_already_at_target=True
    )
    check_environment(plan, run)

    print(
        f"checkout:    {facts.head[:12]} on {facts.branch or 'detached HEAD'}; "
        f"origin/main {facts.origin_main[:12]}"
    )
    print(f"unit:        {plan.unit} runs from {repo}")
    print("environment: deployment tree, loaded unit, sudo and no pending transient unit — OK")
    if facts.head != facts.target:
        raise Refusal(
            "not_on_origin_main",
            f"the checkout is not on origin/main ({facts.head[:12]} != {facts.target[:12]}); "
            "preflight refuses to grade a tree that would not be deployed. `run` fast-forwards "
            "first and re-runs the gate in the deployed tree with --expect-head",
        )

    print("\nrunning the pre-restart gate in this tree (pinned to the target):")
    gate = run_gate(plan, run, echo=True)
    if not gate.passed:
        print("preflight: gate failed; run would refuse before scheduling anything.")
        return EXIT_REFUSED
    origin_now = fetch_origin_main(repo, run)
    if origin_now != plan.target:
        raise Refusal(
            "origin_main_moved",
            f"origin/main moved from {plan.target[:12]} to {origin_now[:12]} while the gate "
            "ran; re-run preflight against the new tip",
        )
    print("preflight: OK — `run` would capture the delta, fast-forward (no-op here), gate again "
          "and schedule the detached restart.")
    return EXIT_OK


def cmd_run(args: argparse.Namespace, run: CommandRunner = run_command) -> int:
    """Gate in the deployed tree, fast-forward, then schedule the detached unit."""
    repo = resolve_repo(args.repo)
    store = StateStore(resolve_state_path(args.state_file, repo))

    # The dry run is deliberately write-free: no lock file, no state, no git
    # mutation, no systemd submission.
    if args.dry_run:
        _, plan = _prepare(args, run)
        print_dry_run(plan)
        return EXIT_OK

    with locked_checkout(repo), store.locked():
        # Re-read inside the lock: the preview and the mutation must not be
        # separated by someone else's fetch, checkout or commit.
        _, plan = _prepare(args, run)
        if not plan.script.is_file():
            raise Refusal(
                "worker_script_missing",
                f"{plan.script} does not exist, so the transient unit could not run; "
                "deploy a main commit that contains this tool first",
            )
        if not plan.gate_script.is_file() or not plan.verifier.is_file():
            raise Refusal(
                "deployment_tooling_missing",
                f"the deployed tree lacks {plan.gate_script.name} or {plan.verifier.name}; "
                "this is not a tree this tool can verify",
            )
        target_missing: list[str] = []
        target_git = Git(repo, run)
        for required in (plan.script, plan.gate_script, plan.verifier):
            relative = required.relative_to(repo).as_posix()
            if target_git.exec("cat-file", "-e", f"{plan.target}:{relative}").returncode != 0:
                target_missing.append(relative)
        if target_missing:
            raise Refusal(
                "deployment_tooling_missing",
                f"target {plan.target[:12]} does not contain {', '.join(target_missing)}; "
                "the timer would launch a missing worker or verifier, so nothing was "
                "fast-forwarded",
                {"missing": target_missing, "target": plan.target},
            )
        hidden, index_problem = _hidden_index_paths(target_git)
        if index_problem:
            raise Refusal(
                "hidden_index_unverifiable",
                f"{index_problem}; the local delta cannot be captured or restored safely",
            )
        if hidden:
            shown = ", ".join(hidden[:5])
            more = f" (+{len(hidden) - 5} more)" if len(hidden) > 5 else ""
            raise Refusal(
                "assume_unchanged_tracked",
                f"assume-unchanged or skip-worktree tracked path(s) hide local changes: "
                f"{shown}{more}; clear the flags (git update-index --no-assume-unchanged) "
                "before deploying",
                {"paths": list(hidden[:20])},
            )

        print("Plan (nothing has changed yet):")
        print(describe_plan(plan))
        print()

        store.append(_record_base(plan))
        try:
            delta_bytes, delta_sha256 = _capture_local_delta(plan, Git(repo, run))
        except SelfDeployError as exc:
            store.update(
                plan.run_id,
                status="capture_failed",
                finished_at=utc_now(),
                detail=str(exc),
            )
            raise
        store.update(
            plan.run_id,
            local_delta={
                "path": str(plan.patch_path),
                "bytes": delta_bytes,
                "sha256": delta_sha256,
            },
        )

        try:
            fast_forward = Git(repo, run).exec(*build_merge_argv(plan.target))
            head_after = Git(repo, run).exec("rev-parse", "HEAD")
        except BaseException:
            # Ctrl-C during the merge or its HEAD probe must not leave the
            # checkout advanced with nothing scheduled and no rollback path.
            _restore_before_schedule(
                plan,
                store,
                run,
                delta_bytes,
                expected_delta_sha256=delta_sha256,
                detail="interrupted during the fast-forward",
            )
            raise
        head_value = head_after.stdout.strip() if head_after.returncode == 0 else ""
        if fast_forward.returncode != 0 or head_value != plan.target:
            detail = fast_forward.stderr.strip() or fast_forward.stdout.strip()
            rollback_result = rollback(
                _execution_spec(plan),
                Git(repo, run),
                expected_delta_bytes=delta_bytes,
                expected_delta_sha256=delta_sha256,
            )
            store.update(
                plan.run_id,
                status="fast_forward_failed",
                finished_at=utc_now(),
                fast_forward={"exit_code": fast_forward.returncode, "head": head_value, "detail": detail},
                rollback=dataclasses.asdict(rollback_result),
            )
            raise Refusal(
                "fast_forward_failed",
                f"fast-forward to {plan.target[:12]} failed: {detail or 'HEAD did not move'}; "
                f"{_rollback_summary(plan, rollback_result)}",
            )

        try:
            gate = run_gate(plan, run, log_path=plan.gate_log)
            store.update(
                plan.run_id,
                gate={"exit_code": gate.exit_code, "log": str(plan.gate_log), "passed": gate.passed},
            )
        except BaseException:
            # Ctrl-C or an error writing the gate log would otherwise exit with
            # the checkout advanced, nothing scheduled and a retry refused as
            # already_at_target.  Restore the previous tree and the delta first.
            rollback_result = rollback(
                _execution_spec(plan),
                Git(repo, run),
                expected_delta_bytes=delta_bytes,
                expected_delta_sha256=delta_sha256,
            )
            store.update(
                plan.run_id,
                status="gate_interrupted",
                finished_at=utc_now(),
                detail="the gate was interrupted before it produced a verdict",
                rollback=dataclasses.asdict(rollback_result),
            )
            print(f"gate interrupted; {_rollback_summary(plan, rollback_result)}")
            raise
        if not gate.passed:
            rollback_result = rollback(
                _execution_spec(plan),
                Git(repo, run),
                expected_delta_bytes=delta_bytes,
                expected_delta_sha256=delta_sha256,
            )
            store.update(
                plan.run_id,
                status="gate_failed",
                finished_at=utc_now(),
                rollback=dataclasses.asdict(rollback_result),
            )
            print(f"gate failed (exit {gate.exit_code}); nothing was scheduled.")
            print(_rollback_summary(plan, rollback_result))
            raise Refusal(
                "gate_failed",
                f"scripts/pre_restart_check.py exited {gate.exit_code} in the deployed tree; "
                f"see {plan.gate_log}",
            )

        # Fetch again rather than trusting the gate's best-effort fetch: if main
        # moved while the gate ran, the commit just gated is no longer the tip.
        try:
            origin_value = fetch_origin_main(repo, run)
        except Refusal as exc:
            rollback_result = rollback(
                _execution_spec(plan),
                Git(repo, run),
                expected_delta_bytes=delta_bytes,
                expected_delta_sha256=delta_sha256,
            )
            store.update(
                plan.run_id,
                status="origin_main_unverifiable",
                finished_at=utc_now(),
                detail=exc.message,
                rollback=dataclasses.asdict(rollback_result),
            )
            raise
        except BaseException:
            # The ``Refusal`` handler above does not catch Ctrl-C; without this
            # the process exits with the checkout advanced, nothing scheduled
            # and a retry refused as already_at_target.
            _restore_before_schedule(
                plan,
                store,
                run,
                delta_bytes,
                expected_delta_sha256=delta_sha256,
                detail="interrupted during the post-gate fetch",
            )
            raise
        if origin_value != plan.target:
            rollback_result = rollback(
                _execution_spec(plan),
                Git(repo, run),
                expected_delta_bytes=delta_bytes,
                expected_delta_sha256=delta_sha256,
            )
            store.update(
                plan.run_id,
                status="origin_main_moved",
                finished_at=utc_now(),
                origin_main_now=origin_value,
                rollback=dataclasses.asdict(rollback_result),
            )
            raise Refusal(
                "origin_main_moved",
                f"origin/main moved from {plan.target[:12]} to {origin_value[:12] or 'unknown'} "
                "while the gate ran; the gated commit is no longer the reviewed tip. Re-run.",
            )

        try:
            store.update(plan.run_id, status="gated")
            argv = build_transient_argv(plan)
            print("Scheduling the detached restart now (it fires after the delay, not inline):")
            print("  " + " ".join(argv))
            store.update(
                plan.run_id,
                status="scheduled",
                scheduled={"at": utc_now(), "exit_code": None, "argv": argv},
            )
        except BaseException:
            # The unit has not been submitted yet, so no timer exists to fire
            # and the advanced checkout must be restored like any other aborted
            # run.  An interrupt inside ``run(argv)`` below is deliberately not
            # handled here: the submission may already have happened.
            _restore_before_schedule(
                plan,
                store,
                run,
                delta_bytes,
                expected_delta_sha256=delta_sha256,
                detail="interrupted before the transient unit was submitted",
            )
            raise
        scheduled = run(argv, cwd=plan.repo, timeout=SCHEDULE_TIMEOUT_S)
        if scheduled.returncode != 0:
            detail = scheduled.stderr.strip() or scheduled.stdout.strip() or f"exit {scheduled.returncode}"
            observation, observed = _transient_unit_observation(plan, run)
            # A timeout does not prove the request was not accepted: systemd may
            # have created the timer before the client stopped waiting.  Even an
            # absent unit now can be created by a request still in flight, so a
            # timed-out submission is always uncertain.  A different nonzero
            # result may be rolled back only after proving both units are absent
            # and inactive; otherwise no destructive rollback is safe.
            uncertain = scheduled.returncode == 124 or observation is not False
            if uncertain:
                submission = (
                    "unverifiable"
                    if observation is None
                    else "present"
                    if observation is True
                    else "unknown"
                )
                store.update(
                    plan.run_id,
                    status="schedule_uncertain",
                    finished_at=utc_now(),
                    detail=(
                        "systemd-run did not return a definitive refusal; the transient "
                        "unit may have been submitted"
                    ),
                    scheduled={
                        "at": utc_now(),
                        "exit_code": scheduled.returncode,
                        "detail": detail,
                        "argv": argv,
                        "submission": submission,
                        "observation": observed,
                    },
                    rollback=None,
                )
                raise SelfDeployError(
                    f"systemd-run {'timed out' if scheduled.returncode == 124 else 'failed'} "
                    f"and the submission is uncertain ({submission}): {detail}. The checkout "
                    f"was left on the target and no rollback was attempted; inspect "
                    f"`systemctl status {plan.transient_unit}` before retrying"
                )
            rollback_result = rollback(
                _execution_spec(plan),
                Git(repo, run),
                expected_delta_bytes=delta_bytes,
                expected_delta_sha256=delta_sha256,
            )
            store.update(
                plan.run_id,
                status="schedule_failed",
                finished_at=utc_now(),
                scheduled={"exit_code": scheduled.returncode, "detail": detail},
                rollback=dataclasses.asdict(rollback_result),
            )
            raise SelfDeployError(
                f"systemd-run refused the transient unit: {detail}; "
                f"{_rollback_summary(plan, rollback_result)} and nothing will restart"
            )

        store.update(
            plan.run_id,
            scheduled={"at": utc_now(), "exit_code": scheduled.returncode, "argv": argv},
        )
        print()
        print(
            f"SCHEDULED: {plan.transient_unit} will restart {plan.unit} in {plan.delay_s}s, "
            f"then poll `{plan.verifier.name}` {plan.health_attempts}x every "
            f"{plan.health_interval_s}s. On failure it resets to {plan.previous[:12]}, "
            "re-applies the local delta and restarts again."
        )
        print("The outcome is written to the state file; report it in the NEXT run with:")
        print(f"  {plan.python} {plan.script} status --state-file {plan.state_path}")
        return EXIT_OK


# ── The detached half ─────────────────────────────────────────────────


@dataclasses.dataclass(frozen=True)
class ExecutionSpec:
    repo: pathlib.Path
    unit: str
    run_id: str
    previous: str
    target: str
    patch_path: pathlib.Path
    python: str
    verifier: pathlib.Path
    health_attempts: int
    health_interval_s: int
    systemctl: str = ""


@dataclasses.dataclass(frozen=True)
class HealthResult:
    ok: bool
    attempts: tuple[dict, ...]
    last_exit_code: int | None

    def last(self) -> dict:
        return self.attempts[-1] if self.attempts else {}


def _execution_spec(plan: DeployPlan) -> ExecutionSpec:
    return ExecutionSpec(
        repo=plan.repo,
        unit=plan.unit,
        run_id=plan.run_id,
        previous=plan.previous,
        target=plan.target,
        patch_path=plan.patch_path,
        python=plan.python,
        verifier=plan.verifier,
        health_attempts=plan.health_attempts,
        health_interval_s=plan.health_interval_s,
        systemctl=plan.systemctl,
    )


def _restore_before_schedule(
    plan: DeployPlan,
    store: StateStore,
    run: CommandRunner,
    expected_delta_bytes: int,
    *,
    expected_delta_sha256: str | None = None,
    detail: str,
) -> None:
    """Restore the previous checkout when an interruption precedes the submission.

    Nothing was scheduled, so no timer can fire: leaving the tree on the target
    would make the retry refuse as ``already_at_target`` while the service still
    runs the old code.
    """
    rollback_result = rollback(
        _execution_spec(plan),
        Git(plan.repo, run),
        expected_delta_bytes=expected_delta_bytes,
        expected_delta_sha256=expected_delta_sha256,
    )
    store.update(
        plan.run_id,
        status="interrupted_before_schedule",
        finished_at=utc_now(),
        detail=detail,
        rollback=dataclasses.asdict(rollback_result),
    )
    print(f"{detail}; {_rollback_summary(plan, rollback_result)}")


def _transient_unit_observation(
    plan: DeployPlan, run: CommandRunner
) -> tuple[bool | None, dict]:
    """Whether the transient timer or service currently exists.

    ``True`` means a unit is loaded or active, ``False`` means both are absent
    and inactive, and ``None`` means at least one query failed, so absence
    cannot be proven.  A failed submission is only rolled back after ``False``.
    """
    observed: dict[str, dict[str, object]] = {}
    unknown = False
    present = False
    for name in (f"{plan.transient_unit}.timer", f"{plan.transient_unit}.service"):
        for prop in ("LoadState", "ActiveState"):
            result = run(
                ["systemctl", "show", "-p", prop, "--value", name],
                timeout=SYSTEMCTL_TIMEOUT_S,
            )
            value = result.stdout.strip()
            observed[f"{name}:{prop}"] = {
                "returncode": result.returncode,
                "value": value,
                "stderr": result.stderr.strip(),
            }
            if result.returncode != 0:
                unknown = True
                continue
            if prop == "LoadState" and value not in ("", "not-found"):
                present = True
            elif prop == "ActiveState" and value in ACTIVE_UNIT_STATES:
                present = True
    if unknown:
        return None, observed
    return present, observed


def _health_text(value: object, limit: int = 200) -> str:
    """Collapse to one bounded line for the state file (never a whole document)."""
    return " ".join(str(value or "").split())[:limit]


def _health_summary(output: str, exit_code: int) -> dict:
    """Keep the verdict and its skip reasons, never the whole verifier document.

    Exit ``0`` is healthy.  Exit ``2`` (no FAIL, SKIP only) is healthy under
    issue #245 Option A only when the parsed checks document confirms at least
    one SKIP and zero FAIL; a bare exit 2 with non-JSON or empty stdout is not
    proof.  The skipped check names and their cleaned, truncated reasons are
    carried alongside the passed/failed names so the state file explains what
    was not verified.
    """
    summary: dict = {
        "exit_code": exit_code,
        "ok": exit_code == VERIFIER_PASS,
    }
    try:
        document = json.loads(output)
    except (json.JSONDecodeError, TypeError):
        return summary
    if not isinstance(document, dict):
        return summary
    checks = document.get("checks")
    if isinstance(checks, list):
        passed = sum(1 for check in checks if isinstance(check, dict) and check.get("status") == "PASS")
        failed = [
            str(check.get("name") or check.get("check") or "?")
            for check in checks
            if isinstance(check, dict) and check.get("status") == "FAIL"
        ]
        skipped = [
            {
                "name": str(check.get("name") or check.get("check") or "?"),
                "reason": _health_text(check.get("detail") or check.get("reason")),
            }
            for check in checks
            if isinstance(check, dict) and check.get("status") == "SKIP"
        ]
        summary.update({"passed": passed, "failed": failed[:10], "skipped": skipped[:20]})
        if exit_code == VERIFIER_SKIP:
            summary["ok"] = bool(skipped) and not failed
    if isinstance(document.get("deployed_commit"), dict):
        summary["deployed_commit"] = document["deployed_commit"]
    return summary


def poll_health(
    spec: ExecutionSpec,
    run: CommandRunner = run_command,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> HealthResult:
    """Poll the post-restart verifier and decide whether the deployment is healthy.

    Exit ``0`` (every check passed) is healthy immediately.  Exit ``2`` (no
    FAIL, some checks skipped) is healthy only as the final verdict — issue
    #245 Option A — and only when its parsed checks document actually reports
    at least one SKIP and zero FAIL: an exit 2 with non-JSON stdout or a FAIL
    check is not healthy.  Polling continues through a skip-only attempt so a
    real failure in a later attempt is never masked by an earlier skip.  Exit
    ``1`` (a FAIL) and exit ``3`` (refused) never prove health; an attempt
    ending in either still retries because a freshly started process can be
    catching up, but a failure after a skip-only attempt disqualifies the skip
    as a verdict.
    """
    argv = build_health_argv(spec.repo, spec.python, spec.unit)
    attempts: list[dict] = []
    saw_skip = False
    failure_after_skip = False
    saw_refusal = False
    for attempt in range(1, spec.health_attempts + 1):
        result = run(argv, cwd=spec.repo, timeout=HEALTH_TIMEOUT_S)
        summary = _health_summary(result.stdout, result.returncode)
        summary["attempt"] = attempt
        attempts.append(summary)
        if result.returncode == VERIFIER_PASS:
            return HealthResult(True, tuple(attempts), result.returncode)
        if result.returncode == VERIFIER_SKIP:
            if summary.get("ok") is True:
                saw_skip = True
            elif saw_skip:
                # A malformed or FAIL-bearing exit 2 after a valid skip is not
                # allowed to hide behind that earlier skip.
                failure_after_skip = True
        elif result.returncode == VERIFIER_REFUSED:
            saw_refusal = True
            if saw_skip:
                failure_after_skip = True
        elif saw_skip:
            # Exit 1 (any FAIL) — or an unknown verdict — after an earlier skip.
            failure_after_skip = True
        if attempt < spec.health_attempts:
            sleep(spec.health_interval_s)
    last_attempt = attempts[-1] if attempts else {}
    last_exit_code = last_attempt.get("exit_code")
    skip_only_healthy = (
        last_exit_code == VERIFIER_SKIP
        and last_attempt.get("ok") is True
        and not failure_after_skip
        and not saw_refusal
    )
    return HealthResult(skip_only_healthy, tuple(attempts), last_exit_code)


def _restart(spec: ExecutionSpec, run: CommandRunner) -> CommandResult:
    return run(build_restart_argv(spec.unit, spec.systemctl or None), timeout=RESTART_TIMEOUT_S)


def _restart_job_settled(
    spec: ExecutionSpec,
    run: CommandRunner,
    sleep: Callable[[float], None],
) -> tuple[bool, str, dict]:
    """Wait until systemd no longer lists a job for the restarted unit.

    A timed-out ``systemctl`` client does not cancel the service manager's
    restart job.  Resetting the checkout while that job is still starting the
    target would expose startup to a changing tree.  Completion is proven only
    by an empty job list for the unit; an unreadable list is also unproven.
    """
    observations: list[dict] = []
    id_probe = run(
        ["systemctl", "show", "-p", "Id", "--value", spec.unit],
        timeout=SYSTEMCTL_TIMEOUT_S,
    )
    observations.append(
        {
            "query": "Id",
            "returncode": id_probe.returncode,
            "stdout": id_probe.stdout.strip()[:4000],
            "stderr": id_probe.stderr.strip()[:4000],
        }
    )
    if id_probe.returncode != 0:
        detail = id_probe.stderr.strip() or f"exit {id_probe.returncode}"
        return False, (
            f"could not resolve the canonical unit id for {spec.unit} ({detail}); "
            "destructive recovery would race an unidentifiable systemd job"
        ), {"observations": observations}
    canonical = id_probe.stdout.strip()
    if not canonical:
        return False, (
            f"systemd returned no canonical unit id for {spec.unit}; "
            "destructive recovery would race an unidentifiable systemd job"
        ), {"observations": observations}
    unit_names = {
        spec.unit,
        f"{spec.unit}.service",
        canonical,
        canonical if canonical.endswith(".service") else f"{canonical}.service",
    }
    deadline = time.monotonic() + RESTART_SETTLE_TIMEOUT_S
    while True:
        result = run(
            ["systemctl", "list-jobs", "--no-legend"],
            timeout=SYSTEMCTL_TIMEOUT_S,
        )
        observations.append(
            {
                "returncode": result.returncode,
                "stdout": result.stdout.strip()[:4000],
                "stderr": result.stderr.strip()[:4000],
            }
        )
        if result.returncode != 0:
            detail = result.stderr.strip() or f"exit {result.returncode}"
            return False, (
                f"could not inspect the outstanding restart job ({detail}); "
                "destructive recovery would race systemd"
            ), {"observations": observations}
        pending = [
            line
            for line in result.stdout.splitlines()
            if line.strip() and any(token in unit_names for token in line.split())
        ]
        if not pending:
            return True, "", {"observations": observations}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, (
                f"the restart job for {spec.unit} is still pending: {pending[0].strip()}"
            ), {"observations": observations, "pending": pending[:10]}
        sleep(min(RESTART_SETTLE_INTERVAL_S, remaining))


def _recover(
    spec: ExecutionSpec,
    store: StateStore,
    run: CommandRunner,
    sleep: Callable[[float], None],
    *,
    failed_stage: str,
    first_health: HealthResult | None = None,
    first_restart: CommandResult | None = None,
    extra: Mapping[str, object] | None = None,
) -> int:
    """Roll back to the previous commit, restart it, and prove it is healthy."""
    print(f"{failed_stage}; rolling back to {spec.previous[:12]}")
    existing = store.find(spec.run_id) or {}
    recorded_delta = existing.get("local_delta")
    expected_delta_bytes = (
        int(recorded_delta.get("bytes") or 0) if isinstance(recorded_delta, dict) else 0
    )
    recorded_sha256 = (
        recorded_delta.get("sha256") if isinstance(recorded_delta, dict) else None
    )
    expected_delta_sha256 = (
        recorded_sha256 if isinstance(recorded_sha256, str) and recorded_sha256 else None
    )
    rollback_result = rollback(
        spec,
        Git(spec.repo, run),
        expected_delta_bytes=expected_delta_bytes,
        expected_delta_sha256=expected_delta_sha256,
    )
    # ``patch_applied`` is None when the state recorded no delta to restore;
    # ``rollback`` reports False when a recorded capture is gone or does not
    # apply, and only that complete truth makes the recovery complete.
    delta_restored = not rollback_result.refused and (
        rollback_result.patch_applied is True
        or (expected_delta_bytes == 0 and rollback_result.patch_applied is None)
    )
    recovery_complete = (
        not rollback_result.refused
        and rollback_result.reset_code == 0
        and rollback_result.head_matches_previous
        and delta_restored
    )
    if recovery_complete:
        restart = _restart(spec, run)
        health = poll_health(spec, run, sleep=sleep)
    else:
        # A failed reset, a HEAD that did not return to the previous commit or a
        # delta that could not be restored leaves a partial tree.  Restarting
        # it would put production on that half-restored code and configuration,
        # so leave recovery to the operator and record no second restart.
        restart = None
        health = None
    healthy = (
        recovery_complete
        and restart is not None
        and restart.returncode == 0
        and bool(health and health.ok)
    )
    recovery_recheck: str | None = None
    recovery_state: dict | None = None
    if healthy:
        head_probe = Git(spec.repo, run).exec("rev-parse", "HEAD")
        head_now = head_probe.stdout.strip() if head_probe.returncode == 0 else ""
        hidden_now, hidden_now_problem = _hidden_index_paths(Git(spec.repo, run))
        dirt_now = deployment_code_dirt(spec.repo, run)
        if head_probe.returncode != 0:
            recovery_recheck = (
                "could not re-read HEAD after the recovery health probe: "
                + (head_probe.stderr.strip() or f"exit {head_probe.returncode}")
            )
        elif head_now != spec.previous:
            recovery_recheck = (
                f"HEAD changed from {spec.previous[:12]} to "
                f"{head_now[:12] or 'unknown'} during the recovery health probe"
            )
            recovery_state = {"head": head_now, "expected": spec.previous}
        elif hidden_now_problem:
            recovery_recheck = hidden_now_problem
        elif hidden_now:
            recovery_recheck = (
                "assume-unchanged or skip-worktree tracked path(s) hide changes "
                "during the recovery health probe: " + ", ".join(hidden_now[:5])
            )
            recovery_state = {"paths": list(hidden_now[:20])}
        elif dirt_now is None:
            recovery_recheck = (
                "git status failed after the recovery health probe; cleanliness "
                "cannot be proven"
            )
        elif dirt_now:
            recovery_recheck = (
                "deployment code changed during the recovery health probe: "
                + ", ".join(dirt_now[:5])
            )
            recovery_state = {"paths": list(dirt_now[:20])}
        if recovery_recheck is not None:
            healthy = False
    status = "rolled_back" if healthy else "rollback_failed"
    execution = {
        "started_at": (existing.get("execution") or {}).get("started_at") or utc_now(),
        "finished_at": utc_now(),
        "failed_stage": failed_stage,
        "first_restart": _command_result_state(first_restart) if first_restart else None,
        "first_health": dataclasses.asdict(first_health) if first_health else None,
        "rollback": dataclasses.asdict(rollback_result),
        "rollback_restart": _command_result_state(restart) if restart else None,
        "rollback_health": dataclasses.asdict(health) if health else None,
        "delta_restored": delta_restored,
    }
    if recovery_recheck is not None:
        execution["recovery_recheck"] = recovery_recheck
    if recovery_state is not None:
        execution["recovery_state"] = recovery_state
    execution.update(dict(extra or {}))
    store.update(spec.run_id, status=status, finished_at=utc_now(), execution=execution)
    if rollback_result.refused:
        print(
            f"rollback refused: {rollback_result.detail}; checkout left at "
            f"{rollback_result.head[:12] or 'unknown'}; the newer edits were not overwritten"
        )
        print(f"rollback outcome: {status} (delta restored: {delta_restored})")
    elif not recovery_complete:
        reasons: list[str] = []
        if rollback_result.reset_code != 0:
            reasons.append(f"reset exit {rollback_result.reset_code}")
        if not rollback_result.head_matches_previous:
            reasons.append(f"HEAD is {rollback_result.head[:12] or 'unknown'}, not the previous commit")
        if not delta_restored:
            reasons.append("the local delta was not restored")
        print(
            "rollback incomplete: "
            + "; ".join(reasons or ["recovery could not be proven"])
            + "; not restarting the service, recovery is left to the operator"
        )
        print(f"rollback outcome: {status} (delta restored: {delta_restored})")
    elif recovery_recheck is not None:
        print(
            f"recovery recheck failed: {recovery_recheck}; newer edits were left in place"
        )
        print(f"rollback outcome: {status} (head {rollback_result.head[:12]}, "
              f"restart exit {restart.returncode}, "
              f"health {'ok' if health and health.ok else 'failed'}, "
              f"delta restored: {delta_restored})")
    else:
        print(f"rollback outcome: {status} (head {rollback_result.head[:12]}, "
              f"restart exit {restart.returncode}, "
              f"health {'ok' if health and health.ok else 'failed'}, "
              f"delta restored: {delta_restored})")
    if rollback_result.patch_applied is False:
        print("the captured local delta could not be re-applied; restore it by hand")
    # A completed rollback restored the previous healthy deployment, but the
    # requested deployment still failed: the exit contract says 1, not success.
    return EXIT_REFUSED if status == "rolled_back" else EXIT_ERROR


def cmd_execute(
    args: argparse.Namespace,
    run: CommandRunner = run_command,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """The transient unit's job: restart, verify, roll back on failure."""
    repo = resolve_repo(args.repo)
    store = StateStore(resolve_state_path(args.state_file, repo))
    spec = ExecutionSpec(
        repo=repo,
        unit=args.unit,
        run_id=args.run_id,
        previous=args.previous,
        target=args.target,
        patch_path=pathlib.Path(args.patch).expanduser().resolve(),
        python=args.python or default_python(repo),
        verifier=repo / "scripts" / "verify_post_restart.py",
        health_attempts=args.health_attempts,
        health_interval_s=args.health_interval,
        systemctl=getattr(args, "systemctl", None) or "",
    )
    base = {
        "run_id": spec.run_id,
        "unit": spec.unit,
        "repo": str(repo),
        "branch": "",
        "previous_commit": spec.previous,
        "target_commit": spec.target,
        "origin_main": spec.target,
        "transient_unit": "",
        "delay_s": 0,
        "created_at": utc_now(),
        "status": "executing",
        "gate": None,
        "local_delta": {"path": str(spec.patch_path)},
        "scheduled": None,
        "execution": None,
    }

    with locked_checkout(repo, wait_s=EXECUTE_LOCK_WAIT_S), store.locked(
        wait_s=EXECUTE_LOCK_WAIT_S
    ):
        head_probe = Git(repo, run).exec("rev-parse", "HEAD")
        head = head_probe.stdout.strip() if head_probe.returncode == 0 else ""
        if not spec.verifier.is_file():
            store.update(
                spec.run_id,
                base=base,
                status="failed_before_restart",
                finished_at=utc_now(),
                execution={
                    "started_at": utc_now(),
                    "finished_at": utc_now(),
                    "failed_stage": "verifier_missing",
                    "detail": f"{spec.verifier} is missing; cannot prove health",
                },
            )
            print(f"refusing to restart: {spec.verifier} is missing")
            return EXIT_REFUSED

        if head != spec.target:
            store.update(
                spec.run_id,
                base=base,
                status="failed_before_restart",
                finished_at=utc_now(),
                execution={
                    "started_at": utc_now(),
                    "finished_at": utc_now(),
                    "failed_stage": "head_check",
                    "head": head,
                    "expected": spec.target,
                    "detail": "the checkout is not on the gated commit; refusing to restart",
                },
            )
            print(f"refusing to restart: HEAD {head[:12] or 'unknown'} != gated {spec.target[:12]}")
            return EXIT_REFUSED

        store.update(
            spec.run_id,
            base=base,
            status="executing",
            execution={"started_at": utc_now(), "target_head": head},
        )
        hidden_before, hidden_before_problem = _hidden_index_paths(Git(repo, run))
        if hidden_before_problem:
            store.update(
                spec.run_id,
                base=base,
                status="failed_before_restart",
                finished_at=utc_now(),
                execution={
                    "started_at": utc_now(),
                    "finished_at": utc_now(),
                    "failed_stage": "hidden_index_unverifiable",
                    "detail": hidden_before_problem,
                },
            )
            print(f"refusing to restart: {hidden_before_problem}")
            return EXIT_REFUSED
        if hidden_before:
            shown = ", ".join(hidden_before[:5])
            more = f" (+{len(hidden_before) - 5} more)" if len(hidden_before) > 5 else ""
            detail = (
                "assume-unchanged or skip-worktree tracked path(s) hide changes that "
                f"the gate did not grade: {shown}{more}"
            )
            store.update(
                spec.run_id,
                base=base,
                status="failed_before_restart",
                finished_at=utc_now(),
                execution={
                    "started_at": utc_now(),
                    "finished_at": utc_now(),
                    "failed_stage": "hidden_index",
                    "paths": list(hidden_before[:20]),
                    "detail": detail,
                },
            )
            print(f"refusing to restart: {detail}")
            return EXIT_REFUSED
        dirt = deployment_code_dirt(repo, run)
        if dirt is None:
            store.update(
                spec.run_id,
                base=base,
                status="failed_before_restart",
                finished_at=utc_now(),
                execution={
                    "started_at": utc_now(),
                    "finished_at": utc_now(),
                    "failed_stage": "cleanliness_unverifiable",
                    "detail": (
                        "git status failed; cannot prove app/ and scripts/ are unchanged "
                        "since the gate ran, so a restart could deploy ungated code"
                    ),
                },
            )
            print("refusing to restart: cannot inspect app/ and scripts/ since the gate")
            return EXIT_REFUSED
        if dirt:
            shown = ", ".join(dirt[:5])
            more = f" (+{len(dirt) - 5} more)" if len(dirt) > 5 else ""
            store.update(
                spec.run_id,
                base=base,
                status="failed_before_restart",
                finished_at=utc_now(),
                execution={
                    "started_at": utc_now(),
                    "finished_at": utc_now(),
                    "failed_stage": "dirty_deployment_code",
                    "paths": list(dirt[:20]),
                    "detail": (
                        f"{len(dirt)} deployment-code path(s) changed after the gate: "
                        f"{shown}{more}"
                    ),
                },
            )
            print(f"refusing to restart: deployment code changed after the gate: {shown}{more}")
            return EXIT_REFUSED
        restart = _restart(spec, run)
        if restart.returncode != 0:
            restart_failure = (
                "restart_timed_out" if restart.returncode == 124 else "restart_failed"
            )
            settled, settle_detail, settle_state = _restart_job_settled(
                spec, run, sleep
            )
            if not settled:
                store.update(
                    spec.run_id,
                    status="restart_uncertain",
                    finished_at=utc_now(),
                    detail=settle_detail,
                    execution={
                        "started_at": (
                            store.find(spec.run_id).get("execution") or {}
                        ).get("started_at")
                        or utc_now(),
                        "finished_at": utc_now(),
                        "failed_stage": restart_failure,
                        "detail": settle_detail,
                        "first_restart": _command_result_state(restart),
                        "first_health": None,
                        "restart_job": settle_state,
                        "rollback": None,
                        "rollback_restart": None,
                        "rollback_health": None,
                    },
                )
                print(
                    f"restart outcome uncertain: {settle_detail}; "
                    "no rollback was attempted"
                )
                return EXIT_ERROR
            return _recover(
                spec,
                store,
                run,
                sleep,
                failed_stage=restart_failure,
                first_restart=restart,
                extra={"restart_job": settle_state},
            )

        health = poll_health(spec, run, sleep=sleep)
        if health.ok:
            head_probe = Git(repo, run).exec("rev-parse", "HEAD")
            head_after = head_probe.stdout.strip() if head_probe.returncode == 0 else ""
            hidden_after, hidden_after_problem = _hidden_index_paths(Git(repo, run))
            dirt_after = deployment_code_dirt(repo, run)
            failure_stage: str | None = None
            failure_detail = ""
            failure_extra: dict = {}
            if head_probe.returncode != 0:
                failure_stage = "post_health_head_unverifiable"
                failure_detail = (
                    head_probe.stderr.strip() or f"exit {head_probe.returncode}"
                )
            elif head_after != spec.target:
                failure_stage = "post_health_head_changed"
                failure_detail = (
                    f"HEAD changed from {spec.target[:12]} to "
                    f"{head_after[:12] or 'unknown'} while health was proven"
                )
                failure_extra = {"head": head_after, "expected": spec.target}
            elif hidden_after_problem:
                failure_stage = "post_health_hidden_index_unverifiable"
                failure_detail = hidden_after_problem
            elif hidden_after:
                failure_stage = "post_health_hidden_index"
                failure_detail = (
                    "assume-unchanged or skip-worktree tracked path(s) hide changes: "
                    + ", ".join(hidden_after[:5])
                )
                failure_extra = {"paths": list(hidden_after[:20])}
            elif dirt_after is None:
                failure_stage = "post_health_cleanliness_unverifiable"
                failure_detail = "git status failed after health was proven"
            elif dirt_after:
                failure_stage = "post_health_dirty_deployment_code"
                failure_detail = (
                    "deployment code changed after health was proven: "
                    + ", ".join(dirt_after[:5])
                )
                failure_extra = {"paths": list(dirt_after[:20])}
            if failure_stage is not None:
                store.update(
                    spec.run_id,
                    status="deployment_unverified",
                    finished_at=utc_now(),
                    detail=failure_detail,
                    execution={
                        "started_at": (
                            store.find(spec.run_id).get("execution") or {}
                        ).get("started_at")
                        or utc_now(),
                        "finished_at": utc_now(),
                        "failed_stage": failure_stage,
                        "detail": failure_detail,
                        "first_restart": _command_result_state(restart),
                        "first_health": dataclasses.asdict(health),
                        "rollback": None,
                        "rollback_restart": None,
                        "rollback_health": None,
                        **failure_extra,
                    },
                )
                print(
                    f"not recording deployed: {failure_detail}; the service was restarted "
                    "but the checkout is no longer the gated tree"
                )
                return EXIT_ERROR
            store.update(
                spec.run_id,
                status="deployed",
                finished_at=utc_now(),
                execution={
                    "started_at": (store.find(spec.run_id).get("execution") or {}).get("started_at")
                    or utc_now(),
                    "finished_at": utc_now(),
                    "failed_stage": None,
                    "first_restart": _command_result_state(restart),
                    "first_health": dataclasses.asdict(health),
                    "rollback": None,
                    "rollback_restart": None,
                    "rollback_health": None,
                },
            )
            print(f"deployed: {spec.unit} restarted on {spec.target[:12]} and health passed")
            skipped = health.last().get("skipped") or []
            if skipped:
                names = ", ".join(
                    str(item.get("name", "?")) for item in skipped if isinstance(item, dict)
                )
                print(
                    f"health accepted {len(skipped)} skipped check(s): {names}; "
                    "reasons recorded in the state file"
                )
            return EXIT_OK

        return _recover(
            spec,
            store,
            run,
            sleep,
            failed_stage="health_failed",
            first_restart=restart,
            first_health=health,
        )


# ── Status ────────────────────────────────────────────────────────────


def _print_record(record: dict, *, detail: bool) -> None:
    status = record.get("status", "?")
    print(f"{record.get('run_id', '?')} — {status}")
    if not detail:
        return
    print(
        f"  requested: {record.get('created_at', '?')}  "
        f"{str(record.get('previous_commit', ''))[:12]} -> "
        f"{str(record.get('target_commit', ''))[:12]}  "
        f"(origin/main {str(record.get('origin_main', ''))[:12]})"
    )
    print(f"  unit: {record.get('unit', '?')}  transient: {record.get('transient_unit') or '?'}")
    detail = record.get("detail")
    if detail:
        print(f"  detail: {detail}")
    gate = record.get("gate")
    if isinstance(gate, dict):
        print(f"  gate: exit {gate.get('exit_code')} (passed={gate.get('passed')})  log={gate.get('log')}")
    delta = record.get("local_delta")
    if isinstance(delta, dict):
        print(f"  local delta: {delta.get('bytes', '?')} bytes  {delta.get('path')}")
    scheduled = record.get("scheduled")
    if isinstance(scheduled, dict):
        print(f"  scheduled: {scheduled.get('at', '?')} (exit {scheduled.get('exit_code')})")
    fast_forward = record.get("fast_forward")
    if isinstance(fast_forward, dict):
        print(
            f"  fast-forward: exit {fast_forward.get('exit_code')} head="
            f"{str(fast_forward.get('head', ''))[:12]}  {fast_forward.get('detail', '')}"
        )
    run_rollback = record.get("rollback")
    if isinstance(run_rollback, dict):
        print(
            f"  run rollback: reset={run_rollback.get('reset_code')} "
            f"head={str(run_rollback.get('head', ''))[:12]} "
            f"patch_applied={run_rollback.get('patch_applied')}  "
            f"{run_rollback.get('detail', '')}"
        )
        if run_rollback.get("refused"):
            print("  WARNING: the rollback refused the destructive reset; newer changes stay in place.")
        elif run_rollback.get("patch_applied") is False:
            print("  WARNING: the local delta could not be re-applied; restore it by hand.")
    execution = record.get("execution")
    if isinstance(execution, dict):
        print(
            f"  execution: {execution.get('started_at', '?')} -> "
            f"{execution.get('finished_at', '?')}  failed_stage={execution.get('failed_stage')}"
        )
        health = execution.get("first_health")
        if isinstance(health, dict) and health.get("attempts"):
            states = [str(item.get("exit_code")) for item in health["attempts"]]
            print(f"  health: {len(states)} attempt(s), exits {', '.join(states)}")
            last_attempt = health["attempts"][-1]
            skipped = last_attempt.get("skipped") if isinstance(last_attempt, dict) else None
            for skip in skipped or []:
                if isinstance(skip, dict):
                    print(f"  skipped {skip.get('name', '?')}: {skip.get('reason', '')}")
            deployed_commit = health.get("deployed_commit")
            if isinstance(deployed_commit, dict):
                print(
                    "  deployed commit reported by the verifier: "
                    f"{deployed_commit.get('sha') or deployed_commit}"
                )
        rollback = execution.get("rollback")
        if isinstance(rollback, dict):
            print(
                f"  rollback: reset={rollback.get('reset_code')} "
                f"head={str(rollback.get('head', ''))[:12]} "
                f"patch_applied={rollback.get('patch_applied')}  {rollback.get('detail', '')}"
            )
            if rollback.get("refused"):
                print("  WARNING: the rollback refused the destructive reset; newer changes stay in place.")
            elif rollback.get("patch_applied") is False:
                print("  WARNING: the local delta could not be re-applied; restore it by hand.")
    if status in ("planned", "gated", "scheduled", "executing"):
        print(
            "  outcome not recorded: the transient unit may not have fired yet. "
            f"Check `systemctl status {record.get('transient_unit') or DEFAULT_TRANSIENT_UNIT}` "
            "and the journal; re-run `status` afterwards."
        )


def cmd_status(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    store = StateStore(resolve_state_path(args.state_file, repo))
    document = store.load()
    runs = [record for record in document.get("runs", []) if isinstance(record, dict)]
    if args.json:
        print(json.dumps(document, indent=2, sort_keys=True))
        return EXIT_OK
    print(f"self-deploy state — {store.path}")
    if not runs:
        print("no deploy has been planned from this checkout.")
        return EXIT_OK
    print()
    _print_record(runs[-1], detail=True)
    # ``[-0:]`` is ``[0:]``, so zero needs its own branch: it asks for no
    # previous runs, not every retained one.
    older = runs[:-1][-args.history :] if args.history > 0 else []
    if older:
        print("\nprevious runs (oldest first):")
        for record in older:
            _print_record(record, detail=False)
    return EXIT_OK


# ── CLI ───────────────────────────────────────────────────────────────


def _common_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--repo",
        default=None,
        help="deployment checkout to operate on (default: this script's repository)",
    )
    common.add_argument("--unit", default=DEFAULT_UNIT, help=f"systemd unit (default {DEFAULT_UNIT})")
    common.add_argument(
        "--state-file",
        default=None,
        help=f"state JSON (default: <repo>/{DEFAULT_STATE_RELATIVE})",
    )
    return common


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Deploy a merged origin/main commit through a gated, detached systemd unit.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    common = _common_parser()

    preflight = subparsers.add_parser(
        "preflight",
        parents=[common],
        help="prove the environment and gate this tree (no checkout, state or service change)",
    )
    preflight.add_argument(
        "--commit",
        default=None,
        help="pin the intended commit (must equal origin/main)",
    )

    run = subparsers.add_parser(
        "run",
        parents=[common],
        help="gate in the deployed tree, fast-forward, then schedule the detached restart",
    )
    run.add_argument("--commit", default=None, help="pin the intended commit (must equal origin/main)")
    run.add_argument(
        "--dry-run",
        action="store_true",
        help="print the plan; no checkout, state or service change",
    )
    run.add_argument(
        "--delay",
        type=int,
        default=DEFAULT_DELAY_S,
        help=f"seconds before the detached unit fires (default {DEFAULT_DELAY_S})",
    )
    run.add_argument(
        "--health-attempts",
        type=int,
        default=DEFAULT_HEALTH_ATTEMPTS,
        help=f"post-restart health probes (default {DEFAULT_HEALTH_ATTEMPTS})",
    )
    run.add_argument(
        "--health-interval",
        type=int,
        default=DEFAULT_HEALTH_INTERVAL_S,
        help=f"seconds between health probes (default {DEFAULT_HEALTH_INTERVAL_S})",
    )
    run.add_argument(
        "--transient-unit",
        default=DEFAULT_TRANSIENT_UNIT,
        help=f"transient systemd unit name (default {DEFAULT_TRANSIENT_UNIT})",
    )
    run.add_argument(
        "--python",
        default=None,
        help="interpreter for the gate and the worker (default: the deployed venv)",
    )

    status = subparsers.add_parser(
        "status",
        parents=[common],
        help="report the last planned/executed deploy from the state file",
    )
    status.add_argument("--json", action="store_true", help="print the whole state document")
    status.add_argument(
        "--history",
        type=int,
        default=5,
        help="how many earlier runs to list (default 5)",
    )

    execute = subparsers.add_parser(
        "execute",
        help="internal: restart, verify and roll back (run by the transient unit)",
    )
    execute.add_argument("--repo", required=True)
    execute.add_argument("--unit", required=True)
    execute.add_argument("--state-file", required=True)
    execute.add_argument("--run-id", required=True)
    execute.add_argument("--previous", required=True)
    execute.add_argument("--target", required=True)
    execute.add_argument("--patch", required=True)
    execute.add_argument("--health-attempts", type=int, default=DEFAULT_HEALTH_ATTEMPTS)
    execute.add_argument("--health-interval", type=int, default=DEFAULT_HEALTH_INTERVAL_S)
    execute.add_argument("--python", default=None)
    execute.add_argument("--systemctl", default="")

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    run: CommandRunner = run_command,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "run":
        if args.delay < 1:
            parser.error("--delay must be at least 1 second; the restart is never inline")
        if args.health_attempts < 1:
            parser.error("--health-attempts must be at least 1")
        if args.health_interval < 0:
            parser.error("--health-interval must not be negative")
    if args.command == "execute":
        if args.health_attempts < 1 or args.health_interval < 0:
            parser.error("health attempts/interval out of range")
    if args.command == "status" and args.history < 0:
        parser.error("--history must not be negative")

    try:
        if args.command == "preflight":
            return cmd_preflight(args, run)
        if args.command == "run":
            return cmd_run(args, run)
        if args.command == "status":
            return cmd_status(args)
        if args.command == "execute":
            return cmd_execute(args, run, sleep=sleep)
    except Refusal as refusal:
        print(f"REFUSED [{refusal.reason}]: {refusal.message}", file=sys.stderr)
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {"refused": True, "reason": refusal.reason, "message": refusal.message},
                    indent=2,
                    sort_keys=True,
                )
            )
        return (
            EXIT_PENDING
            if refusal.reason in ("state_locked", "checkout_locked", "deploy_pending")
            else EXIT_REFUSED
        )
    except SelfDeployError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        print(
            "interrupted; a deployment already in progress restores its checkout and is "
            "recorded in the state file",
            file=sys.stderr,
        )
        return 130
    parser.error(f"unknown command {args.command!r}")
    return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
