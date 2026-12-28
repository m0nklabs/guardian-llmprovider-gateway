"""Idle-window maintenance scheduler.

The scheduler owns exactly one privileged capability: stopping the host systemd
units named in ``services_to_stop`` when the idle window opens, and starting
them again when it closes.  That capability is **opt-in** (issue #147) — a
process that boots from the repository config must never inherit authority over
host services, because that config is exactly what smoke tests, staging
instances and throwaway roots copy.

Applied in this order:

1. ``services_control.enabled`` in ``config/global.settings.yaml`` is the
   switch, and it defaults to off.  Absent or ``false`` means the scheduler
   makes **no** ``sudo systemctl`` call at all — not for stop, not for start —
   and logs one informational line per transition saying why it did nothing.
   A value that is not a real YAML boolean (``"maybe"``, ``1``, a list, an
   empty value) raises at construction: a safety switch that silently reads as
   off is not a switch.
2. With the switch on, every configured name is resolved against systemd's unit
   load path *before* anything runs.  A name with no unit file (``not-found``),
   one an administrator masked, or an unresolvable symlink yields a skip line;
   only a loadable unit is acted on — including a template instance
   (``worker@blue.service`` resolved through ``worker@.service``), which systemd
   treats as a real unit.  The lookup is a read-only path scan — no shell, no
   privilege, no ``systemctl`` probe — and it is honest about its limits: a
   ``UnitPath=`` override in ``/etc/systemd/system.conf`` is not modelled, and a
   transient unit (``systemd-run --unit=…``) exists only in the manager's memory,
   so both degrade to ``not-found`` (a skip) rather than to a doomed privileged
   command.
3. The window announcements keep their exact shape.  ``scripts/smoke_boot.py``
   does not treat them as backend-contact markers (issue #150); the skip and
   refusal lines added here deliberately avoid every marker on that list, so
   this change cannot add a false positive of its own.
"""

import asyncio
import dataclasses
import datetime
import logging
import os
import pathlib
import re
import subprocess

import yaml

from app.paths import global_settings_file

logger = logging.getLogger("Scheduler")

#: Wall-clock ceiling for the one privileged command this module runs.  It is
#: an invariant, not a tuning knob: the command runs in a worker thread, so a
#: hung `sudo` must never hold a thread forever.
SYSTEMCTL_TIMEOUT_S = 30

#: Config key holding the authority switch (``services_control.enabled``).
SERVICE_CONTROL_SECTION = "services_control"
SERVICE_CONTROL_FLAG = "enabled"

#: systemd's unit load path, highest precedence first (``systemd.unit(5)``,
#: "Unit load path").  Read-only: a lookup only stats files, so it needs no
#: privilege and starts nothing.  ``UnitPath=`` in ``/etc/systemd/system.conf``
#: is not modelled — see the module docstring for why that is the safe direction.
SYSTEMD_UNIT_SEARCH_PATHS: tuple[str, ...] = (
    "/etc/systemd/system.control",
    "/run/systemd/system.control",
    "/run/systemd/transient",
    "/run/systemd/generator.early",
    "/etc/systemd/system",
    "/etc/systemd/system.attached",
    "/run/systemd/system",
    "/run/systemd/system.attached",
    "/run/systemd/generator",
    "/usr/local/lib/systemd/system",
    "/usr/lib/systemd/system",
    "/lib/systemd/system",
    "/run/systemd/generator.late",
)

#: Suffixes systemd itself accepts in a unit name.  A bare ``caramba-backend``
#: means ``caramba-backend.service``; an explicit suffix is left alone.
UNIT_SUFFIXES: tuple[str, ...] = (
    ".service",
    ".socket",
    ".device",
    ".mount",
    ".automount",
    ".swap",
    ".target",
    ".path",
    ".timer",
    ".slice",
    ".scope",
)

#: A unit name systemd would accept.  ``systemd.unit(5)`` allows ASCII letters,
#: digits, ``:``, ``-``, ``_``, ``.`` and ``\`` in the prefix and imposes no
#: restriction on which of them may come first, so ``_worker.service`` is a
#: valid unit and must reach the executor.  Two characters stay excluded from
#: the first position: ``/`` (no path traversal) and ``-``, which argv parsers
#: read as an option no matter what the name means to systemd.
UNIT_NAME_PATTERN = re.compile(r"[A-Za-z0-9_:.\\][A-Za-z0-9:_.@\\-]{0,255}")

#: Present/past forms used in the log lines.  Kept in one place because
#: ``scripts/smoke_boot.py`` matches ``Stopping service:`` / ``Starting
#: service:`` / ``Successfully stopped`` / ``Successfully started`` as evidence
#: that a unit was really touched (issue #150): a verb typo here would blind
#: that guard, and the historical ``Successfully stoped`` did exactly that.
_ACTION_FORMS = {
    "stop": ("Stopping", "stopped"),
    "start": ("Starting", "started"),
}


def action_forms(action: str) -> tuple[str, str]:
    """Return ``(present_participle, past_participle)`` for a systemctl action."""
    return _ACTION_FORMS.get(action, (f"{action.capitalize()}ing", f"{action}ed"))


@dataclasses.dataclass(frozen=True)
class HostUnit:
    """Outcome of a read-only unit lookup.  Nothing is touched by finding it."""

    #: The normalized unit name (``name.service``), or the stripped raw name
    #: when the raw value was unusable.
    name: str
    #: ``found`` (a unit file), ``masked`` (a ``/dev/null`` symlink — present by
    #: an administrator's explicit decision), ``missing`` (``not-found``) or
    #: ``invalid`` (not a name systemd would accept).
    state: str
    #: The path that decided the state, when there was one.
    path: pathlib.Path | None = None


def normalize_unit_name(raw_name: str) -> str:
    """Append ``.service`` unless *raw_name* already carries a unit suffix."""
    name = str(raw_name).strip()
    return name if name.endswith(UNIT_SUFFIXES) else f"{name}.service"


def template_unit_name(unit: str) -> str | None:
    """Return the ``name@.suffix`` template that would instantiate *unit*.

    systemd resolves an instance name (``worker@blue.service``) through its
    template (``worker@.service``) when no literal file matches
    (``systemd.unit(5)``, "Instantiated units").  The template itself
    (``worker@.service``) and non-instance names answer ``None`` — there is
    nothing to fall back to.
    """
    suffix = next((s for s in UNIT_SUFFIXES if unit.endswith(s)), None)
    if suffix is None:
        return None
    prefix, separator, instance = unit[: -len(suffix)].rpartition("@")
    if not separator or not instance:
        return None
    return f"{prefix}@{suffix}"


def _is_empty_unit_file(path: pathlib.Path) -> bool:
    """True when *path* is a zero-byte unit file.

    ``systemd.unit(5)``: "If a unit file is empty (i.e. has the file size 0) or
    is symlinked to /dev/null, its configuration will not be loaded and it
    appears with a load state of ``masked``".  A zero-byte file is therefore
    the same skip as a /dev/null symlink — a privileged action on it can only
    fail (start) or do nothing (stop).
    """
    try:
        return path.stat().st_size == 0
    except OSError:
        return False


def _probe_unit_file(candidate: pathlib.Path) -> HostUnit | None:
    """Classify one candidate path, or ``None`` when nothing is there.

    ``resolve()`` is the only call that can raise unexpectedly: a symlink loop
    answered ``RuntimeError`` up to Python 3.12 and ``OSError`` since 3.13, and
    an unreadable symlink answers ``OSError``.  Both are a skip here — the unit
    cannot load, so a privileged action on it would be doomed.
    """
    if candidate.is_symlink():
        try:
            target = candidate.resolve()
        except (OSError, RuntimeError):
            return HostUnit(name=candidate.name, state="unreadable", path=candidate)
        if target == pathlib.Path(os.devnull):
            return HostUnit(name=candidate.name, state="masked", path=candidate)
        if not target.exists():
            return None  # dangling symlink: nothing loadable here
        if _is_empty_unit_file(target):
            return HostUnit(name=candidate.name, state="masked", path=candidate)
        return HostUnit(name=candidate.name, state="found", path=candidate)
    if candidate.is_file():
        if _is_empty_unit_file(candidate):
            return HostUnit(name=candidate.name, state="masked", path=candidate)
        return HostUnit(name=candidate.name, state="found", path=candidate)
    return None


def lookup_host_unit(raw_name, search_paths=None) -> HostUnit:
    """Resolve *raw_name* against systemd's unit load path without running anything.

    The state is deliberately finer than a boolean:

    * ``found`` — a unit file (or a symlink to one) exists; the unit is real.
      A template instance (``worker@blue.service`` with only ``worker@.service``
      on disk) also counts: systemd resolves it, so the instance name is what
      gets acted on.
    * ``masked`` — a symlink to ``/dev/null`` **or a zero-byte unit file**;
      systemd reports both as ``masked``.  The unit is *known* to systemd but
      deliberately disabled, so starting it can only fail; stopping it is a
      no-op.  Reported separately so the log can say which it was.
    * ``missing`` — nothing in the load path: ``systemctl`` would answer
      ``not-found``.  This is the case that must never become a privileged call.
    * ``unreadable`` — the candidate is a symlink that cannot be resolved (a
      loop, or an unreadable target).  Nothing can load it either.
    * ``invalid`` — not a name systemd would accept at all.
    """
    name = "" if raw_name is None else str(raw_name).strip()
    if not name:
        return HostUnit(name="", state="invalid")
    unit = normalize_unit_name(name)
    if UNIT_NAME_PATTERN.fullmatch(unit) is None:
        return HostUnit(name=unit, state="invalid")
    directories = (
        SYSTEMD_UNIT_SEARCH_PATHS if search_paths is None else tuple(search_paths)
    )
    # A literal file wins; only then may a template stand in for an instance.
    for candidate_name in (unit, template_unit_name(unit)):
        if candidate_name is None:
            continue
        for directory in directories:
            candidate = pathlib.Path(directory) / candidate_name
            try:
                found = _probe_unit_file(candidate)
            except OSError:  # unreadable directory: keep looking
                continue
            if found is None:
                continue
            found = dataclasses.replace(found, name=unit)
            return found
    return HostUnit(name=unit, state="missing")


def run_systemctl_sync(action: str, unit: str) -> None:
    """Run the one privileged command this module owns (blocking, time-capped).

    The ``_sync`` suffix is the repository convention for a helper destined for
    ``asyncio.to_thread`` (``tests/unit/test_no_sync_blockers_on_loop.py``): the
    only caller is ``manage_service``, which the maintenance paths offload.
    """
    subprocess.run(
        ["sudo", "systemctl", action, unit],
        check=True,
        capture_output=True,
        timeout=SYSTEMCTL_TIMEOUT_S,
    )


def read_service_control_enabled(config: dict, source) -> bool:
    """Read ``services_control.enabled``, rejecting a malformed value loudly.

    Absent section, absent flag or an explicit ``false`` all answer ``False``.
    Anything that is not a YAML boolean raises: silently treating ``"maybe"`` or
    ``1`` as off would reproduce the defect this flag exists to prevent (an
    authority that is decided by accident), and treating it as on would be worse.
    """
    section = config.get(SERVICE_CONTROL_SECTION, {})
    if section is None:
        section = {}
    if not isinstance(section, dict):
        raise ValueError(
            f"{SERVICE_CONTROL_SECTION} in {source} must be a mapping with an "
            f"`{SERVICE_CONTROL_FLAG}: true|false` entry, not {type(section).__name__}"
        )
    if SERVICE_CONTROL_FLAG not in section:
        return False
    value = section[SERVICE_CONTROL_FLAG]
    if not isinstance(value, bool):
        raise ValueError(
            f"{SERVICE_CONTROL_SECTION}.{SERVICE_CONTROL_FLAG} in {source} must be "
            f"a boolean (true or false), not {value!r}. It is the scheduler's "
            f"authority to stop and start host services; an unparseable value is "
            f"refused instead of being read as false."
        )
    return value


class SchedulerManager:
    def __init__(self, *, systemctl_runner=None, unit_search_paths=None):
        self.config_path = global_settings_file()
        config = self._load_config(self.config_path)
        schedule = config.get("benchmark", {}).get("schedule", {})
        self.start_hour = schedule.get("start_hour", 4)
        self.end_hour = schedule.get("end_hour", 11)
        self.allowed_days = schedule.get("days", ["mon", "tue", "wed", "thu", "fri"])
        configured_services = config.get("services_to_stop", [])
        if configured_services is None:
            configured_services = []
        if not isinstance(configured_services, (list, tuple)):
            logger.warning(
                "services_to_stop must be a list of unit names; treating %r as one entry",
                configured_services,
            )
            configured_services = [configured_services]
        self.services_to_manage = list(configured_services)
        if unit_search_paths is None:
            self.unit_search_paths = SYSTEMD_UNIT_SEARCH_PATHS
        elif isinstance(unit_search_paths, (str, os.PathLike)):
            self.unit_search_paths = (unit_search_paths,)
        else:
            self.unit_search_paths = tuple(unit_search_paths)
        # Injection seam for tests and for a caller that owns the privileged
        # command itself; production passes nothing and gets `sudo systemctl`.
        self._systemctl = systemctl_runner or run_systemctl_sync
        self.service_control_enabled = read_service_control_enabled(
            config, self.config_path
        )
        self.active_mode = False
        logger.info(
            f"Scheduler config: hours={self.start_hour}-{self.end_hour}, "
            f"days={self.allowed_days}, services={self.services_to_manage}, "
            f"service_control={'enabled' if self.service_control_enabled else 'disabled'}"
        )

    def _load_config(self, config_path=None) -> dict:
        """Load scheduler configuration from global.settings.yaml."""
        config_path = config_path or global_settings_file()
        try:
            if config_path.exists():
                with open(config_path, "r", encoding="utf-8") as f:
                    return yaml.safe_load(f) or {}
        except Exception as e:
            logger.warning(f"Failed to load scheduler config: {e}")
        return {}

    def is_idle_window(self, now=None):
        """Whether *now* (default: the wall clock) is inside the configured window.

        ``now`` is injectable so a test never depends on the real clock being a
        weekend (#147).
        """
        if now is None:
            now = datetime.datetime.now()
        # Check if today's day name is in allowed days
        day_names = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
        today = day_names[now.weekday()]
        if today not in self.allowed_days:
            return False

        return self.start_hour <= now.hour < self.end_hour

    async def run_loop(self):
        logger.info("Scheduler loop started.")
        while True:
            if self.is_idle_window():
                if not self.active_mode:
                    await self.enter_maintenance_mode()
            else:
                if self.active_mode:
                    await self.exit_maintenance_mode()

            await asyncio.sleep(60) # Check every minute

    async def enter_maintenance_mode(self):
        logger.info("Entering Maintenance Mode (Idle Window)")
        self.active_mode = True
        await self._apply_to_services("stop")

    async def exit_maintenance_mode(self):
        logger.info("Exiting Maintenance Mode")
        self.active_mode = False
        await self._apply_to_services("start")

    async def _apply_to_services(self, action: str):
        """Act on every configured unit — or say, once, why nothing was acted on."""
        if not self.services_to_manage:
            # Empty list: nothing to do and nothing to explain (#147 acceptance 4).
            return
        if not self.service_control_enabled:
            # One line per transition, never per loop iteration: the loop only
            # calls this on entering the window and on leaving it.
            logger.info(
                "Host service control is disabled (%s.%s is not true): refusing to "
                "%s %s and running no systemd unit command. Enable it in this "
                "host's own config if this deployment is supposed to manage "
                "those services.",
                SERVICE_CONTROL_SECTION,
                SERVICE_CONTROL_FLAG,
                action,
                self.services_to_manage,
            )
            return
        for service in self.services_to_manage:
            # Structural rule: sudo systemctl (timeout 30s) never on the loop.
            await asyncio.to_thread(self.manage_service, service, action)

    def manage_service(self, service_name, action):
        """Start or stop one configured unit, or explain why it was skipped."""
        unit = lookup_host_unit(service_name, self.unit_search_paths)
        if unit.state == "invalid":
            logger.warning(
                "Skipping %r: not a systemd unit name (no shell ever sees it, but "
                "a value that is not a unit cannot be acted on — nothing was called)",
                service_name,
            )
            return
        if unit.state == "missing":
            logger.warning(
                "Skipping %s: no unit file in the systemd unit search path "
                "(not-found), so a %s would be a doomed privileged call — "
                "nothing was called for it",
                unit.name,
                "stop" if action == "stop" else "start",
            )
            return
        if unit.state == "masked":
            logger.warning(
                "Skipping %s: masked by %s, so an administrator disabled it and "
                "the %s could only fail or do nothing — nothing was called for it",
                unit.name,
                unit.path,
                "stop" if action == "stop" else "start",
            )
            return
        if unit.state == "unreadable":
            logger.warning(
                "Skipping %s: %s is a symlink that cannot be resolved (a loop or "
                "an unreadable target), so the unit cannot load and a %s would be "
                "a doomed privileged call — nothing was called for it",
                unit.name,
                unit.path,
                "stop" if action == "stop" else "start",
            )
            return
        present, past = action_forms(action)
        try:
            logger.info("%s service: %s", present, unit.name)
            self._systemctl(action, unit.name)
            logger.info("Successfully %s %s", past, unit.name)
        except subprocess.TimeoutExpired:
            logger.error("Timeout %sing %s", action, unit.name)
        except Exception as e:
            logger.error("Failed to %s %s: %s", action, unit.name, e)
