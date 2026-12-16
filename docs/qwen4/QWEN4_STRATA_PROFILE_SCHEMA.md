# Strata per-model configuration — field schema

> Proposal for `caretaker#40`'s next step: per-model Strata configuration in
> caretaker's model registry, the way llama models already work.
> Status: **proposal, not implemented.** Nothing in caretaker is changed by this file.
> **Decisions taken by the caretaker owner (Loopwarden, 2026-12-08)** are folded in and
> marked *[decided]*; they override this document's earlier proposals where they differ.
> Grounded on measurements from 2026-12-07/08; sources are named per field.
> Companion: [`QWEN4_DEPLOYMENT.md`](QWEN4_DEPLOYMENT.md) §7 and
> [`QWEN4_EXPERIMENT_LOG.md`](QWEN4_EXPERIMENT_LOG.md) S13c–S13e.

## 1. Design decision: the schema produces a profile

`strata serve` takes exactly one start parameter, `--profile CONFIG.json`, and that
file is Strata's own format (27 keys; it already contains `args`, `args_derived`,
`args_written`, `exe`, `gpu`, `layer_split`, `arch`, `tokenizer`, …).

So this schema does **not** describe twenty env variables. Caretaker holds the fields,
**generates the profile**, and starts the engine with it:

```
models.local.settings.yaml (caretaker)
        │  strata: { …fields… }
        ▼
caretaker writes  <state>/strata/<model>.profile.json
        ▼
strata serve --profile <state>/strata/<model>.profile.json --port … --ready-file …
```

Why generate rather than store a hand-written profile path:

- **Config lives where the operator expects it.** A `profile:` path is a second config
  system beside the registry — the thing Loopwarden's requirement 1 forbids.
- **The adapter keeps owning only the start contract.** It already owns
  `--profile`, `--engine`, `--host`, `--port`, `--parallel`, `--ready-file`
  (`CONTRACT_FLAGS`). Generation keeps that seam intact: caretaker produces the input,
  the adapter passes it through.
- **The generated file is disposable and comparable.** Regenerating on every start
  makes drift visible; a checked-in profile rots silently.

The generated profile must be **byte-stable** for identical inputs (sorted keys, no
timestamps) so a diff means a real config change.

## 2. The model block

```yaml
qwen4-35b-a3b-strata:
  kind: strata                    # discriminator; llama entries omit it (current behaviour)
  engine: strata                  # REQUIRED — model-level, never provider-level
  context: 262144                 # used both to generate the profile and as the Guardian
                                  #   context metadata; single source of truth
  max_concurrency: 1
  exclusive_gpu: true             # this model occupies both cards while loaded
  strata:
    family: qwen4-35b-a3b
    model: UD-Q4_K_XL
    data_dir: /home/flip/models/strata
    kv: int8
    gpu: [0, 1]
    layer_split: auto
    loop: off
    vision: on
    mtp: auto
    ple: null
    parallel: 1
    prefill: null
    vram_reserve_mib: null
```

## 3. Field reference

`REQ` = required. Values in *Value* are what was measured working on this host; the
*Evidence* column says where that comes from.

| Field | Type | Value | Default | Evidence |
| --- | --- | --- | --- | --- |
| `kind` | enum `llama`\|`strata` | `strata` | `llama` | discriminator; keeps existing entries unchanged |
| `engine` | enum `strata`\|`strata-q4-lite` | **`strata`** | none, **REQ** | `q4-lite` has no `--layer split` in `--help` and cannot split ([LOG S13d](QWEN4_EXPERIMENT_LOG.md#s13d-q4_lite-in-the-engine-path-does-not-mean-the-lite-engine)); the shape dir named `q4_lite` ships the full `strata` binary |
| `context` | int | `262144` | none, **REQ** | loads and serves; `/v1/models` reports `max_model_len 262144` ([LOG S13c](QWEN4_EXPERIMENT_LOG.md#s13c-route-c-at-deep-prompts-and-with-looping-2026-12-08)). *[decided]* **caretaker-only for now**, and it is the single place this number lives. Phase 3 publishes it through `/strata/status` so Guardian's local-provider path can use it as its `/props` equivalent; Guardian must not read caretaker's registry directly |
| `max_concurrency` | int | `1` | `1` | `--parallel 3` bought ~25 % aggregate for ~3× per-request latency ([LOG S10](QWEN4_EXPERIMENT_LOG.md#s10-route-b-operational-facts)) |
| `exclusive_gpu` | bool | `true` | `true` | measured **24 232 MiB total** at 262 144 without loop, **24 554 MiB** with loop, 24 296 MiB at ctx 32k; 5060 Ti at 93 %. *[decided]* the lease is taken on the **total** via the existing `VramScheduler.acquire(model, size_mb)` — per-card split is diagnostics, not policy, because placement is not predictable before start ([LOG S13c](QWEN4_EXPERIMENT_LOG.md#s13c-route-c-at-deep-prompts-and-with-looping-2026-12-08)) |
| `strata.family` | str | `qwen4-35b-a3b` | none, **REQ** | engine argv; selects the shape component and the model catalogue |
| `strata.model` | str | `UD-Q4_K_XL` | none (or `model_path`) | one of `model`/`model_path` is required |
| `strata.model_path` | path | — | `null` | alternative to `model`; **does not work today** for our folder (rejected: *"this is not a model size Strata knows"*, also with `--custom-label` and with symlinked shards). Documented so nobody assumes it works |
| `strata.data_dir` | path | `/home/flip/models/strata` | none, **REQ** | must come from config, never an adapter default; moving it by hand makes Strata re-download 37 GB ([LOG S13e](QWEN4_EXPERIMENT_LOG.md#s13e-relocating-the-data-directory-what-broke-and-why-2026-12-08)) |
| `strata.kv` | enum `int8`\|`q4_0`\|`k8v4`\|`fp16` | `int8` | `int8` | engine default; 24,2 GiB total at 262 144. `fp16` needs ~5 GiB for KV alone and would not fit ([LOG S13c](QWEN4_EXPERIMENT_LOG.md#s13c-route-c-at-deep-prompts-and-with-looping-2026-12-08)) |
| `strata.gpu` | list[int] | `[0, 1]` | all cards | engine log: `layers 0-15 (CUDA0), 16-39 (CUDA1)` |
| `strata.layer_split` | `auto`\|int | `auto` | `auto` | auto chose 16 with a stated reason (K=2 would leave a card idle, #1616); `--layer-split N` is the manual lever (#2644). Manual is **unmeasured** |
| `strata.loop` | bool | `false` | `false` | costs ~32 % decode at ctx 32k and ~55 % at 262 144; **quality benefit unmeasured** — that is its purpose, so do not default it on |
| `strata.vision` | enum `off`\|`on`\|`gpu`\|`cpu` | `on` | `on` | `--vision` present in a working argv; `Vision.strata` is never opened ([LOG S13c](QWEN4_EXPERIMENT_LOG.md#s13c-route-c-at-deep-prompts-and-with-looping-2026-12-08)) |
| `strata.mtp` | enum `on`\|`off`\|`auto` | `auto` | `auto` | engine argv `--mtp …/mtp-rt --spec 3`; mmproj-adjacent sidecar is real |
| `strata.ple` | enum `q4`\|`q8`\|null | `null` | `null` | the PLE table is read from our GGUF shard 2 (10,7 GiB); `PLE-Q8_0.gguf` is never opened |
| `strata.parallel` | int | `1` | `1` | see `max_concurrency` |
| `strata.prefill` | int\|null | `null` | engine default 4096 | leak guard: a too-large prompt path with little free VRAM fails with *"the GPU has too little free VRAM for the prompt path"* and suggests `--prefill 512` |
| `strata.vram_reserve_mib` | int\|null | `null` | engine default 512 | engine argv shows `--vram-reserve-mib 512` |
| `strata.vram_assert_tolerance_mib` | int | `750` | `750` | *[decided, proposed by the owner]*: after start, compare measured `nvidia-smi` usage against what the lease reserved. The footprint is **configuration-dependent** (24 232 / 24 554 / 24 296 MiB measured), so a derived lease can be wrong silently — this turns the lease from an assumption into an assertion. Exceeding it is a warning at minimum; for `exclusive_gpu: true` a fail is defensible |

**Not in the schema, deliberately:** `--port`, `--host`, `--ready-file`, `--engine`
(as a CLI value) are the adapter's `CONTRACT_FLAGS`. Duplicating them in the model
block would let the engine bind one port while readiness probes another.

## 4. Generation contract

Given a model block, caretaker writes a profile whose keys are exactly what
`strata serve` accepts. Minimum contents, translated from the measured argv:

```
--pack        <data_dir>/packs/<family>-<model-slug>
--native      <data_dir>/models/<family>/trunk40.gguf
--ple-gguf    <data_dir>/models/<family>/<gguf shard carrying the PLE table>
--expert-profile <data_dir>/models/<family>/expert-profile-40x256.bin
--mtp         <data_dir>/models/<family>/mtp-rt
--max-context <context>
--kv          <kv>
--layer-split <layer_split>
--prefill     <prefill or 4096>
--vram-reserve-mib <reserve or 512>
--loop-adapter … --loop-passes 2 --loop-coda universal     (only when loop: true)
```

Rules the generator must follow, each one paid for already:

1. **Never rewrite `data_dir`.** Read it from the block; if it is missing, fail the
   start with a clear error instead of inventing a default.
2. **The profile lives in caretaker's state dir, not in `config/`.** *[decided]*
   `$XDG_STATE_HOME/caretaker/strata/<model>.profile.json`
   (`~/.local/state/caretaker/strata/`), regenerated on every start, byte-stable. Two
   reasons, and the second is the owner's: it is disposable, **and** `config/` is
   operator-owned — an agent-rewritten file does not belong beside files the agent may
   not touch. It also never becomes a model artifact that has to be migrated with the
   weights.
   **The adapter does not write this file.** Caretaker's config layer generates it and
   hands over only the path through `CARETAKER_STRATA_PROFILE`, so the adapter keeps its
   "one start parameter" property.
3. **Fail closed on an unknown field.** A silently dropped flag is how the loop
   measurements were wrong for a day ([LOG S12](QWEN4_EXPERIMENT_LOG.md#s12-looping-done-properly-supersedes-s7)).
4. **Verify after start, not just before.** The adapter's ready-file already separates
   `api_state` from `model_state`; keep requiring both at `ready`.
5. **Verify the layer split actually happened — on the stage count, not on a string.**
   The **success** condition is a matching line with `N >= 2`; fail when the line is
   absent or reports `N < 2`:

   ```
   ^.*layer split across ([0-9]+) GPUs.*$
   ```

   *[decided]* adopted into caretaker's acceptance procedure. Measured on the logs
   already on this host (checked 2026-12-08):

   | Log | `layer split` | `across N GPUs` | `not on a layer split` |
   | --- | ---: | ---: | ---: |
   | single-card runs (`compact-*`, `ultra-*`) | **0** | 0 | 0 |
   | split run, ctx 32k | 20 | 1 | 1 |
   | split run, ctx 262 144 | 166 | 8 | 7 |

   Two traps this closes. **A single-card run logs no `layer split` line at all**, so
   "line absent" does work as a failure signal. But **a successful split run also logs
   `not on a layer split`** (the adaptive-overlap line), so a check on the phrase — or on
   that negation — answers wrongly in the plausible direction. Only the stage count is
   the property.

   The same line carries the configured value (`… (split auto)`), which makes it the
   natural place to verify a future manual `layer_split` too.
6. **Log what was actually started.** *[decided, added by the owner]* on every start —
   including a successful one — record model, engine binary, GPU list and the observed
   layer split. A start can refuse with exit code 0 and one line on stdout; its mirror
   image is a start that succeeds with the wrong configuration. The two are only
   distinguishable if the argv is written down.

## 5. Example: generated profile (abridged)

```json
{
  "arch": "qwen4exp_q4_lite",
  "exe": "component:strata-q4-lite",
  "gpu": [0, 1],
  "host": "127.0.0.1",
  "layer_split": "auto",
  "port": 11460,
  "args": ["--pack", "/home/flip/models/strata/packs/qwen4-35b-a3b-ud-q4_k_xl",
           "--native", "/home/flip/models/strata/models/qwen4-35b-a3b/trunk40.gguf",
           "--max-context", "262144", "--kv", "int8", "--layer-split", "auto"]
}
```

**`exe` is not the engine variant.** `component:strata-q4-lite` names the *shape*
component for the Qwen4-lite family, and that component ships the full `strata` binary
(verified: `strata 0.1.77`, supports `--layer split`). The `engine` field in the model
block decides the component; do not infer capability from this string.

## 6. Decisions and what remains open

Settled with the caretaker owner on 2026-12-08:

| Question | Decision |
| --- | --- |
| Where do generated profiles live? | `~/.local/state/caretaker/strata/<model>.profile.json`; `config/` stays operator-owned and the adapter never writes the file |
| How is exclusivity expressed? | Reuse `VramScheduler.acquire(model, size_mb)` with the **total** footprint (~24,3 GiB); per-card reservation is meaningless because placement is not knowable before start |
| Does `context` reach Guardian? | Not yet. Caretaker-only; phase 3 publishes it via `/strata/status` as the local-provider's `/props` equivalent |
| Manual `layer_split`? | `auto` is the only value with evidence. A manual value must pass the same `layer split:` verification rule before it is supported |

Still open, in this document's own terms:

1. **The lease value is configuration-dependent**, not a constant: 24 232 MiB at
   262 144 without loop, 24 554 MiB with loop, 24 296 MiB at ctx 32k. The generator
   derives it from the fields that shape the footprint (context, kv, loop) rather than
   hardcoding one number — **and asserts it after start**
   (`strata.vram_assert_tolerance_mib`), because a derived lease that is wrong is a
   silent exclusivity leak rather than a visible error. Derivation alone is an
   assumption with arithmetic behind it; derivation plus assertion is a property.
2. **The profile is untracked until the implementation lands** (owner's call): a
   document describing configuration that does not exist yet is a promise, not
   documentation. It moves into the same pull request as the per-model work.
