# Qwen4-35B-A3B — deployment contract

> **Status (consolidated 2026-12-08).** Qwen4-35B-A3B is **deployed** on this host:
> the engine swap, the caretaker registry entry and the Guardian provider entry were
> executed with operator approval on **2026-12-06 16:34Z** (§5b). That is the last
> *documented* production state.
>
> This consolidation pass changed documentation only. **No live re-verification was
> performed while writing it** — nothing was started, loaded, measured or restarted.
> The most recent live observation comes from the 2026-12-07 → 08 measurement session
> (caretaker reported `qwen4-35b-a3b` loaded, `llama-server` answered `200`, VRAM
> 8 273 / 13 077 MiB); treat that as a session observation, not a deployment
> verification. Re-run §6a before relying on the deployment being healthy today.
>
> Scope: this file is the **current operational contract** — what runs, which flags,
> what is proven, how to verify, how to roll back, what is undecided. Measurement
> history, failed experiments and superseded conclusions live in
> [`QWEN4_EXPERIMENT_LOG.md`](QWEN4_EXPERIMENT_LOG.md). Serving background, model
> budget and context policy live in
> [`QWEN4_INTEGRATION_SPEC.md`](QWEN4_INTEGRATION_SPEC.md).

## 0. How to read a number in this contract

Performance and behaviour figures carry one of these labels. Configuration facts
(paths, flags, hashes, the registry entry) are the record of what is deployed and are
not evidence claims — they are reproduced verbatim from the running configuration.

| Label | Meaning |
| --- | --- |
| **[M]** | Measured on this host, with the conditions stated in the same block |
| **[O]** | Observed — a log line or a system state, without a controlled comparison |
| **[I]** | Inferred from other verified facts |
| **[H]** | Hypothesis; plausible, not established |
| **[U]** | Unknown; explicitly no conclusion |

A throughput number without its **prompt depth, context allocation, weights, GPU
placement, sampling/MTP state, cache state and measurement method** is not
comparable to another number, and must not be quoted as if it were. Where a table
below lacks one of those, the gap is stated rather than filled.

**Three routes are in play and they are not interchangeable.** Mixing them produced
two wrong conclusions during the experiments:

| Route | Engine | Weights | GPUs | Status |
| --- | --- | --- | --- | --- |
| **A** | llama.cpp `2ed8d09` + PR #33682 | our `UD-Q4_K_XL` GGUF | `--tensor-split 0.40,0.60`, both cards | **production** |
| **B** | `strata-q4-lite` (standalone) | `.strata` packs | **one** card, no layer split | measured, not deployed |
| **C** | `strata` (full engine) | the same `UD-Q4_K_XL` GGUF | **layer split**, both cards | measured at ≤32K only, not deployed |

## 1. Engine

| Item | Value |
| --- | --- |
| Source | llama.cpp commit `2ed8d09` + [PR #33682](https://github.com/ggml-org/llama.cpp/pull/33682) (`qwen4exp-qsa-kv-rows`, 2 CUDA files, +32/−27) |
| Path | `/home/flip/llama_cpp_pr33682/build/bin/llama-server` |
| Build | CUDA 13.1, `sm_86;sm_120`, Release, default FA-quant pairs, CUDA graphs on |
| Relocatable | yes — `patchelf --set-rpath '$ORIGIN'` on 116 ELF files; the build originally carried an absolute RUNPATH into its cache directory |
| Hashes | `data/qwen4-engine-20261206.sha256` |

Caretaker selects its binary through `LLAMA_SERVER_BINARY` or
`LLAMA_CPP_OFFICIAL_ROOT` (`caretaker/paths.py`), so a switch needs no code change.
The official build and its checkout at `/home/flip/llama_cpp_official` are untouched
and remain the fallback.

**Why this patch**: with a `q8_0` KV cache, sparse flash-attention decode on
`qwen4exp` fell back to a dense kernel that reads every cell; the patch routes it to
the sparse MMA kernel. That is the documented mechanism.

> **Correction 1 (consolidation 2026-12-08).** This section previously read
> *"measured gain on this box: decode +45 % at 256K context"*. **No such measurement
> is on record.** The evidence directory holds four files and none compares the
> patched engine against the unpatched one. The `+45 %` figure matches the **MTP
> A/B** (98,4 vs 68,0 tok/s) at short context, a different variable. The patch is
> justified by its mechanism and by serving every model the official build served
> (9/9 in [`LOG` L10](QWEN4_EXPERIMENT_LOG.md#l10-full-model-matrix-through-guardian-2026-12-06-2305z)),
> **not** by a speed claim.
>
> **Correction 2 (2026-12-08, found while measuring route C). — the patch is not
> running in production.** `caretaker/.env` names the patched binary, but the
> serving process is started by the `llama-server.service` unit, and that unit sets
> the binary itself and deliberately does **not** read `caretaker/.env`:
>
> ```
> # systemctl cat llama-server
> # … Deliberately NOT EnvironmentFile=caretaker/.env
> Environment=LLAMA_SERVER_BINARY=/home/flip/llama_cpp_official/build/bin/llama-server
> ```
>
> Measured: the process on :11440 resolves to
> `/home/flip/llama_cpp_official/build/bin/llama-server`, and the two binaries have
> different digests (`6a679bce…` official vs `fe32e360…` patched). So §5b step 2
> changed a value that the unit overrides, and **every figure in this contract was
> taken on the unpatched official build.**
>
> [O] Switching engines therefore means editing the **unit** (or its drop-in), not
> `caretaker/.env` alone. That is a production change and is left open in §8 rather
> than performed here.

## 2. Launch preconditions

Every launch — manual or via caretaker — must satisfy both, or the numbers and the
GPU assignment are meaningless.

1. **`CUDA_DEVICE_ORDER=PCI_BUS_ID`** (or an explicit `CUDA_VISIBLE_DEVICES` UUID
   list in that order). Without it CUDA enumerates fastest-first, so CUDA0 becomes
   the RTX 5060 Ti and CUDA1 the RTX 3060 — **every `--tensor-split` then means the
   opposite of what it says**. Production sets this in `scripts/start_llama.sh:28`;
   caretaker pins the order with a UUID list.
2. **Record `load average`** before and after any benchmark. Do not assume it
   explains what it does not: a controlled A/B/A on this host showed prefill
   *faster* at load 12,72 than at 7,88
   ([`EXPERIMENT_LOG` S16](QWEN4_EXPERIMENT_LOG.md#s16-the-prefill-investigation-no-conclusion)).
   The instruction is to record the figure so a comparison stays interpretable, not
   a claim that load dominates.

Verified order with the lock: `CUDA0 = RTX 3060 (11 930 MiB)`,
`CUDA1 = RTX 5060 Ti (15 909 MiB)` [O].

## 3. Registry entry (applied 2026-12-06)

Rendered through caretaker's own `_build_args_string`; this is the entry **in
production**, not a proposal:

```
-m …/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf -c 262144 -ngl 99
-ctk q8_0 -ctv q8_0 --host 127.0.0.1 --port 11440 --slot-save-path ~/llama_slots
--load-mode none --tensor-split 0.40,0.60 --mmproj …/mmproj-BF16.gguf
-b 4096 -ub 1024 --cpu-moe --moe-cache-mib 9000 --jinja -fa on
--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU
--ple …/engram/Qwen4-35B-A3B-engram-Q8_0.gguf_file -np 1
--spec-type draft-mtp --spec-draft-n-max 2
--temp 1.0 --top-p 0.95 --top-k 20 --min-p 0.0 --presence-penalty 0.0 --repeat-penalty 1.0
```

```yaml
qwen4-35b-a3b:
  path: /home/flip/models/gguf/qwen4-35b-a3b/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf
  total_layers: 41
  benchmark_context_limit: 262144
  context: 262144
  ngl: 99
  kv_type: q8_0
  n_slots: 1
  tensor_split: 0.40,0.60
  mmproj: /home/flip/models/gguf/qwen4-35b-a3b/mmproj-BF16.gguf
  extra_args: >-
    -b 4096 -ub 1024 --cpu-moe --moe-cache-mib 9000 --jinja -fa on
    --load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU
    --ple /home/flip/models/gguf/qwen4-35b-a3b/engram/Qwen4-35B-A3B-engram-Q8_0.gguf_file
    -np 1 --spec-type draft-mtp --spec-draft-n-max 2
    --temp 1.0 --top-p 0.95 --top-k 20 --min-p 0.0 --presence-penalty 0.0 --repeat-penalty 1.0
  cuda_visible_devices: GPU-90e13f28-c001-c740-e848-110c3f713f16,GPU-d7034f73-6baf-8727-cacd-975f53de70ac
```

**Two caretaker behaviours this entry works around**, both candidates for a cleaner
fix in caretaker itself:

- `caretaker/manager.py:995` hardcodes `--load-mode none`. The later `--load-mode
  mmap` from `extra_args` wins (llama.cpp: *"specified multiple times … only last
  value will be used"*), so lazy serving works, but the arg string carries a
  contradiction. A `load_mode` config key would remove it.
- `caretaker/manager.py:1063` emits `--parallel` **only when `n_slots > 1`**, so
  `n_slots: 1` is silently ignored and the server starts with its default slot
  count. That is why `-np 1` sits in `extra_args`: without it the 262 144 context
  would be divided across slots.

**Guardian is a second, separate registration point.** Caretaker serving a model is
not enough: `config/providers/ai-kvm2-local.settings.yaml` carries its own `models:`
whitelist, and without an entry there the model is absent from `/v1/models` and
returns `404 model_not_served` [O]. That file is read live; no Guardian restart is
needed (§5b).

## 4. Proven performance and limits (route A)

### 4.1 Conditions these numbers were taken under

Unless a row says otherwise: `-c 262144`, `-ctk q8_0 -ctv q8_0`,
`--tensor-split 0.40,0.60`, `--cpu-moe` with `--moe-cache-mib 9000`,
`-b 4096 -ub 1024`, MTP `--spec-draft-n-max 2`, `-np 1`, lock on,
`temperature=0` (greedy), warm decode passes, prefix extended via `cache_prompt`,
load average recorded per row.

**Decode speed depends on the prompt tokens actually in context, not on `-c`.** An
earlier note read "98 tok/s at 256K"; that was a 16,4K-token prompt on a 256K
allocation — a different thing.

### 4.2 Decode depth curve

| Prompt tokens in context | Decode | Load average |
| ---: | ---: | ---: |
| 16 400 | 98,4 tok/s | 2,6 |
| 116 000 | 62,4 tok/s | 2,8 |
| 232 000 | 52,8 tok/s | 3,1 |

[M] Measured in one server window so the last two rows share a load regime:
**−15 % from 116K to 232K**.

### 4.3 The tensor-split cliff

[M] Interleaved A/B, 16,4K prompt: split `0.40,0.60` gives ~86 tok/s, `0.41,0.59`
gives **47 tok/s**, and lower loads do not explain it — the 0.41 run had the lowest
load of the series. **A one-percent shift halves decode.**

Consequence: **the split is a load-bearing parameter, not a balancing choice.** Pin
it at `0.40,0.60` or lower; never raise CUDA0's share above `0.40`, and treat any
change as requiring the same A/B. [H] The plausible mechanism is a layer-count
boundary moving the MTP/nextn layer onto the slower 3060; unproven.

### 4.4 Context ceiling

Probed as **model loads only** — no speed claim ([M], [`LOG` L5](QWEN4_EXPERIMENT_LOG.md#l5-context-ceiling-with-the-lock-and-mtp-enabled)):

| Context | Result |
| ---: | --- |
| 393 216 (384K) | loads at 0.40,0.60 with VRAM well inside both cards — **comfortable ceiling** |
| 458 752 (448K) | loads at 0.45,0.55 or 0.50,0.50, one card ~97 % used, **no margin for a second workload** — absolute maximum |
| 524 288+ | fails on **GPU0** (the 12 GiB 3060 is the binding constraint) |

[U] **Decode at 384K/448K is unmeasured.** One prefill at that size costs 14–17
minutes at the observed prefill rate.

### 4.4a VRAM is shared with ComfyUI

[O] The box also serves ComfyUI (`/home/flip/venvs/comfy`), which was holding ~2,8 GB
on the RTX 5060 Ti during the final measurements. At `-c 262144` with MTP and cache
9000 the Qwen4 configuration uses 12 548 of 16 311 MiB on that card, leaving too
little for ComfyUI's runtime.

**Qwen4 at 256K and ComfyUI cannot both be resident.** Whoever starts second gets the
OOM, and any measurement taken while the other runs is not comparable. Check which of
the two is resident before diagnosing a load failure as a bug.

### 4.5 Prefill

| Condition | Prefill | Notes |
| --- | ---: | --- |
| ~16K warm | ~440 tok/s | [M] |
| ~25K | 569,8 tok/s | [M] load 2,39 |
| ~77K | 532,2 tok/s | [M] load 4,09 |
| 115 901 tokens at `-c 131072` | 442,4 tok/s (262,0 s) | [M] load 5,0 |

[M] Depth costs little for prefill (−6,6 % from 25K to 77K). **Measure with
`cache_prompt: false`** — a repeated prompt reports 16 873 tok/s, which is the
prompt cache answering, not prefill.

### 4.6 Quality bounds — what is and is not established

| Claim | Evidence | Bound |
| --- | --- | --- |
| `q8_0` KV is not obviously lossy **at 4 096 context** | PPL 3,6295 vs 3,6326 for f16, ratio 0,99915 ±1,6 % [M] | **A 4K perplexity run says nothing about 128K or 256K.** No long-context PPL exists. |
| Sampling defaults land as server defaults | `/props` reports `temperature 1.0`, `top_k 20`, `top_p 0.95`, `min_p 0`, `repeat_penalty 1.0` [O] | Verified as configuration, not as output quality |
| Response quality | — | **Not measured for route A at all.** No benchmark, no eval set, no PPL at production context. |

Do not describe this deployment as "quality-preserving at 256K". The evidence
supports "the KV quantisation did not visibly degrade a 4K perplexity run", and
nothing more.

## 5. Serving defaults, and the switch that was executed

### 5.1 Sampling (model card)

Thinking mode defaults: `temperature=1.0, top_p=0.95, top_k=20, min_p=0.0,
presence_penalty=0.0, repetition_penalty=1.0`, passed as llama-server defaults via
`extra_args` so clients that omit them get the intended behaviour. Clients can still
override per request. The 4.2 benchmarks used `temperature=0` deliberately (greedy,
comparable) and are **not** a statement about serving quality.

[O] Verified as real defaults: `/props` →
`default_generation_settings.params` reports the values above, and three identical
requests without sampling parameters returned three different answers, which only
happens with a non-zero temperature.

### 5a. RAM residency — an inference, not a disk measurement

Server RSS at the 128K configuration was 24,7 GiB against 23,0 GiB of weights and
20,3 GiB of engram [M]. **RSS alone does not show where the engram lives**: it
cannot distinguish pages mapped by the process from pages the kernel holds in the
page cache, and only I/O counters or major faults can.

[O] A later direct measurement on this host (2026-12-08) recorded **813 MB** of reads
and 1 711 major faults during a 25K prefill, with the page cache steady at
74,8 → 75,2 GB — i.e. the weights were resident, not being re-read. Details:
[`LOG` S16](QWEN4_EXPERIMENT_LOG.md#s16-the-prefill-investigation-no-conclusion).

Practical rule: record **process RSS, page-cache size and I/O counters** separately,
and never derive disk behaviour from RSS alone.

### 5b. Production switch — DONE 2026-12-06 16:34Z

Executed with operator approval. **Three** files changed. The pre-change copies were
initially written beside each file and later **moved out of the repositories** (so
they cannot be swept into a commit) to
`/home/flip/backups/qwen4-deploy-20261206/` (directory 0700, files 0600):

1. `/home/flip/caretaker/models.local.settings.yaml` — added the `qwen4-35b-a3b`
   entry (16 models then). Only appended; no existing line touched.
2. `/home/flip/caretaker/.env` — `LLAMA_SERVER_BINARY` →
   `/home/flip/llama_cpp_pr33682/build/bin/llama-server` (was
   `…/llama_cpp_official/…`). **This edit did not take effect**: the unit sets its
   own `LLAMA_SERVER_BINARY` and does not read this file — see the second correction
   in §1. The running server is the official build.
3. `config/providers/ai-kvm2-local.settings.yaml` — added
   `qwen4-35b-a3b: {brand: qwen}`.

**The third one was missing from the original plan** — see §3: Guardian's provider
file is a second registration point. No Guardian restart was needed; the provider
file is read live, and `/v1/models` went from 228 to 229 entries after the edit [O].

Verification performed at the time, in order [O]:

| Check | Result |
| --- | --- |
| `caretaker.service` restarted, binary picked up | env shows the patched path |
| `POST /ensure {"model":"qwen4-35b-a3b"}` | `ok`, `fresh_load`, 5,2 s |
| `/props` on :11440 | `n_ctx 262144`, temp/top_k/top_p/min_p/repeat_penalty as §5.1 |
| `/v1/models` via Guardian | `ai-kvm2-local/qwen/qwen4-35b-a3b` present (229 total) |
| chat completion via Guardian | `finish_reason stop`, correct Dutch answer, `reasoning_content` separate from `content` |
| regression `llama-3.2-3b` via Guardian | loads and answers on the patched engine |
| `/metrics` without key | still **401** |
| capture | `enabled: true`; status needs a `capture-export` scoped key (pre-existing) |

End state at that moment [O]: Qwen4 loaded, VRAM 8 121 MiB on the 3060 and 12 839 MiB
on the 5060 Ti.

> **Documented versus currently verified.** Everything in this subsection is the
> recorded state of 2026-12-06. It has not been re-verified in this consolidation
> pass; run §6a before depending on it.

**Thinking-model caveat**: a `max_tokens=120` request returned empty `content` with
`finish_reason: length`, because the whole budget went into reasoning. Allocate
several hundred tokens or the answer never arrives. Not a serving fault — the
reasoning arrived correctly under `reasoning_content` [O].

## 6. Verification and rollback

### 6a. Health checks to run before relying on the deployment

```bash
# 1. engine binary actually serving — the process, not caretaker/.env
PID=$(ss -tlnpH 'sport = :11440' | grep -oP 'pid=\K[0-9]+' | head -1)
readlink /proc/"$PID"/exe; sha256sum /proc/"$PID"/exe | cut -c1-16
grep LLAMA_SERVER_BINARY /home/flip/caretaker/.env   # what caretaker WOULD use — may differ

# 2. caretaker knows the model and reports the backend alive
KEY=$(grep '^CARETAKER_KEY=' /home/flip/caretaker/.env | cut -d= -f2- | tr -d "'\"")
curl -s -H "Authorization: Bearer $KEY" http://127.0.0.1:11441/status

# 3. backend answers and holds the intended context
curl -s http://127.0.0.1:11440/props | head -c 400

# 4. Guardian advertises the model (229 entries expected)
curl -s -H "Authorization: Bearer $KEY" http://127.0.0.1:11434/v1/models | grep -c qwen4

# 5. one real completion through Guardian (allocate ≥400 tokens for a thinking model)
```

Expected: the executable and digest tell you **which** engine serves, because there are two
builds on this host and the path alone is not the answer (`caretaker/.env` names the patched
`pr33682` build, `llama-server.service` sets the official one itself and deliberately does not
read `caretaker/.env` — §1 Correction 2). On this host the recorded state is
`/home/flip/llama_cpp_official/build/bin/llama-server` with digest `6a679bce…`; a digest of
`fe32e360…` means the patched engine is live (the switch §5b step 2 intended, still open in §8).
Then `loaded_model: qwen4-35b-a3b`, `backend_alive: true`, `n_ctx 262144`, the model present,
and `finish_reason: stop`.

**Measurement trap, keep it in mind for any test longer than five minutes**:
Guardian unloads the model after `idle_unload_minutes: 5`
(`config/providers/ai-kvm2-local.settings.yaml`), guarded by `active_requests > 0`
(`app/proxy/lifespan.py:341`). Traffic sent **directly to :11440** is invisible to
that counter, so a long request can be killed mid-flight:

```
20:41:45 Guardian: 💤 Idle for 5.4m (limit 5m) — auto-unloading to free VRAM
20:41:46 POST http://127.0.0.1:11441/unload → 200 OK
```

[O] Any measurement longer than five minutes must go through the gateway on 11434,
or refresh `last_request_time`.

### 6b. Rollback

Copy the three pre-change files back from
`/home/flip/backups/qwen4-deploy-20261206/` (matching names, mode 0600) and run
`systemctl restart caretaker`. The official build and its checkout are untouched, so
`LLAMA_SERVER_BINARY` can also simply be pointed back at
`…/llama_cpp_official/…`.

**Not rollback material**: the `.bak-*` files that still sit beside
`/home/flip/caretaker/models.local.settings.yaml` are from earlier, unrelated
operations (dated 2026-09-23, 2026-10-22, and a qwen3.6 removal). Use only the
`qwen4-deploy-20261206` directory for this deployment.

### 6c. Registry cleanup — see the log

The retired qwen3.8/gemma-4 entries, the `turbo4` → `q8_0` conversion and the disk
space outcome are historical:
[`LOG` L7–L8](QWEN4_EXPERIMENT_LOG.md#l7-engine-capability-gap--no-single-build-serves-everything).
Current fact: the seven retired model directories **no longer exist** on disk
(verified 2026-12-08); `~/models/gguf` holds 125 GB.

### 6d. Cold-start behaviour — see the log

Idle → loaded → answer was **25 s** for a 192-token thinking-model request [O].
Details: [`LOG` L9](QWEN4_EXPERIMENT_LOG.md#l9-cold-start-behaviour-2026-12-06-2253z).
A long first-token delay after a quiet period is the idle timer, not a fault.

### 6e. Model matrix — see the log

9 of 9 local models passed through Guardian on 2026-12-06, embeddings included; the
times include model swaps and are **not** throughput numbers.
Details and evidence file:
[`LOG` L10](QWEN4_EXPERIMENT_LOG.md#l10-full-model-matrix-through-guardian-2026-12-06-2305z).

## 7. Second engine: Strata — status and boundaries

Strata ([Niko1221/Strata](https://github.com/Niko1221/Strata), MIT) is installed at
`/home/flip/strata` (engine `strata-q4-lite`, `0.1.76`; control `0.2.28`) [O] with
model data in `~/.local/share/strata`, 141 GB as of 2026-12-08 [O]. **It is not in
production.** It was installed and measured as a second engine.

### 7.0 Where the model files live (single location)

Since 2026-12-08 **all model files live under `~/models`**; nothing model-related
remains under `~/.local/share/strata` (which keeps only engine components and the
install record, ~1.8 GB):

```
~/models/
├── gguf/<model>/                 our GGUF sets — llama.cpp production
│   └── qwen4-35b-a3b/            shards 36 GB + engram 21 GB + mmproj
└── strata/                       Strata's data root (settings.json data_dir)
    ├── models/qwen4-35b-a3b/     its own copy, derived trunk40.gguf, sidecars
    └── packs/                    per-model prepared artifacts (782 MB)
```

[O] The relocation used Strata's own `--data-dir ~/models/strata --move-data`, which
moved the 139 GB tree and updated `~/.config/strata/settings.json`. **Do not move that
tree by hand**: doing so first made Strata distrust the files (it re-downloaded 37 GB)
because its readiness check does not accept a file it did not place itself — not even
one whose SHA-256 matches the pin.

[M] The GGUF shards are **hardlinked** between `gguf/qwen4-35b-a3b/` and
`strata/models/qwen4-35b-a3b/` (same inode), so the 36 GB exists once on disk. This is
safe by observation: when Strata re-downloaded a shard it replaced the *name*, leaving
the canonical file untouched — which is exactly how the canonical copy survived the
recovery described in [LOG S13e](QWEN4_EXPERIMENT_LOG.md).

[O] Two artifacts here are large and **never opened by route C**: the `.strata` tiers
(Compact 11,5 + Balanced 22,6 + Ultra 28,1 = 62 GB) and `PLE-Q8_0.gguf` (21,8 GB).
Removing them is a separate operator decision, not taken.

### 7.1 Routes B and C are different systems

| | Route B: `.strata` packs | Route C: GGUF |
| --- | --- | --- |
| Engine | `strata-q4-lite` (standalone, reports `strata-q4-lite 0.1.75.1`, **no** layer split) | `strata` (full, reports `strata 0.1.77`; the `shapes/q4_lite/` path is a model-shape name, not the lite build — see [`LOG` S13d](QWEN4_EXPERIMENT_LOG.md#s13d-q4_lite-in-the-engine-path-does-not-mean-the-lite-engine)) |
| Weights | own packs, 11–27 GB per tier | our `UD-Q4_K_XL` GGUF, downloaded by Strata |
| GPUs | **one card only** — `--device <n>`; `--gpu` is an alias of it | **layer split** across both cards via `--gpu 0,1` |
| Layer split | **none** — upstream [#8000](https://github.com/Niko1221/Strata/issues/8000), open | works, upstream [#8011](https://github.com/Niko1221/Strata/issues/8011) |
| Depth behaviour | decode collapses with depth | flat to 32K (measured) |

[O] `CUDA_VISIBLE_DEVICES` cannot pin route B: Strata overwrites it on the engine
child with `0,1`. A per-card VRAM lease is therefore not achievable that way.

### 7.2 What route C has actually demonstrated

**Route C runs at production context.** Measured 2026-12-08 on engine **0.1.77**
(the install self-updated from 0.1.76 during the test), `--context 262144`,
`--kv int8`, `--gpu 0,1`, `--layer-split auto`, load average 11,6–14,2 (a busy host):

| Check | Result |
| --- | --- |
| Loads and serves at 262 144 | **yes** — `/v1/models` reports `max_model_len 262144`, `context_length 262144`, `status: loaded` [M] |
| VRAM, RTX 3060 | 9 063 MiB of 12 288 (**74 %**) [M] |
| VRAM, RTX 5060 Ti | 15 167 MiB of 16 311 (**93 %**) — **this is the tight card** [M] |
| Decode, short prompt (45 tok), 256 out | **96,7 / 127,2 tok/s** [M] |
| Decode at ~32K depth (31 888 tok), cache-warm, 3 runs | **121,2 / 122,2 / 118,4 tok/s** [M] |
| Route A at ~32K depth, same box | 46,1 tok/s (llama depth curve, §4.2) |

[M] The 262 144 allocation costs nothing at short context on this route: ~120 tok/s at
32K depth versus 94,4 tok/s measured on the earlier **32k-context** run. Route B, by
contrast, lost 2,9× going from ctx 32k to ctx 128k on the same depth — that penalty is
a route-B property, not an engine property.

**Earlier measurement, context 32k** (2026-12-07, engine 0.1.76, load 9,5–12,7):

| Depth | Route C | Route A (same weights) |
| ---: | ---: | ---: |
| ~2,1K | **103,0 tok/s** | 43,1 |
| ~8K | **95,9 tok/s** | 40,3 |
| ~16K | **90,4 tok/s** | 60,9 |
| ~32K | **94,4 tok/s** | — |
| 14-item probe | 14/14 | 14/14 |

With `layer split: layers 0-15 (CUDA0), 16-39 (CUDA1)`, 89 % of experts resident,
RTX 3060 9 533 MiB and RTX 5060 Ti 15 163 MiB [O].

**Deep prompts, measured** [M] (method: cold request minus an identical warm one; see
[`LOG` S13c](QWEN4_EXPERIMENT_LOG.md#s13c-route-c-at-deep-prompts-and-with-looping-2026-12-08)):

| Target depth | Prefill | Decode | Needle | With loop: prefill / decode |
| ---: | ---: | ---: | --- | ---: |
| 16K | 7,2 s (2 449 tok/s) | **86,5** | OK | 12,9–14,7 s / 48,4–54,8 |
| 64K | 25,3 s (2 791 tok/s) | **89,3** | OK | 53,3–57,5 s / 50,4–51,5 |
| 128K | 38,2 s (3 683 tok/s) | **79,8** | OK | 75,1–81,1 s / 49,2–50,0 |
| 232K | 85,5 s (2 987 tok/s) | **73,4** | OK | 167–188 s / 46,5–46,8 |

**Needle retrieval held at start, middle and end of both ~141K and ~255K token
contexts** (6/6 correct) [M]. The ~255K prompt is within 7 000 tokens of the 262 144
limit, so production-sized context has been exercised, not extrapolated.

**Looping at 262 144 works** [M]: `--loop-adapter … --loop-passes 2 --loop-coda
universal` verified in `/proc/<pid>/cmdline`, needle correct at all four depths, prefix
reuse works (25,6 s → 1,6 s on a 105K prompt). Cost is roughly **40 % off decode and
~2× slower prefill** — see the load caveat below.

> **Load caveat on the loop comparison.** The loop arms ran at load average 20–32 and
> the no-loop arm at 7,8–10,3 (another agent's test suite). Two independent loop runs
> agree (46–55 tok/s), and a Strata run at load 7,8 beat one at 3,7, so decode is not
> strongly load-sensitive here — but the penalty is **indicative, not exact**. A
> same-load A/B is still owed.

**Three limits on that result, and they are load-bearing:**

1. **Measurement methods differ.** Route A's figure is llama's internal
   `predicted_per_second`, which excludes prefill. Route C's is end-to-end
   non-streaming wall clock. The ratio is **indicative**, not exact.
2. **Context: measured at 262 144, and an earlier estimate was wrong in both
   directions.** Before the 2026-12-08 run, this document carried an [I] estimate of
   ~26,5 GiB with the RTX 3060 as the binding card. The measurement says **23,7 GiB**
   total with the **RTX 5060 Ti** binding at 93 % (3060 at 74 %). *Predicting VRAM
   from part counts was not good enough; only the load test settled it.* What stays
   open is depth beyond ~32K (§7.4 item 2), not whether 262 144 fits.

   Route **B** also reaches 256K — three saved profiles (`qwen4-compact-256k*.json`)
   and a serve that loaded and answered — but it collapses with depth (4,8 tok/s at
   ~16K depth on a 128K allocation). "Strata cannot do 256K" is **false** on either
   route; the difference is what it costs.
3. **Quality is a 14-item smoke test.** 14/14 versus 14/14 establishes nothing about
   parity; one item at n=14 is 7 percentage points.

### 7.3 Operational facts a caretaker adapter needs

| Fact | Value |
| --- | --- |
| Start | `strata serve --profile <json> --host 127.0.0.1 --port 11460 --parallel 1 --ready-file <path>` — one process covers both layers |
| `launch` detaches (measured 2026-12-08) | `strata launch … --no-tui` prints the address and **exits while the server keeps running**: the launch PID was gone, the server on :11460 was alive under its own PID. A `killpg` on the launch process therefore leaves an orphan holding the GPU. Stop it with `strata launch --stop`, and prefer `serve` for anything an adapter must supervise [M] |
| Readiness | the ready-file carries `api_state`, `model_state`, `pid`, `bound_port`; prefer it over `/v1/models` because it separates "API up" from "model loaded" |
| Stop | SIGTERM on the supervisor: **2,0 s**, VRAM fully released, 0 engine processes. Re-verified on route C at 262 144 on 2026-12-08: `launch --stop` → port closed, VRAM 115/292 MiB, 0 engines, within 12 s |
| Files actually used (route C) | `packs/qwen4-35b-a3b-ud-q4_k_xl` (782 MB), `models/…/trunk40.gguf`, our own `…UD-Q4_K_XL-00002-of-00002.gguf` (PLE, 10,7 GiB), `expert-profile-40x256.bin`, `mtp-rt`, and `Qwen4-35B-A3B-Loop.safetensors` only with `--loop on`. **Compact/Balanced/Ultra, PLE-Q8_0, MTP.strata and Vision.strata are never opened** — verified in `/proc/<pid>/maps` and `/proc/<pid>/fd`. The `packs/compact|balanced|ultra` dirs are 23 MB of metadata, not weights |
| Idle behaviour | **holds VRAM** (10 999 MiB steady over 75 s) — an idle watcher is mandatory, not an optimisation |
| Concurrency | `--parallel 3` bought ~25 % aggregate throughput for ~3× per-request latency; **1 is the sane default** |
| Coexistence with Qwen4 | depends on footprint: route B Compact at ctx 128k (11,5 GiB) **failed** (841 MiB shortfall); Ultra at ctx 32k (3,3 GiB) **fitted**. Production Qwen4 itself occupies both cards (20 958 MiB measured), so there is no free card — only variable slack |
| Looping | costs **~32 %** decode at ctx 32k and **~55 %** at ctx 262144 [M]; T=3 was never actually loaded. **Looping exists to improve output quality, and quality was never measured** — the reasoning-token comparison was a proxy, not a quality result. Treat the cost as known and the benefit as unproven either way |

Full evidence: [`LOG` S8–S12](QWEN4_EXPERIMENT_LOG.md#s8-route-b-gpu-placement-and-pinning).

**Per-model configuration is a separate, unbuilt piece.** Caretaker's Strata adapter
exists and the routes are live, but the model registry still carries one env-level
profile (`CARETAKER_STRATA_PROFILE`), not per-model settings. The proposed field schema
— what a Strata model block needs, with the measured value and evidence per field —
lives in [`QWEN4_STRATA_PROFILE_SCHEMA.md`](QWEN4_STRATA_PROFILE_SCHEMA.md).

### 7.4 Evidence required before any engine switch

None of this exists yet. It is the checklist, not a plan with dates.

1. ~~**Route C at production context**~~ — **DONE 2026-12-08**: loads and serves at
   `-c 262144`, VRAM 74 % / 93 % per card. See §7.2.
2. ~~**Route C depth curve**~~ — **DONE 2026-12-08**: 16K/64K/128K/232K with needle
   retrieval, plus ~255K near the limit. See §7.2 and
   [`LOG` S13c](QWEN4_EXPERIMENT_LOG.md#s13c-route-c-at-deep-prompts-and-with-looping-2026-12-08).
3. **Quality at long context** for both routes, on a set large enough to matter
   (50–100 items minimum) — the current probe cannot separate engines.
4. **Quality at long context for the KV policy** itself: no long-context perplexity
   exists for route A either (§4.6).
5. **Caretaker adapter support** for route C, including mutual exclusion with route
   A (a second engine occupying both cards is not a co-tenant).
6. **Rollback definition** for the engine switch itself, in the same shape as §6b.

Until 1–3 exist, "Strata is faster" must be stated as *"measured 1,5–2,4× faster on
identical weights at 32k context and ≤32K depth"* — with the context limit attached
every time.

## 8. Open decisions

1. **Engine switch (operator).** Route C now has: production context (262 144 loads
   and serves), ~120 tok/s at 32K depth against route A's 46,1, equal 14-item probe
   score, and looping works at 262 144. What is still missing before a switch:
   **depth beyond ~32K** (§7.4 item 2) and a **quality set large enough to compare**
   (item 3), plus the caretaker adapter targeting route C. **Decision: keep route A in
   production for now; route C is a measured candidate, not an installed alternative.**
2. **Long-context quality, both routes.** No measurement exists. Until one does, no
   quality claim about 256K may be made for either engine (§4.6).
3. **Route B's packs.** 60 GB of `.strata` tiers (Compact 11 GB, Balanced 22 GB,
   Ultra 27 GB) plus 37 GB for route C's GGUF. Route-B measurements dominate Balanced
   and Ultra without a quality gain, so Compact is the only tier with a case — but the
   tiers are interchangeable alternatives, not complements, and nothing has been
   deleted. Keep until decision 1 is settled.
4. **Decode at 384K/448K** (route A): unmeasured; one prefill costs 14–17 minutes.
5. **The tensor-split cliff mechanism**: unproven. Do not "explain" it in a report
   without a fresh A/B.
6. **Looping on route B**: settled — off. T=3 remains untested because the flag never
   reached the engine; the only verified depth is T=2.
7. **Which llama.cpp build should production run?** The unit starts the **official**
   build and ignores `caretaker/.env` (§1, correction 2), so the PR #33682 build is
   present but unused. Either point the unit at it (with a measured before/after) or
   accept the official build and drop the claim. **Not changed here.**
8. **Residual 1,45× prefill gap** between a real agent prompt and synthetic JSON of
   the same size: unexplained; investigation stopped deliberately
   ([`LOG` S16](QWEN4_EXPERIMENT_LOG.md#s16-the-prefill-investigation-no-conclusion)).
