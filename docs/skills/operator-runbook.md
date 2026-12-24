# Operator Runbook — Llama-CPP Guardian

> Detail skill for deployment, operations, and troubleshooting.
> Referenced from `AGENTS.md`.

## Service lifecycle

```bash
# Start / stop / restart the Guardian proxy (port :11434)
sudo systemctl start guardian-llmprovider-gateway
sudo systemctl stop guardian-llmprovider-gateway
sudo systemctl restart guardian-llmprovider-gateway
sudo systemctl status guardian-llmprovider-gateway

# Verify it's listening
curl -s http://127.0.0.1:11434/healthz

# View recent logs (ignore healthz noise)
journalctl -u guardian-llmprovider-gateway.service --since "5 min ago" --no-pager | grep -v 'GET /healthz'
```

> **Hot reload (since 2026-08-19).** Code changes (`app/*.py`) still
> require `sudo systemctl restart guardian-llmprovider-gateway` — there is NO hot code
> reload. But `settings.yaml` + `cloud_keys.json` changes (providers,
> failover groups, credential links, capture cloud_capture/prefixes,
> failover_health, cloud_retry) now apply WITHOUT restart via:
> `curl -X POST -H "Authorization: Bearer <key>" localhost:11434/api/config/reload`
> (any valid key; port/pid/TLS stay restart-only).

## Backend (llama-server :11440)

```bash
# Health check
curl -s http://127.0.0.1:11440/health

# Guardian manages this backend via systemd 'llama-server' unit:
sudo systemctl status llama-server
# Logs:
journalctl -u llama-server.service --since "5 min ago" --no-pager | tail -20
```

## API keys

```bash
# Mint a new Guardian API key (prefix is the full normalised name unless --prefix)
./venv/bin/python scripts/generate_key.py my-app

# Mint a key restricted to exact public model IDs (top-level allowed_models)
./venv/bin/python scripts/generate_key.py my-app \
  --allowed-models openrouter/z-ai/glm-5.3-flash

# List keys with the effective allowlist auth enforces; flags any
# metadata.allowed_models that auth ignores
./venv/bin/python scripts/generate_key.py --list

# Named keys exist for: goose, oelala, hydroponics, and others.
```

## Capture permissions — drift check and correction

Every capture artefact — the plain WAL (`guardian_capture_current.jsonl`), the
rotated `.jsonl.gz` archives, their `.sha256` sidecars, the extracted media
files under `media/` and the directories holding them — is supposed to carry
the modes in capture configuration (`capture.file_mode` /
`capture.directory_mode`, currently `0640` / `0750`). Since
[#49](https://github.com/m0nklabs/guardian-llmprovider-gateway/issues/49) the
writers apply them explicitly (media since `5a174dc`), so new artefacts no
longer depend on the process umask.

Artefacts written **before** those fixes keep their old, looser mode — the
live `data/capture/media/` tree still holds files from the pre-fix window that
are world-readable. That residue is operator data: the service never rewrites
it. Check it and repair it with `guardianctl`, never with a hand-typed
`chmod -R` (a hardcoded mode can drift from configuration and leaves no audit
trail):

```bash
cd /home/flip/guardian-llmprovider-gateway

# Report drift — the default, and safe: it only reads mode bits.
# Exit status: 0 clean, 1 drift found, 2 configuration/tree error,
#              130 interrupted (Ctrl-C during --apply; changes so far are listed).
./venv/bin/python scripts/guardianctl.py permissions
./venv/bin/python scripts/guardianctl.py permissions --json   # machine-readable, absolute paths

# Normalise the drifting entries — OPERATOR ACTION ON PRODUCTION DATA.
# Prints every change as path + old mode + new mode; nothing else changes.
./venv/bin/python scripts/guardianctl.py permissions --apply
```

What it does:

- **Report mode is the default and changes absolutely nothing.** Drift is an
  entry that grants a bit the configured mode does not (looser than
  configuration) or that lacks owner access the configuration implies
  (`owner-read`/`owner-write`, plus `owner-execute` on directories). It covers
  files and directories, follows no symlink, and still reports a file the owner
  cannot read (only mode bits are read, never content).
- **Artefacts that are tighter than configuration are not drift** and are left
  alone — e.g. `.capture_state.json` at `0600` against a configured `0640`.
  `--apply` sets each *drifting* entry exactly to its configured mode and does
  not touch anything else.
- **The modes come from `capture.file_mode`/`capture.directory_mode`.** A
  settings file that is missing, unparsable, has no `capture:` section or
  carries a rejected mode is a clear error (exit 2); the command refuses to
  compare a live tree against a guessed default.
- `--root DIR` inspects another tree instead of the configured capture root;
  use it to rehearse on a copy or on a temporary tree. The root is resolved to
  an absolute path before the scan, and `--json` reports absolute paths.
- **The walk is descriptor-based, so it cannot leave the tree.** Every directory
  is opened with `O_DIRECTORY | O_NOFOLLOW` relative to its parent's descriptor
  and its `st_dev`/`st_ino` is compared with what the listing said; children are
  read with `scandir(fd)` / `stat(name, dir_fd=fd)`. A directory swapped for a
  symlink mid-walk is therefore never traversed (it is reported as a skipped
  symlink), and no file outside the capture root can be audited.
- **A correction only ever touches the entry it audited.** `--apply` re-opens the
  parent directory (identity-checked), reaches the entry by name relative to it
  with `O_NOFOLLOW | O_NONBLOCK`, re-checks the entry's own `st_dev`/`st_ino`,
  and `fchmod`s that descriptor. A symlink or type replacement (`ELOOP`,
  `ENOTDIR`) and a replaced inode are reported failures with a non-zero exit;
  nothing outside the capture tree can be changed. `O_NONBLOCK` is why a FIFO
  swapped in for an entry fails immediately instead of blocking the open.
- **A stale scan never widens a mode.** The drift is recomputed from the mode
  read on the descriptor, so an entry someone tightened in the meantime (e.g.
  `0644` → `0600` after the scan) is left alone and reported as "changed
  meanwhile"; `--apply` only ever normalises what still drifts. A corrected entry
  prints the mode the correction actually replaced, not the scan value.
- **The audit trail is written as it happens.** Every applied change is printed
  to **stderr** the moment its `fchmod` succeeds (not at the end), so an
  interrupted `--apply` — Ctrl-C while a later entry is opened — still lists
  every mode it already changed, and `--json` keeps stdout one clean document.
  The run then exits **130** with a partial summary; re-run to finish.
- **The modes come from one validated read.** The settings file is read and
  validated once, and the config is built from that document — not re-read. The
  runtime loader's documented fallback (a writer must keep working) substitutes
  `0640`/`0750` when the file is unreadable, which would grant group read to a
  tree configured `0600`/`0700`; the audit never lets that happen mid-run.
- **An entry it cannot open is a reported failure, not a repair**: a file at
  `0000` (or a directory the owner cannot read) denies the open the correction
  needs, so it is listed and the exit status is non-zero; fix those by hand.
  Likewise an **unreadable directory aborts the whole audit** (exit 2) instead
  of reporting a partial tree as clean — a walk that never entered a directory
  cannot vouch for what is inside it, and a path replaced by something of another
  type (`ENOTDIR`) is a replacement, not a disappearance.

`--apply` on production data is the operator's call, and it is a `chmod` on
user content that is already on disk: run the report first, read the list, then
decide. An independent read-only cross-check of the world bits:

```bash
cd /home/flip/guardian-llmprovider-gateway/data/capture
find . -type f -perm -004 | wc -l      # expect 0 on a clean tree
find . -type f -perm -004 -printf '%TY-%Tm-%Td %TH:%TM %m %p\n' | sort | head
```

The service restart that activates a writer change is the usual
`scripts/pre_restart_check.py` gate plus the restart batch; never `chmod` a
live capture tree without an explicit operator decision (issue #49 forbids a
silent rewrite).

## Capture archive — cold segments leave the disk hourly

The capture tree is never pruned by Guardian (`capture.retention_days: -1`), so
rotated `*.jsonl.gz` segments accumulate at roughly 450 MB/day. The optional
`guardian-capture-archive.timer` runs `scripts/archive_capture.py` hourly and
moves only segments **older than 7 days** (plus a 10-minute rotation grace) to
`/mnt/barracuda2/guardian-capture-archive`; the last week stays local for fast
debugging. Each segment travels with the media files its `image_media`
references name: copied into `<archive>/media/<name>`, verified against the
digest the reference itself records, registered in `SHA256SUMS`, and deleted
from the capture tree only when no local segment that stays behind still needs
them (details in "Capture archive timer" in [`docs/INSTALL.md`](../INSTALL.md)).

Two things to remember when it misbehaves:

* **Exit `2` is a refusal, not a failure.** Either `/mnt/barracuda2` is not
  mounted (systemd skips the unit via `ConditionPathIsMountPoint=`, and the
  script refuses by itself if started by hand), the source directory is missing,
  or the target lacks the space for `bytes + 1 GiB`.
* **Exit `1` keeps every source file.** A hash mismatch, a copy error or a
  failed unlink deletes nothing; `<dest>/ARCHIVE.log` carries the last run with
  `result=copy-failed|verify-failed|delete-failed` and `<dest>/SHA256SUMS` is
  the manifest to verify against.
* **`result=media-failed` keeps that segment local.** The archive never accepts
  a payload that disagrees with its reference, so the segment that names it stays
  local (the pair stays inspectable as a pair), every other segment still
  archives, and the run exits `1` — a green timer must never hide it.
* **`--remove-orphan-media` is the only path that deletes media without
  archiving it.** It is **off by default**; with it a run removes a file only
  when it is a regular file directly under `media/`, no archived reference
  records its digest for that name, and no staying local segment references it,
  and it writes one line per removal to `<dest>/ORPHAN-MEDIA.log` **before** the
  unlink. Those bytes are unrecoverable. The first run with the flag builds
  `<dest>/MEDIA_REF_INDEX.json` in one full pass over the archive (~35 min for
  31 GB); see `docs/INSTALL.md` for the record format and the exact conditions.
* **A corrupt archived segment is doubt, not an empty answer.** If an archived
  `.jsonl.gz` cannot be read, no orphan media is removed until the operator either
  quarantines that segment out of the archive directory or names it with
  `--accept-unreadable-archive-segment SEGMENT` (stored per exact file version in
  the reference index). The run prints the segment names and records
  `archive_unreadable=` / `archive_unreadable_accepted=` in `ARCHIVE.log`.
* **A stale `.sha256` sidecar is not an error.** If the sidecar's digest does not
  match the segment it names, the run prints a `[SKIP]` line naming both hashes,
  archives the segment anyway (its copy is verified on both sides), leaves the
  stale sidecar in `data/capture` as evidence and records `stale_sidecar=<n>` in
  `ARCHIVE.log` (that counter includes a sidecar whose archive copy failed to
  verify). It never travels into the archive, so `sha256sum -c` over the archive
  stays meaningful — the manifest lists every archived file, not just the ones the
  last run had to copy.

Check what a run would do before it does it — the dry-run prints every eligible
segment with its age in days and writes nothing at all:

```bash
/home/flip/guardian-llmprovider-gateway/venv/bin/python \
    /home/flip/guardian-llmprovider-gateway/scripts/archive_capture.py --dry-run
tail -5 /mnt/barracuda2/guardian-capture-archive/ARCHIVE.log
```

Installation is an operator step; see "Capture archive timer" in
[`docs/INSTALL.md`](../INSTALL.md).

## Discovering served models

```bash
KEY="<your_guardian_api_key>"
curl -s -H "Authorization: Bearer $KEY" \
  http://192.168.1.G:11434/v1/models | python3 -m json.tool
```

The served list is built from `config/models.local.settings.yaml` (local aliases) +
`config/settings.yaml` (`providers.*.models`, cloud). Prefix-based
cloud models (via `model_prefixes`) are routable but don't appear in
the discovery list — see `docs/LLM_ROUTER.md`.

## Common errors and fixes

### `404 model_not_served`

The client sent a model name not in the served set. Check:
1. Is it a local alias? → `config/models.local.settings.yaml`
2. Is it a cloud model? → matches a `model_prefixes` namespace or
   explicit `models:` entry in `config/settings.yaml`
3. Is it a `guardian/{provider}/{model}` per-key route? → requires a
   linked cloud credential (`cloud_keys.py`)

### `403 cloud_credential_not_linked`

A `guardian/{provider}/{model}` route requires a per-key linked cloud
credential. Use prefix-based routing (e.g. `anthropic/claude-...`)
instead if the global provider key should be used.

### `Upstream idle timeout exceeded` (client-side)

The cloud streaming pass-through path wasn't sending keepalives.
All streaming paths now pass `heartbeat_interval_s` to the watchdog
(15s SSE `: guardian-keepalive` comments). If this recurs, check
`STREAM_HEARTBEAT_INTERVAL_S` is set on every `_iter_sse_lines_with_watchdog`
call site (local model + cloud + ollama endpoints).

A **queued** streaming request should not be silent: `app/gateway/routing.py`
opens the SSE response while queued and emits a `queue` event
(position/reason) plus event-shaped keepalive events at that same interval
(issue #221). Queue-state events stop when the queue grants the slot; the
keepalive events continue through model setup/upstream connect until the first
real upstream line. After the first real upstream chunk, a silent local `/v1/*`
upstream still emits an event-shaped keepalive each heartbeat (valid empty
OpenAI chunk, Anthropic `ping`, Responses `response.in_progress`), plus the
comment heartbeat for intermediaries, so mid-generation silence is covered
too; an early close before the first inner chunk still logs one summary with
`end_reason`, `keepalives_emitted` and `queue_events_emitted`. This covers
`/v1/*` streaming routes; Ollama `/api/chat`/`/api/generate` streaming still
blocks until a slot is granted. If a client still times out while queued,
check the `stream closed …` summary line:
`end_reason` (`upstream_done | client_disconnect | cancelled | exception |
stalled`) and `keepalives_emitted` (queue-phase events included).

### `503 provider_unavailable`

A cloud provider's API key env var is unset or empty. Check `.env`:
```bash
grep -E 'OPENROUTER_API_KEY|NVIDIA_API_KEY|POOLSIDE_API_KEY' .env
```

## Config files

| File | Purpose | Edit + restart? |
|---|---|---|
| `config/settings.yaml` | Proxy port, providers, queue, timeout tiers | restart |
| `config/models.local.settings.yaml` | Model registry (aliases, runtime, tensor_split) | restart |
| `config/guardian.keys.yaml` | Named API keys | restart |
| `.env` | Secrets (env var expansion) | restart |
| `scripts/start_llama.sh` | llama-server launch args | restart llama-server |

## When making code changes

1. Edit `app/*.py`
2. **Put the checkout on the merge target** — the unit runs this checkout, so a
   restart deploys whatever `HEAD` it is on.

   **If the checkout is behind `main`, bootstrap first**: the tool does not exist
   in that tree yet, and a copy of `prepare_deployment.py` cannot start because it
   imports its sibling `scripts/pre_restart_check.py`, which that tree lacks too.
   Run it from a `main` worktree and point `--repo` at the live checkout:
   ```bash
   cd /home/flip/guardian-llmprovider-gateway && \
     git fetch origin && \
     git worktree add --detach /tmp/main-tool origin/main && \
     /home/flip/guardian-llmprovider-gateway/venv/bin/python \
         /tmp/main-tool/scripts/prepare_deployment.py \
         --repo /home/flip/guardian-llmprovider-gateway
   ```
   That is the **plan** — a dry run that writes nothing. Review it, then re-run
   the last command **with `--apply` appended, still from the worktree**:
   ```bash
   /home/flip/guardian-llmprovider-gateway/venv/bin/python \
       /tmp/main-tool/scripts/prepare_deployment.py \
       --repo /home/flip/guardian-llmprovider-gateway --apply
   ```
   `--apply` cannot be run from the live tree first: until that switch lands the
   live tree carries neither script, so the worktree tool is the only one that
   exists. The `&&` chain stops on a failed step, so a pre-existing
   `/tmp/main-tool` makes the block fail instead of running stale code, and
   `--repo` is what makes it work across trees: the code runs from the `main`
   worktree, the plan and the writes target the live checkout.

   After that switch the tool runs normally from its own tree:
   ```bash
   ./venv/bin/python scripts/prepare_deployment.py            # plan + diff, no writes
   ./venv/bin/python scripts/prepare_deployment.py --apply    # backup, stash, switch, install
   ```
   It proves the switch is a fast-forward, refuses when the tree carries commits
   `main` lacks or when `app/`/`scripts/` is dirty, backs up
   `config/global.settings.yaml` before any write, and reconciles that file as
   `main`'s version plus the operator's local delta (the 420 s remote-ensure
   window, the queue-timeout choice, the `cloud_retry` decision comment). It
   never restarts, pushes or merges — it prints the next three commands and
   stops.
3. Run the full pre-restart gate (deployment head + py_compile + pyflakes +
   signature check + pytest):
   ```bash
   ./venv/bin/python scripts/pre_restart_check.py
   ```
   Every blocking gate must PASS before restarting — a startup-breaking error is
   not self-healable because the agent's own model traffic routes through
   Guardian (see AGENTS.md Critical rules).
4. `sudo systemctl restart guardian-llmprovider-gateway` — deploy
5. **Run the post-restart verifier from the deployed checkout, as the service
   user** — this is the step that proves the restart actually deployed what was
   merged (`active` alone does not):
   ```bash
   cd /home/flip/guardian-llmprovider-gateway
   ./venv/bin/python scripts/verify_post_restart.py
   ./venv/bin/python scripts/verify_post_restart.py --json   # machine use
   ```
   Exit `0` = every check passed; `1` = at least one check failed (the running
   deployment is NOT the merged contract); `2` = no failures but something
   could not be verified — read the `SKIP` reasons; `3` = **refused**: this
   checkout is not the tree the service runs in, so nothing was graded. The
   script is read-only: it probes the `MainPID` listener on
   `https://127.0.0.1:11435`, reads the journald log and the capture tree, and
   never uploads a large body (the body-bound check declares an oversized
   `Content-Length` and sends zero bytes).
6. `curl -s http://127.0.0.1:11434/healthz` — verify it's back up
7. Watch logs: `journalctl -u guardian-llmprovider-gateway.service -f | grep -v healthz`

Steps 2–5 (plus the health probe behind step 6) are what
`scripts/self_deploy.py run` automates once the checkout tracks `main`; the
manual sequence above remains the fallback, and
`scripts/prepare_deployment.py --apply` stays the bootstrap when the checkout is
behind `main` or the live config needs reconciliation. The self-deploy path
refuses a fast-forward that would clobber a local change instead of repairing it.

### The restart sequence proves the tree, not just the code

The unit runs this checkout, so `systemctl restart` deploys whatever `HEAD` the
checkout is on — which is how a restart on 2026-10-29 would have deployed
`b30e027` (a feature branch 29 commits *behind* `main`) while every gate passed
([#85](https://github.com/m0nklabs/guardian-llmprovider-gateway/issues/85)).
The sequence is therefore **bootstrap from a `main` worktree when the checkout is
behind (below) → `scripts/prepare_deployment.py --apply` (which does the `git
checkout main && git pull --ff-only` and the config reconciliation) →
`scripts/pre_restart_check.py` → `sudo systemctl restart
guardian-llmprovider-gateway` → `scripts/verify_post_restart.py`**, and each
step now names the commit it is talking about: the gate's first step prints
`[PASS]/[FAIL]/[WARN] deployment head — on <branch> @ <sha>, origin/main <sha>,
N commits not in main` and FAILs when `HEAD` is not `origin/main` in either
direction (ahead: unreviewed work; behind: old code), when `app/` or `scripts/`
is dirty, and — with `--expect-head <sha>` — when `HEAD` is not the commit the
operator pinned; a dirty `config/global.settings.yaml` is only a WARN because
that file is runtime input and the live copy is the operator's local delta. The
verifier then prints `[INFO] deployed commit — source=deployed-tree` (and
`deployed_commit` in `--json`), read from `/proc/<MainPID>/cwd` →
`git -C <root> rev-parse HEAD`, so a green verdict names what it graded. Neither
line is a verdict on its own: an unprovable head is a `SKIP`, never a pass, and
a deliberately old deployment is legitimate.

**The first run on a checkout behind `main`** is the one case where the tool
cannot start from its own tree: neither `scripts/prepare_deployment.py` nor its
sibling `scripts/pre_restart_check.py` exists there yet, and a copy of the file
dies on the import. Bootstrap from a `main` worktree and point `--repo` at the
live checkout:

```bash
cd /home/flip/guardian-llmprovider-gateway && \
  git fetch origin && \
  git worktree add --detach /tmp/main-tool origin/main && \
  /home/flip/guardian-llmprovider-gateway/venv/bin/python \
      /tmp/main-tool/scripts/prepare_deployment.py \
      --repo /home/flip/guardian-llmprovider-gateway
```

That is the plan; re-run the last command with `--apply` appended — still from
the worktree, because the live tree has neither script until that switch lands.
The code runs from the `main` worktree; the plan and the writes target the live
checkout. After that switch the tool runs normally from its own tree and the
sequence above applies unchanged.

### Self-deploy — gated, detached, with rollback

The loop owns the deploy duty, but a restart must never run inline: it drops the
agent's own model traffic. `scripts/self_deploy.py` splits a deploy in two, with
the systemd unit — not the agent turn — as the only thing that restarts anything.
It lives in this repository, not in a gitignored `.scratch/` directory, so it is
reviewed, tested and survives a host migration.

The procedure, from a checkout that tracks `main`:

1. **Preflight (no checkout/state/service change).**
   `./venv/bin/python scripts/self_deploy.py preflight` proves the tree is the one the unit runs, that the unit is loaded,
   that sudo is passwordless for the complete `systemd-run` and
   `systemctl restart <unit>` commands the worker runs (a cached terminal ticket
   does not reach the detached worker, and an argument-restricted rule counts
   only when it names exactly that argv — e.g. `systemctl status` does not
   authorize `systemctl restart`) and that no self-deploy
   is pending, then runs
   `scripts/pre_restart_check.py` in that tree with `--expect-head
   <origin/main>`. It refuses when the checkout is not on `origin/main`; `run`
   fast-forwards first and gates the result.
2. **Run.** `./venv/bin/python scripts/self_deploy.py run` (add `--dry-run` to
   print the commands without changing anything). In order, it:
   - fetches `origin/main` and refuses unless the target is exactly that tip;
   - refuses when `app/` or `scripts/` is dirty, when the checkout has diverged
     from `main`, when a local change or untracked file would be overwritten,
     when a locally **ignored** file would be overwritten because the target
     starts tracking it (`git status` hides those, so the check compares the
     changed paths against `HEAD` and the working tree directly and the merge
     runs with `--no-overwrite-ignore`), when the index holds staged changes the
     delta capture cannot represent,
     when untracked data sits under a tracked path a rollback would restore,
     when the tree is not the unit's `WorkingDirectory`, or when
     `guardian-self-deploy.timer`/`.service` is still active;
   - captures the tracked-but-uncommitted local delta (notably
     `config/global.settings.yaml`) as
     `data/self-deploy/local-delta-<run>.patch`;
   - fast-forwards with `git merge --ff-only <origin/main>`;
   - runs the gate in the deployed tree, pinned with `--expect-head`; a red gate,
     an interrupted gate or an unwritable gate log restores the previous commit
     and the captured delta, and schedules nothing;
   - re-fetches `origin/main` after the gate, so a main that moved mid-run
     cannot be scheduled; an interrupted re-fetch (or interrupt before the
     submission) restores the previous checkout and the delta like a red gate
     and records `interrupted_before_schedule`;
   - submits `sudo -n systemd-run --unit=guardian-self-deploy --on-active=+5s
     --collect --uid=<user> --gid=<group> --working-directory=<checkout>
     <venv-python> scripts/self_deploy.py execute ...` and prints exactly what
     will fire. The agent turn ends before the timer fires.
3. **The transient unit.** After the delay it waits (bounded, and longer than
   `run` can hold the lock while it submits) for `run` to
   release the state lock, rechecks that `HEAD` is the gated commit and that
   `app/`/`scripts/` did not change after the gate, then restarts
   `guardian-llmprovider-gateway`, polls `scripts/verify_post_restart.py --json`
   (only exit `0` counts; `1`/`2`/`3` are not proof) and writes `deployed`,
   `rolled_back` or `rollback_failed` to the state file. On failure it runs
   `git reset --hard <previous>`, re-applies the captured local delta and
   restarts the previous commit. A rollback counts as complete only when the
   checkout **and** the delta are restored; a capture the state recorded as
   non-empty that is now missing, empty or unappliable counts as lost, and it
   records `rollback_failed` and exits non-zero rather than claiming success.
4. **Next run.** The current session usually does not survive the restart.
   `./venv/bin/python scripts/self_deploy.py status` reports the planned run,
   its gate, the health attempts and the final outcome; `--json` is the
   machine-readable form. A `planned`/`gated`/`scheduled` record without an
   execution
   means the unit has not recorded an outcome — check `systemctl status
   guardian-self-deploy` and the journal before doing anything else.

State, logs and the delta patch live under `data/self-deploy/` (gitignored;
the directory is created `0700`, files are `0600`, history is capped at 20 runs). The tool never
pushes, never force-updates and never merges: a diverged checkout or a
conflicting local change is a refusal, not something it repairs. Exit codes:
`0` success, `1` refused / gate failed (worker: a complete rollback), `2`
operational error / failed or incomplete rollback, `3` another self-deploy is
pending or holds the state lock.

**What the tests do not prove.** The refusal logic and the exact transient-unit
argv are tested against real throwaway git repositories; systemd, sudo and the
verifier execution are faked there. A green suite does not prove that a real
restart succeeds — the unit's health poll is what proves a deployment, and the
first real self-deploy must be observed through `status` and the journal.

### What the post-restart verifier checks

One line per item, and **every line names its source** (`source=process`,
`live-api`, `deployed-code`, `deployed-config`, `deployed-file`, `journal`), so
a reader can tell a process fact from a file fact: service identity (`MainPID`
owns `127.0.0.1:11435`, not just `active`), the queue wait budget, capture media
modes (`0750` directory / `0640` files), the removed `get_version` (the module
the process *loaded*, parsed from `/proc/<MainPID>/cwd`, plus a `404` on
`/api/version`), privilege-scope grace (a `scope-grace` line in the journal), the
`/metrics` gate (`401` anonymous), the **live** destination-policy source and the
flagging of the `192.168.1.245` cleartext hops (read from `/api/status` →
`policy`, never from a YAML file next to the script), admission bounds (queue
depth, resolved body bound, `guardian_admission_rejections_total`), the
metadata-only audit record, the `Bearer`-free log invariant, `/v1` endpoint
confinement, the backend-death seam on `/api/status`, plus the retained
key-store, config-merge and cloud-catalog-credential checks.

**The tree guard.** Before any check runs, the script asks the service where it
lives (`/proc/<MainPID>/cwd`, cross-checked with `systemctl show -p
WorkingDirectory`) and compares that with its own checkout. A different tree — or
a service that is down, so the tree cannot be determined — is **refused**
(exit `3`, both paths named, no verdict printed). This is the whole point: a
verifier that grades another checkout must not print `PASS` for code that is not
running ([#84](https://github.com/m0nklabs/guardian-llmprovider-gateway/issues/84)).

Run it **as the service user** (or root) for that reason: `/proc/<MainPID>/cwd`
must be readable. The unit's `WorkingDirectory` is only a cross-check, never
evidence — a `daemon-reload` can change it without restarting the process, so an
unreadable cwd makes the tree unknown and the run refuses instead of guessing.

`--allow-foreign-tree` is for **review and CI only**: it lets the run proceed
from any checkout, but every check whose source is not the live HTTP API reports
`SKIP` with *"does not prove the deployment"* instead of a verdict, and the run
ends with an explicit "this run graded <script tree>, not the deployment". It
never turns a process-level check into a PASS.

A `FAIL` on a config-derived item (destination allowlist source, admission
bound) means the *live* `config/global.settings.yaml` has no such block and the
service is running on the shipped default: merge the block from the repository
copy (both are hot-reloadable) and re-run the verifier.

A `SKIP` means the verifier could not verify that item and says why — a missing
scoped key (`admin`, `capture-export`), no media file written since the restart,
a grace window that already closed, or a foreign-tree run. It is never a quiet
PASS.
