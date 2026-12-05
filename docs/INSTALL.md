# Installing Guardian LLM Provider Gateway

Guardian is a self-hosted LLM gateway: one FastAPI service that fronts a
local llama.cpp backend and multiple cloud providers behind a single
OpenAI-compatible API (`/v1/chat/completions`, `/v1/models`, …), with an
Anthropic bridge (`/v1/messages`), a dashboard, and a privacy-aware capture
subsystem.

## Quickstart

```bash
git clone <this repo> guardian && cd guardian
scripts/install.sh --with-systemd
# → fill in .env (provider API keys), then:
sudo systemctl enable --now guardian-llmprovider-gateway.service
curl -k https://127.0.0.1:11434/v1/models -H "Authorization: Bearer <operator-key>"
```

`scripts/install.sh` is idempotent — re-running it upgrades the venv and
re-renders deploy files without touching your `.env`, keys or certificates.

## What the installer does

| Step | Detail |
| --- | --- |
| Preflight | checks Python (3.14 pins, ≥ 3.12 floor), detects the LAN IP |
| venv | builds `venv/` from the exact pins in `requirements.txt`; replaces a symlinked venv with a real one |
| Config bootstrap | creates `.env` from `.env.example` (never overwrites), mints the first operator API key via `scripts/generate_key.py` (shown once) |
| TLS | generates a self-signed pair into `~/.config/guardian-llmprovider-gateway/tls/` (SANs: localhost, hostname, 127.0.0.1, LAN IP) or reuses `--tls-cert/--tls-key` |
| Deploy rendering | substitutes `@INSTALL_DIR@`, `@RUN_USER@`, `@LAN_IP@`, `@LAN_SUBNET@`, `@TLS_CERTFILE@/…` into the systemd/nginx templates → `deploy-rendered/` |
| Systemd (opt-in) | installs the rendered unit + TLS drop-in with sudo (else prints manual steps) |
| Validation | `import app.main`, YAML config parse, port-11434 availability |

Useful flags: `--dir`, `--python`, `--user`, `--tls-dir`, `--skip-venv`,
`--print-only` (render only, never touch system dirs).

## Ports (product defaults)

| Port | Purpose |
| --- | --- |
| 11434 | public API — nginx protocol mux: plain HTTP and TLS on one port |
| 11435 | Guardian TLS loopback (nginx passes TLS through unchanged) |
| 11436 | nginx plain-HTTP loopback → TLS upstream |
| 11437 | dashboard (bound to 127.0.0.1; the LAN exposure is a separate nginx conf with an allowlist) |
| 11440 | llama-server backend |
| 11441 | caretaker daemon (optional, separate repo) |

## TLS trust

The installer generates a self-signed certificate. Clients on the LAN must
trust it before connecting without a custom CA setting, e.g. on Debian/Ubuntu:

```bash
sudo cp ~/.config/guardian-llmprovider-gateway/tls/guardian-<lan-ip>.crt \
        /usr/local/share/ca-certificates/guardian.crt
sudo update-ca-certificates
```

To reuse an existing pair (e.g. from a previous install): pass
`--tls-cert FILE --tls-key FILE`.

## Configuration

- `config/global.settings.yaml` — cross-cutting settings (proxy, queue,
  timeouts, capture, failover health). Hot-reloads via
  `POST /api/config/reload` — code changes still need a restart.
- `config/providers/<name>.settings.yaml` — one file per provider (F2):
  base_url, API key via `${ENV_VAR}`, `catalog_url`, model overrides,
  local registry/aliases in `ai-kvm2-local.settings.yaml`.
- `config/guardian.keys.yaml` — named API keys (gitignored secrets).
- `.env` — all secrets; `${VAR}` expansion everywhere. Start from
  `.env.example`.

Model resolution is name-based and key-independent: cloud models are
`{provider}/{brand}/{model}`, local models are aliases from the local
provider file. See `docs/CONFIG_SCHEMA.md` and `docs/LLM_ROUTER.md`.

## Caretaker daemon (optional)

Remote-first backend lifecycle (ensure/unload) lives in the separate
`caretaker-llamacpp` repository (`deploy/systemd/` there). Set `CARETAKER_KEY`
in `.env` to the daemon's auth token; without it the gateway falls back to
local backend management. **Startup behaviour:** the daemon is consulted by
the request hotpath (remote-first `ensure`); at STARTUP the gateway verifies
the backend locally and adopts a live known backend instead of force-switching
it (cut-over safety, `engine/manager.py`) — the daemon is not required for
that guard. The systemd unit ships `GUARDIAN_STARTUP_ADOPT_ONLY=1` for the
migration window: startup may adopt or abstain but never force-switch the
backend (remove the env once the deployment is settled; the request hotpath
converges the state either way).

## Manual install (no installer)

```bash
python3.14 -m venv venv && venv/bin/pip install -r requirements.txt
cp .env.example .env   # fill in
venv/bin/python -m app.main   # binds 0.0.0.0:11434 (TLS off) or GUARDIAN_TLS_*
```

TLS environment variables: `GUARDIAN_TLS_CERTFILE` + `GUARDIAN_TLS_KEYFILE`
(all-or-nothing pair), `GUARDIAN_TLS_HOST` (default `0.0.0.0`, production
uses `127.0.0.1`), `GUARDIAN_TLS_PORT` (default 11434, production 11435),
`GUARDIAN_UI_PORT` (dashboard, default 11437).

Plain-HTTP listener overrides — `GUARDIAN_PROXY_HOST` (default `0.0.0.0`) and
`GUARDIAN_PROXY_PORT` (default 11434). They exist so a staging instance, a
blue/green restart or an end-to-end smoke test can run beside the production
listener instead of claiming port 11434; the dashboard has had the equivalent
`GUARDIAN_UI_PORT` from the start. TLS takes precedence: when
`GUARDIAN_TLS_CERTFILE`/`GUARDIAN_TLS_KEYFILE` are set, `GUARDIAN_TLS_HOST` and
`GUARDIAN_TLS_PORT` decide the listener and the plain overrides are ignored.

## Verify

```bash
venv/bin/python -m pytest tests/ -q          # full suite
scripts/pre_restart_check.py                  # gate before any restart
scripts/smoke_boot.py                         # boot smoke test after a green gate
curl -k https://127.0.0.1:11434/v1/models -H "Authorization: Bearer <key>"
curl -k -X POST https://127.0.0.1:11434/api/cloud/catalog/refresh \
     -H "Authorization: Bearer <key>"        # populate the cloud catalog once
```

The gate proves the tests pass; `scripts/smoke_boot.py` proves the code
**starts** — run it after a green gate and before any restart, because
import-time configuration errors, missing dependencies, listener problems and
lifespan failures pass pytest and only surface on boot. It copies
`config/*.yaml` into a throwaway root (`tempfile.mkdtemp()`, removed on every
exit path) and boots `python -m app.main` there on free `127.0.0.1` ports, then
asserts that unauthenticated `GET /v1/models` answers **401** and that the
process shuts down gracefully: exit `0` is a real boot, `1` names the check
that failed and prints the child's log tail, `2` means it refused to run (a
live root or a production port). It never binds a production port or runs
against the live `config/`/`data/capture`, so it can run beside production;
`--keep` leaves the temp root and prints its path for a failed boot.

The child is also kept off the shared backend: it gets
`GUARDIAN_STARTUP_ADOPT_ONLY=1` so startup may adopt a live backend but never
force-switch it, and the throwaway copy's `services_to_stop` list is blanked
(the names are printed) because the booted scheduler would otherwise
`systemctl stop` production services inside its idle window. Since issue #147
the scheduler additionally refuses to touch any unit unless
`services_control.enabled` is `true` (default `false`), so the blanking is now
the second layer rather than the only one. Note that this
repo's unit template sets that flag while an installed unit may not — some
installations removed it to re-enable startup-heal — so the flag protects the
*smoke child only*, never production. Because flags are policy rather than
evidence, the script then scans the child's log on every exit path, a failed
boot included, for the strings `app/` writes when it switches the backend,
starts or stops a unit, frees GPU memory or kills a port listener: any hit
fails the run with the offending lines quoted.

## Capture archive timer (optional — the operator installs it)

`data/capture` grows by roughly 450 MB/day and capture retention is deliberately
infinite (`capture.retention_days: -1`), so Guardian never deletes a rotated
segment. On 2026-11-30 the tree held 43 GB on a root filesystem at 95%: 1795
rotated `guardian_capture_<ts>_<n>.jsonl.gz` segments (33.2 GB) plus `media/`
(9 GB) and the active WAL. A one-off verified archive to
`/mnt/barracuda2/guardian-capture-archive` freed 33 GB;
`scripts/archive_capture.py` repeats that procedure, and
`deploy/systemd/guardian-capture-archive.{service,timer}` schedule it hourly.

The policy is **the last 7 days stay on the fast local disk**; only colder
segments move to the archive (`--min-age-days 7`, plus a 10-minute rotation
grace so a just-rotated segment is never raced). At the measured growth that
bounds the segment part of the tree at roughly 3 GB.

**Media moves with the segment that references it** (operator decision,
2026-11-30; explicitly **no symlinks** — the operator rejected those). A segment
is not self-contained: image payloads live in `media/` and the event carries an
`image_media` reference (`{"path": "media/<name>", "sha256": "<hex>", ...}`,
relative to the capture root) with the file's SHA-256. Archiving the segment
alone left the archive pointing into a tree that no longer held the bytes; the
measured tree had **11 311 media files / 4.47 GB referenced only by segments that
were already archived**. So a run now also:

* parses each frozen segment, collects every `image_media.path`, and copies the
  file to `<archive>/media/<name>` — the same relative layout, so
  `image_media.path` resolves against the archive root instead of `data/capture`;
* verifies that copy against **the sha256 the reference itself records**, not
  against the copy: the segment carries an independent claim about its bytes, and
  a digest taken from the copy would prove nothing;
* registers it in `SHA256SUMS` as `media/<name>`, so `sha256sum -c` covers media;
* deletes the source file only when **no remaining local segment references it**.
  That set is computed from the segments that stay local (young segments, the
  active WAL — which is uncompressed and references media too), never assumed:
  the trees are disjoint today, but a re-sent image could produce a shared
  reference, and deleting it would break a local segment. A shared file is copied
  into the archive and kept locally.

A **media defect stays local to its segment**: the segment that references an
unverifiable file is kept where it is (still replayable, and the pair stays
inspectable as a pair), every other segment still archives, and the run exits `1`
with `result=media-failed` so a green timer never hides it. A reference whose
file is already gone is a `[SKIP]`, not a failure — there is nothing to move and
nothing to delete. If any local file's references cannot be read, **every** media
deletion is withheld for that run: "it references nothing" and "I could not read
it" are opposite answers. `--no-media` restores the segments-only behaviour from
before this change.

**Orphaned media: an explicit, recorded removal (`--remove-orphan-media`).**
The media rule above is also why retention stalled at **zero** (issue #175): a
segment whose media file does not hash to its reference stays local, and on
2026-12-04/05 every local segment older than the retention gate referenced at
least one file from the pre-#169 overwritten set, so each hourly run reported
`result=media-failed` with `files=0`. Measured over the archive (12 530 media
names): 6 140 local files match **some** archived reference, **5 171 match
none** (1.53 GB), 1 219 archived names have no local file, and no archived media
name is referenced by a local segment. The 5 171 are *orphaned bytes*: no
archived record describes them under that name, so they can never serve as
evidence for the segment that lists them.

`--remove-orphan-media` is **off by default**; without it a mismatching file and
its segment stay local exactly as before. With it, a file is removed only when
**all three** facts hold:

1. it is a regular file directly under `media/` (never a symlink, never a path
   that resolves elsewhere);
2. its own digest matches **no** archived reference for that name — the union of
   the references the archive's segments record (cached in
   `<archive>/MEDIA_REF_INDEX.json`), the `media/<name>` entries in
   `SHA256SUMS`, and the digest of any file at that name under `<archive>/media/`;
3. no segment that **stays local** references it.

Anything else keeps the file and its segment local and prints why. A file whose
bytes match *some* archived reference is never removed: a backfill can still move
those bytes into the archive, and deleting them is the #157 loss class. The
removal happens only after the segments that reference the file verified **and**
were deleted, so a segment the file blocked archives in the **same** run, and a
segment whose own `unlink` failed is still on disk and protects its media again.
A failed orphan `unlink` leaves the bytes in place and appends a second record
line saying the removal did not happen.

Every removal is one line, appended and `fsync`ed **before** the `unlink`, to
`<archive>/ORPHAN-MEDIA.log` (and printed, so the journal has it):

```text
orphan-media-removed name=req_7_1_<sha256>.png measured=<sha256> expected=<sha256>,<sha256> archived=<sha256>|none segments=guardian_capture_<ts>_<n>.jsonl.gz,<...> size=12345
```

`measured=` is what was on disk, `expected=` the digest(s) the frozen segment(s)
named in `segments=` recorded for that name (the reason it blocked), `archived=`
every digest the archive records for it (`none` when it records none —
`measured` is never among them, that is condition 2), `size=` the bytes freed.
`--dry-run` prints the same list with `orphan-media-would-remove` and writes
nothing. `ARCHIVE.log` counts them
(`orphans_removed=`, `orphan_bytes=`, `orphans_kept=`) and so does `--json`;
`freed=` includes them, so with the flag
`freed == bytes + media_bytes + orphan_bytes`. **The removed bytes are
unrecoverable**: there is no recycle bin and no copy in the archive — the archive
never accepts a payload that disagrees with its reference.

The first run with the flag pays one full pass over the archive (measured ~35
minutes for 1 703 segments / 31 GB on 2026-12-05) to build
`<archive>/MEDIA_REF_INDEX.json`; later runs only top it up with the segments
they archived, and a corrupt index is rebuilt rather than trusted. The index is
never read or written by a run without the flag, and
`--remove-orphan-media --no-media` is refused as contradictory (orphan removal
lives in the media plan).

An archived segment whose gzip body cannot be read leaves its references unknown,
and then **no** file is removed — that is doubt about every name, not an empty
answer. The run names the segment(s). The operator resolves exactly that doubt
one of two ways: quarantine the corrupt segment out of the archive directory (it
is not repairable and can never serve as evidence again), or name it with
`--accept-unreadable-archive-segment SEGMENT` (repeatable). The acceptance is
stored in `MEDIA_REF_INDEX.json` for that exact `(size, mtime_ns)`, so it is one
decision rather than a flag in the timer, a changed file is doubt again, and the
run records `archive_unreadable=` / `archive_unreadable_accepted=` in
`ARCHIVE.log` and `--json`.

**One-off backfill of the existing archive.** The segments archived before this
change left 11 311 files / 4.47 GB behind; `scripts/backfill_archived_media.py`
moves them under the same safety rules (verify against the recorded sha256, never
delete a file a local segment still references, manifest, `BACKFILL.log`):

```bash
venv/bin/python scripts/backfill_archived_media.py --dry-run   # plan, changes nothing
venv/bin/python scripts/backfill_archived_media.py            # do it (operator step)
```

`--dry-run` is off by default here — this is an explicitly run one-off, not a
timer — but the run announces which mode it is in and prints the plan first. It
never copies, rewrites or deletes a segment, and it has nothing to do once the
backlog is gone (the archiver handles media from now on). Measured expectation:
`data/capture` drops from 16 GB to about 11.5 GB.

**One lock, and it never deletes its own working copy.** Both tools copy into
`<archive>/media/` and delete the local originals, so both take **one** lock file,
`<archive>/.archive.lock`: while either is running the other stays out of the media
set — the archiver skips that hourly iteration (exit `0`, the timer retries), the
backfill refuses (exit `2`, "another capture-archive run is mutating this
archive"). And after a failed copy or a failed verification, an archive file is
removed **only** when it is a regular file whose own SHA-256 is not the digest its
reference records *and* the local source is still present and still hashes to that
digest. A target that verifies is kept — the archiver moving the local source
mid-run is exactly the case where that copy is the only one left, and the run says
so instead of reporting a clean-looking loss.

What a run guarantees, in order:

* **A mount check before anything is written.** `--dest` must sit on a
  dedicated mount point. With `/mnt/barracuda2` unmounted the archive path is an
  ordinary directory on `/` — the disk the archive exists to relieve — so the
  run refuses (exit `2`) and writes nothing at all.
* **Free space** on the target (`bytes this run still has to write — segments,
  sidecars and media — + 1 GiB`, not the whole backlog: a rerun after an
  interrupted copy only needs room for what is actually missing, and a run with
  **nothing** to write needs no margin at all, so an empty plan is never refused
  for space) and an existing, readable source directory, or the run refuses.
* **A frozen candidate list**: regular `*.jsonl.gz` files *directly in*
  `data/capture`, past the age gate, gzip-magic-checked, never a name containing
  `current`. `media/` is entered only for a file a frozen segment references, and
  the active WAL is never touched.
* **Copy, then SHA-256 on both sides.** Any single mismatch keeps every source
  file, deletes nothing, and exits `1` naming the files.
* **Delete only what verified**, re-checked as a regular file inside the source
  directory. A segment's `.sha256` sidecar travels with it, and a media file is
  deleted only after its archive copy matched the reference digest *and* no
  remaining local segment references it. With `--remove-orphan-media`, a
  mismatching file may instead be removed *as orphaned bytes* — only when it is a
  regular file under `media/`, no archived reference describes its digest for that
  name, and no staying local segment references it; every such removal is recorded
  in `ORPHAN-MEDIA.log` and is unrecoverable.
* **One audit line per run** in `<dest>/ARCHIVE.log` and a reconciled, sorted
  `<dest>/SHA256SUMS` that covers **every** file in the archive — including the
  ones this run did not have to copy — so `sha256sum -c` there always means what
  it looks like. A rerun after an interrupted run completes the manifest instead
  of covering only its own work.
* A `.sha256` sidecar that disagrees with the segment it names (a stale writer
  registration, e.g. `guardian_capture_1788307867_137`) — or whose archive copy
  does not verify — is reported with a `[SKIP]` line, is kept out of the manifest,
  is never deleted from the source, and does not stop the run: the segment is still deleted only after its own copy verifies on
  both sides, and the audit line records `stale_sidecar=<n>`.

Exit codes: `0` archived or nothing to do, `1` copy/verify/delete/**media**
failure (orphan-media failures included; sources kept), `2` refused for safety
(including `--remove-orphan-media` together with `--no-media`). One
`[PASS]`/`[FAIL]`/`[SKIP]` line per step, like `scripts/pre_restart_check.py`. The
audit line carries the media counts: `media_files=`/`media_bytes=` (moved),
`media_kept=` (left local because a local segment still references them),
`media_skipped=` (nothing on disk to move), `media_withheld=` (deletes withheld
because a reference set could not be read), and — with the opt-in —
`orphans_removed=`/`orphan_bytes=` (removed as orphaned bytes) and
`orphans_kept=` (candidates a missing fact kept).

Its segment fields describe two populations on purpose: `files=`/`bytes=` are
what this run **actually moved** (segments and their sidecars, deleted after the
archive copy verified), `scanned=` is the whole frozen candidate list it looked
at, and `freed=` is the local space it gave back — `bytes=` plus `media_bytes=`,
plus `orphan_bytes=` when the opt-in removed orphaned media.
A run that withholds candidates therefore reports `files=0 bytes=0` with a
non-zero `scanned=`, and a run that moves one segment out of thirty-six reports
that segment's bytes, not the backlog's. Lines written **before** this change
carry no `scanned=` and used `bytes=` for the scan total, so read an old
`bytes=` as today's `scanned=` (issue #170); `bytes=/files=` is also not bytes
per file, because `bytes=` counts a segment's sidecar too.

Dry-run first — it prints every eligible segment with its age in days, the media
files it would move and the ones it would keep, and it changes nothing (no copy,
no delete, no directory, no log line, no lock file):

```bash
venv/bin/python scripts/archive_capture.py --dry-run
venv/bin/python scripts/archive_capture.py --dry-run --json   # machine-readable
```

Installing the timer is an **operator step**. Nothing does it for you:
`scripts/install.sh` renders the gateway unit and the nginx configs by name and
never touches these files.

Both files are **templates**: `@INSTALL_DIR@` and `@RUN_USER@` are placeholders,
and an installed template cannot start. systemd would read `User=@RUN_USER@` and
`ExecStart=@INSTALL_DIR@/venv/bin/python …`, so the unit fails and the enabled
hourly timer fails with it — quietly, because nobody watches a timer that
"ran". So **render first, verify the render, install the rendered file**, into a
private staging directory (`mktemp -d`: predictable `/tmp` names on a shared host
can be pre-created or swapped before `sudo install` reads them):

```bash
cd /path/to/guardian              # the checkout that holds this unit's venv/
INSTALL_DIR="$PWD"                # absolute path to that checkout
RUN_USER="$(id -un)"              # the user the hourly run must run as

# The units in deploy/systemd/ are UNQUOTED templates, so an exotic value is not
# escaped here — it is unsupported. Validating beats a patch per character (& | %
# \ space " $ …): refuse, with the reason, before anything is created.
refuse_unsafe() {  # refuse_unsafe NAME VALUE
    case $2 in
        *[!A-Za-z0-9/._+-]*)
            printf '%s has an unsupported character: %s\n' "$1" "$2" >&2
            printf '%s\n' '  allowed: letters, digits and / . _ + - only.' >&2
            printf '%s\n' '  deploy/systemd/* are unquoted, so a quote, space, %, \,' >&2
            printf '%s\n' '  &, | or $ cannot be carried into ExecStart/User.' >&2
            return 1 ;;
    esac
}
refuse_unsafe INSTALL_DIR "$INSTALL_DIR" && refuse_unsafe RUN_USER "$RUN_USER" || exit 1

PY="$INSTALL_DIR/venv/bin/python"; [ -x "$PY" ] || PY=python3
WORK="$(mktemp -d)" || exit 1     # private staging dir, unpredictable name
SVC="$WORK/guardian-capture-archive.service"
TMR="$WORK/guardian-capture-archive.timer"

render() {  # render SRC DST — literal substitution; the guard above vetted both values
    SRC="$1" DST="$2" INSTALL_DIR="$INSTALL_DIR" RUN_USER="$RUN_USER" "$PY" - <<'PY'
import os, pathlib, sys
src, dst = os.environ["SRC"], os.environ["DST"]
try:
    text = pathlib.Path(src).read_text()
except OSError as exc:                      # a missing template must not traceback
    sys.exit(f"cannot read {src}: {exc}")
text = text.replace("@INSTALL_DIR@", os.environ["INSTALL_DIR"])
text = text.replace("@RUN_USER@", os.environ["RUN_USER"])
pathlib.Path(dst).write_text(text)
PY
}

if render deploy/systemd/guardian-capture-archive.service "$SVC" &&
   render deploy/systemd/guardian-capture-archive.timer   "$TMR"; then
    rc=0
    grep -n '@[A-Z_]*@' "$SVC" "$TMR" || rc=$?    # grep 1 = nothing survived
    case $rc in
        1)  # the render is real: install the rendered files, not the templates
            sudo install -m 644 "$SVC" "$TMR" /etc/systemd/system/
            sudo systemctl daemon-reload
            sudo systemctl enable --now guardian-capture-archive.timer
            systemctl list-timers guardian-capture-archive.timer   # next elapse
            rm -rf -- "${WORK:?}" ;;
        0)  echo "placeholder above survived the render — NOT installing" >&2 ;;
        *)  echo "could not verify the render (grep rc=$rc) — NOT installing" >&2 ;;
    esac
else
    echo "rendering failed — NOT installing" >&2
fi
```

`ConditionPathIsMountPoint=` makes systemd skip the unit while `/mnt/barracuda2`
is not mounted; the script refuses on its own even if it is started by hand.

**Known limitation.** The guard above is a refusal, not a fix: an install path
that needs a quote, a space, `%`, `\`, `&`, `|` or `$` is rejected rather than
supported. The real fix is quoting in the unit templates themselves —
`ExecStart="…/venv/bin/python" "…/scripts/archive_capture.py"`, with systemd's
own `\"` and `\\` escaping inside the quoted words — which is a change to
`deploy/systemd/*` (and to anything that renders them), not something this block
should paper over character by character. Until then, install Guardian under a
plain path.

The **first run happens after you enable it**, not before: nothing is scheduled
until then, and because `Persistent=true` and the timer has no previous trigger,
enabling fires one run almost immediately. That run moves everything past the
7-day gate, so dry-run it first if the backlog is large. Watch it with
`journalctl -u guardian-capture-archive.service -n 40` and the audit line in
`/mnt/barracuda2/guardian-capture-archive/ARCHIVE.log`: a healthy run carries a
`[PASS]` line for every step and ends with exactly one `result=ok` line
(`result=nothing-to-do` when nothing was past the gate) — a `[FAIL]` line or
`result=copy-failed|verify-failed|delete-failed|media-failed` needs attention.
