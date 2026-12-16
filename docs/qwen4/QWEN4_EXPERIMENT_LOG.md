# Qwen4-35B-A3B — experiment log

> Historical measurements and experiments. **Not a contract.** The current
> operational contract lives in [`QWEN4_DEPLOYMENT.md`](QWEN4_DEPLOYMENT.md);
> the serving design lives in [`QWEN4_INTEGRATION_SPEC.md`](QWEN4_INTEGRATION_SPEC.md).
>
> Every entry is dated and keeps its original table. Where a later measurement
> **superseded** a conclusion, the entry says so at the top and the superseding
> entry is named — the numbers are never deleted, because the way a number was
> obtained is the evidence that makes it usable or unusable.
>
> Evidence labels used throughout: **[M]** measured here, **[O]** observed (a log
> line or a state, without a controlled comparison), **[I]** inferred from other
> facts, **[H]** hypothesis, **[U]** unknown / cause not established.

## Route legend

The Strata work compares three different things, and mixing them produced two
wrong conclusions during the experiments. They are kept separate everywhere below.

| Route | Engine | Weights | GPUs |
| --- | --- | --- | --- |
| **A** | llama.cpp `2ed8d09` + PR #33682 | our `UD-Q4_K_XL` GGUF | `--tensor-split 0.40,0.60`, both cards |
| **B** | `strata-q4-lite` (standalone) | `.strata` packs (Compact/Balanced/Ultra) | **one** card; no layer split |
| **C** | `strata` (full engine) | the same `UD-Q4_K_XL` GGUF, downloaded by Strata | **layer split** across both cards |

Route B and route C are different binaries with different capabilities. A result
from one says nothing about the other.

---

# Part 1 — llama.cpp base engine (2026-12-06)

## L1. Engine swap and measured results

Source entry: former §4. All rows: `-c 262144`, q8_0 KV, `-b 4096 -ub 1024`,
`--moe-cache-mib 9000`, `--tensor-split 0.40,0.60`, MTP `--spec-draft-n-max 2`,
lock on, warm decode passes, `temperature=0`.

**Decode depends on the prompt tokens actually in context, not on `-c`.** An
earlier note read "98 tok/s at 256K"; that was a 16,4K-token prompt on a 256K
allocation. The depth curve is:

| Prompt tokens in context | Decode | Load average |
| ---: | ---: | ---: |
| 16 400 | 98,4 tok/s | 2,6 |
| 116 000 | 62,4 tok/s | 2,8 |
| 232 000 | 52,8 tok/s | 3,1 |

Measured in one server window with the prefix extended through `cache_prompt`, so
the last two rows share a load regime: **−15 % from 116K to 232K** [M].

Supporting results:

| Configuration | Decode | Load | VRAM 3060 / 5060 Ti |
| --- | ---: | ---: | --- |
| 16,4K prompt, MTP 2 | 98,4 tok/s | 2,6 | 8 011 / 12 548 MiB |
| 16,4K prompt, MTP 2 (repeat) | 86,6 tok/s | 4,6 | 8 011 / 12 548 MiB |
| 16,4K prompt, **no MTP** | 68,0 tok/s | 3,0 | 7 657 / 10 700 MiB |
| 16,4K prompt, MTP 2, split 0.43,0.57 | 43,3 tok/s | 4,4 | 8 383 / 12 180 MiB |

[M] MTP `--spec-draft-n-max 2` measured +45 % at short context (98,4 vs 68,0), with
97–98 % draft acceptance and no crash at `-np 1`.

[M] Cache size 6000 ≈ 9000 ≈ 11000 within noise; 12000 does not fit at 256K. 9000
is a capacity choice, not a tuning win.

[M] `-b 4096 -ub 1024` cut 16K-token prefill from 57,5 s to 36,9 s (−36 %); prefill
runs ~440 tok/s once warm.

[U] Split 0.43,0.57 measured 43 tok/s twice under moderate load while 0.40,0.60
reached 98. This entry originally called the cause unestablished. **Superseded by
L2**, which shows the cliff is real and sits between 0.40 and 0.41.

## L2. The tensor-split cliff (supersedes the L1 open question)

Source entry: former §4a. Interleaved A/B, 16,4K prompt, MTP 2, cache 9000, every
run recording its own load average:

| `--tensor-split` (CUDA0 = 3060) | Decode | Load |
| --- | ---: | ---: |
| 0,39 / 0,61 | 86,3 tok/s | 2,74 |
| 0,40 / 0,60 | 85,9 tok/s | 3,40 |
| **0,41 / 0,59** | **47,1 tok/s** | **2,63** |
| 0,42 / 0,58 | 47,2 tok/s | 2,54 |
| 0,43 / 0,57 | 40,5 / 42,3 tok/s | 7,14 / 3,78 |

[M] **The cliff sits between 0.40 and 0.41**: a one-percent shift halves decode.
It is not load — the 0.41 run had the *lowest* load of the series and was still
half as fast. Verified twice per side.

[H] Mechanism unproven. The plausible explanation is a layer-count boundary that
moves the MTP/nextn layer onto the slower RTX 3060, so every draft verification
pays the slow card. Nobody has confirmed this from the logs.

## L3. Quality: q8_0 KV at 4K context

Source entry: former §4b. Same model, same 146 934-character English corpus (three
repo docs), **`-c 4096`**, 8 chunks, identical flags; only `-ctk/-ctv` differs:

| KV cache | Perplexity | Error |
| --- | ---: | ---: |
| **q8_0** | **3,6295** | ± 0,0593 |
| f16 (reference) | 3,6326 | ± 0,0595 |

[M] Ratio 0,99915 — q8_0 is 0,08 % lower, while the confidence margin is ±1,6 %.
Halving KV memory cost no measurable quality **at this context length**.

> **Scope limit, added during consolidation.** This is a 4 096-token perplexity
> run. It says nothing about quality at 128K or 256K, where quantisation error
> accumulates over far more cells. It is evidence that q8_0 is not obviously
> broken at short context, not proof of quality preservation at production
> context. No long-context perplexity run has been taken.

Reproduce with `llama-perplexity`; its results go to **stderr** — piping stdout
alone silently produces nothing.

## L4. Prefill at 128K, and the RAM claim that was mis-stated

Source entry: former §5a. Same config, `-c 131072`, 115 901-token prompt:

| Measurement | Value | Load average |
| --- | ---: | ---: |
| Prefill | 442,4 tok/s (262,0 s) | 5,0 |
| Decode (warm, MTP 2) | 54,1 tok/s | 5,0 |

[M] Prefill ~440–442 tok/s, insensitive to background load in the ranges seen.
Decode at the same depth follows the curve in L1.

**Correction (consolidation, 2026-12-08).** This entry originally read: *"server RSS
24,7 GiB against 23,0 GiB of weights and 20,3 GiB of engram, i.e. the engram is not
resident and is read lazily from disk."* That is an **[I]** inference from process
residency, not a measurement of disk traffic. Three different quantities were
conflated:

1. **Process residency** — the server's RSS.
2. **OS page cache** — pages the kernel keeps; not attributable to the process.
3. **Actual disk reads** — only measurable as I/O counters or major faults.

RSS below the sum of file sizes is consistent with lazy mapping **and** with pages
living in the page cache, and it cannot distinguish them. Later evidence (S16)
measured disk reads directly on this host and found the weights resident.

## L5. Context ceiling with the lock and MTP enabled

Source entry: former §6. Probed with `-c <n>`, cache 9000, `-b 4096 -ub 1024`,
`--spec-draft-n-max 2`, `CUDA_DEVICE_ORDER=PCI_BUS_ID`, **model loads only** — no
speed claim:

| Context | split 0.40,0.60 | 0.45,0.55 | 0.50,0.50 |
| ---: | --- | --- | --- |
| 327 680 | OK | — | — |
| 393 216 | **OK** | — | — |
| 458 752 | fails (1 736 MiB short on GPU1) | **OK** (10 639 / 15 786 MiB) | **OK** (11 777 / 14 662 MiB) |
| 524 288 | fails | — | fails (3 096 MiB short on **GPU0**) |
| 589 824 | fails | — | fails (GPU0) |

[M] **Comfortable ceiling 393 216 (384K)** at 0.40,0.60; **maximum 458 752 (448K)**
at 0.45,0.55 or 0.50,0.50, where one card lands at ~97 % used and has no margin for
a second workload.

[M] 512K+ unreachable with MTP: past 448K the 12 GiB RTX 3060 is the binding
constraint on every split tried, not the larger card.

[O] MTP costs roughly 100K of context headroom on this hardware. Dropping MTP
extends context but returns decode to the pre-patch kernel behaviour.

[U] **Decode at 384K/448K is unmeasured.** One prefill at that size costs 14–17
minutes at the observed prefill rate, and the measurement needs repeats to be
trustworthy.

## L6. VRAM is shared with ComfyUI

Source entry: former §6a. The box also serves ComfyUI (`/home/flip/venvs/comfy`)
and it was holding ~2,8 GB on the RTX 5060 Ti during the final measurements. At
`-c 262144` with MTP and cache 9000, the Qwen4 configuration uses 12 548 of 16 311
MiB on that card, leaving too little for ComfyUI's runtime.

[O] **Qwen4 at 256K and ComfyUI cannot both be resident.** Whoever starts second
gets the OOM, and a measurement taken while the other runs is not comparable.

## L7. Engine capability gap — no single build serves everything

Source entry: former §6b. `models.local.settings.yaml` listed 15 models and **9 of
them set `-ctk turbo4 -ctv turbo4`**. `turbo4` is not an upstream llama.cpp cache
type; both engines on this box reject it (`Unsupported cache type: turbo4`), the
accepted set being `f32, f16, bf16, f8_e4m3, q8_0, q4_0, q4_1, iq4_nl, q5_0, q5_1`.
The type comes from the TurboQuant fork (`TheTom/llama-cpp-turboquant`, branch
`feature/turboquant-kv-cache`).

| Build | Upstream base | MoE expert cache (Qwen4 needs it) | `turbo4` (9 models needed it) | PR #33682 |
| --- | --- | --- | --- | --- |
| `llama_cpp_official` (then current pin) | 2ed8d09, Dec 6 | yes | **no** | no |
| `llama_cpp_pr33682` (this work) | 2ed8d09, Dec 6 | yes | **no** | **yes** |
| TurboQuant fork | Nov 23 | **no** (`docs/moe-cache.md` absent) | **yes** | no |

[O] Swapping to `llama_cpp_pr33682` was not a downgrade: same upstream base plus
one CUDA fix. Verified by loading llama-3.2-3b (131072),
phi-4-reasoning-plus (32768) and nomic-embed-text-v2-moe with the patched binary.

[O] A failed load of a `turbo4` model must not be diagnosed as an OOM or as this
patch. Check `-ctk` in the registry entry first.

## L8. Registry cleanup (2026-12-06 18:22Z)

Source entry: former §6c. The blocker in L7 was only the `-ctk turbo4` flag, never
the models. Resolved in two parts with operator approval.

**Retired** (operator: *"alles van qwen 3.8 mag er uit, want we hebben nu qwen 4"*,
*"gemma 4 is onderhand ook achterhaald"*) from both the caretaker registry and
Guardian's provider whitelist: `qwen3.8-27b`, `qwen3.8-27b-uncensored-ymq`,
`qwen3.8-27b-pi`, `qwen3.8-27b-swift`, `qwen3.8-27b-turbofcfusion-mtp`,
`gemma-4-26b-a4b`, `gemma-4-e4b-it-uncensored`.

**Converted** — the three turbo4 entries that survived now use `q8_0`:

| Model | Context | KV | Loads | Verified through Guardian |
| --- | ---: | --- | --- | --- |
| `qwen3.5-9b` | 262144 | q8_0 | OK, 7 859 MiB | `finish=stop`, content `OK` |
| `qwen3.5-9b-abliterated` | 262144 | q8_0 | OK, 6 087 MiB | `finish=stop` at 1 200 tokens |
| `granite-4.1-8b` | 131072 | q8_0 | OK, 10 547 MiB | `finish=stop`, content `OK` |

[O] Two models failed q8_0 at their configured context and were retired anyway
(`qwen3.8-27b` needed 2 274 MiB more, `qwen3.8-27b-uncensored-ymq` 7 891 MiB more
even at `q4_0`); they would have needed a smaller context. Moot now, but it shows
`turbo4` was doing real work for the dense 27B models.

> **Registry-edit caution [O].** Appending a model entry *after* the `aliases:` block
> was tried once and raised `KeyError` on load; the pre-change backup was restored and
> the entry re-inserted **before** `aliases:`. Insert new models before that block and
> re-read the file after editing.

> **Correction (consolidation, 2026-12-08).** This entry originally said the model
> files "were left on disk (~117 GB under `~/models/gguf/`); deleting them is a
> separate decision nobody has taken yet." That was true when written and is now
> **outdated**: the seven directories were subsequently removed, which is what L10
> reports as freeing 112,5 GiB. Verified 2026-12-08: none of the seven directories
> exists under `~/models/gguf/`, which now holds 125 GB.

## L9. Cold-start behaviour (2026-12-06 22:53Z)

Source entry: former §6d. With caretaker's idle timer at 5 minutes the model is
normally unloaded, so a request through Guardian pays a full load:

| Phase | Time |
| --- | ---: |
| idle → loaded → answer (192 tokens, thinking model) | **25 s** |

[O] That is the interactive worst case and it is acceptable; subsequent turns reuse
the loaded server. A long first-token delay after a quiet period is the idle timer,
not a fault.

## L10. Full model matrix through Guardian (2026-12-06 23:05Z)

Source entry: former §6e. Evidence: `data/qwen4-model-matrix-20261206.jsonl`.

| Model | Kind | Result | Time |
| --- | --- | --- | ---: |
| llama-3.2-3b | chat | `stop`, "OK" | 8,0 s |
| nomic-embed-text | embed | 768 dims | 5,1 s |
| nomic-embed-text-v2-moe | embed | 768 dims | 6,1 s |
| phi-4-reasoning-plus | chat | `stop`, "OK" | 19,7 s |
| granite-4.1-8b | chat | `stop`, "OK" | 11,6 s |
| viescore2 | chat | `stop`, "OK" | 9,4 s |
| qwen3.5-9b | chat | `stop`, "OK" | 19,2 s |
| qwen3.5-9b-abliterated | chat | `stop`, "OK" | 21,6 s |
| qwen4-35b-a3b | chat | `stop`, "OK" | 13,1 s |

[O] **9 of 9 pass**, both embeddings included. Times include a model swap where one
was needed, so they are **not** throughput numbers.

[O] The same cleanup freed **112,5 GiB** on disk (the seven model directories plus
two loose gemma-4 trees that were never registered).

---

# Part 2 — Strata (2026-12-07 → 2026-12-08)

## S1. Install and pack anatomy

Source entries: former §8 intro and §8a-0.

**Install**: `/home/flip/strata` — engine `strata-q4-lite` `0.1.75.1` at install,
control `0.2.28` with bundled CPython 3.12; the component later self-updated to
engine `0.1.76`. CUDA 13 build, `archs 75;86;89;120`, so both cards are covered.
The official release tarballs (v0.2.28, 2026-12-05) beat the `qwen4-titus-loop`
fork, which builds an older 0.1.74.2. Model data lives in `~/.local/share/strata`.

**Fixed start command** (route B and C both; port 11460):

```
strata serve --profile <run-config>.json --host 127.0.0.1 --port 11460 \
             --parallel 1 --ready-file <path>.ready.json
```

[O] The public `serve` command covers **both** layers: it binds the port, spawns the
engine child, and writes a ready-file carrying `api_state`, `model_state`, `pid` and
`bound_port`. An adapter never needs `python -m serve.server`.

**Seven pack files, 80 GB total**, in
`~/models/strata/models/qwen4-35b-a3b/`:

| File | Size | Role |
| --- | ---: | --- |
| `Qwen4-35B-A3B-Compact.strata` | 11 GB | quantization A |
| `Qwen4-35B-A3B-Balanced.strata` | 22 GB | quantization B — an **alternative**, not an addition |
| `Qwen4-35B-A3B-Ultra.strata` | 27 GB | quantization C |
| `Qwen4-35B-A3B-PLE-Q8_0.gguf` | 21 GB | the PLE/engram table, 160 003 086 rows — **required**, and the only GGUF Strata takes here |
| `Qwen4-35B-A3B-MTP.strata` | 358 MB | speculative-decoding draft sidecar |
| `Qwen4-35B-A3B-Loop.safetensors` | 141 MB | the looping adapter |
| `Qwen4-35B-A3B-Vision.strata` | 852 MB | image projector |

[O] The three `.strata` tiers are three quantizations of one model; exactly one runs
at a time. Container is Strata's own: magic `STRATA`, section table at `0x20`; the
engine logs `format strata_v1.2 geometry q4_lite, 894 trunk tensors`.

[O] Our 36 GB `UD-Q4_K_XL` set is **not importable** into route B: `models import`
and `launch --model-path` both answer *"this is not a model size Strata knows"*.
Only the PLE table is GGUF there. Route C instead downloads its own copy of the same
GGUF by name.

## S2. Route B: llama.cpp versus `.strata` packs

> **Partly superseded.** Everything here is route B. The two `+ loop` rows at the end
> of the first table are void — no loop was loaded in those runs (see S12). The rest
> stands as the route-B baseline.

Source entry: former §8a. **Method notes first, because this section was wrong
twice before these numbers existed.**

1. **Page cache must be warm.** The first Balanced run showed prefill 152,9 tok/s;
   the identical run warm showed ~600 tok/s. The first number measured the disk, not
   the engine.
2. **Decode must be measured non-streaming.** A streaming-derived figure reported
   1 139 tok/s once — chunk batching, not throughput. All decode figures here are
   non-streaming, six repetitions, median of runs 3–6.
3. **Order control is mandatory.** Off → T=2 → T=3 made each look faster than the
   last; reversed they were identical. See S12.

Same filler prompt, context 32k, one load window, load average recorded:

| Configuration | Pack | VRAM peak | RAM peak (RSS) | Prefill ~8K | Decode (median) |
| --- | ---: | ---: | ---: | ---: | ---: |
| llama.cpp `UD-Q4_K_XL` (route A) | 36 GB | 21 338 MiB | 26 323 MiB | 441,2 | 38,4 (load 7,2) / 45,9–58,6 (load 3–6) |
| Strata Compact (route B) | 11,5 GB | 14 359 MiB | **1 435 MiB** | **2 073,3** | **83,8** |
| Strata Balanced (route B) | 22,6 GB | 15 643 MiB | 8 583 MiB | 598,5 | 50,6 |
| Strata Balanced + loop T=2 (†) | 22,6 GB | — | — | 595,6 | 51,2 |
| Strata Balanced + loop T=3 (†) | 22,6 GB | — | — | 566–616 | 50,1–50,5 |

(†) **Superseded by S12**: those runs had no loop loaded at all — the flags were
filtered out silently. The rows are kept only to show the artifact.

[M] VRAM/RAM peaks are polled once per second across load plus the probe, so they
are maxima, not snapshots.

[M] Prefill is stable across load in both: llama 441,2 tok/s at load 6,6. **A
repeated prompt can report 16 873 tok/s — that is the prompt cache answering, not
prefill.** llama prefill must be measured with `cache_prompt: false`.

[H] The original text claimed `--cpu-moe` "is why" llama's decode moves with ambient
load while Compact stays steady. The correlation is observed: llama 38,4 tok/s at
load 7,2 versus 58,6 at load 3,3, with `llama-server` showing ~450 % CPU while
serving. The causal attribution is **unproven**; a controlled load test on prefill
(S16) did *not* reproduce a load effect.

## S3. Route B: where the two curves cross (superseded)

> **Superseded by S13 for any conclusion.** The crossing below is measured and real
> **for route B only**. It does not describe route C, whose decode is flat across the
> same depths. Quote it as a route-B property or not at all.

Source entry: former §8a-a0. llama figures are its own
`timings.predicted_per_second` (internal decode timing, prefill excluded); Compact
figures are **end-to-end non-streaming wall clock**. Different measurement methods
— see the comparability note at the end of this entry.

| Prompt depth | llama.cpp `UD-Q4_K_XL` | Strata Compact (ctx 32k) | Ratio |
| ---: | ---: | ---: | --- |
| ~35 tokens | 43,4 | **83,8** | Compact 1,9× |
| ~2 164 | 43,1 | **53,0** | Compact 1,2× |
| ~4 000 | ~41 (interpolated) | 40,4 | dead heat |
| ~8 020 | **40,3** | 18,0 | llama 2,2× |
| ~15 950 | **60,9** | 13,9 | llama 4,4× |

[O] Crossing at **~4K depth** for route B on this host.

[M] Route B Compact is far more reproducible in this window: at 4K depth its three
measured runs spread 40,3–40,4, while llama's five interleaved rounds spread
31,8–65,4. Sample sizes differ (3 vs 5); treat the spread as indicative.

[O] llama is **not monotonic**: 16K (60,9) is higher than 8K (40,3), reproduced
across five interleaved rounds. [H] Attributed to the MTP drafter and the 9 GB MoE
expert cache paying off more at longer context. Not isolated.

## S4. Route B: the depth curve

Source entry: former §8a-a. Every route-B figure in S2 was measured with a **short
prompt (~35 tokens)**. Depth changes it:

| Prompt depth | Compact @ ctx 32k | Compact @ ctx 128k |
| ---: | ---: | ---: |
| ~35 tokens | 83,8 | 45,4 |
| 2 164 | 53,0 | 19,5 |
| 8 020 | 18,0 | 8,6 |
| 15 950 | 13,9 | 4,8 |
| 31 876 | — | 4,7 |

[M] Route B decode falls roughly with depth; prefill stays high (863–2 073 tok/s
across depths).

[M] **The KV configuration matters independently of depth**: the same 16K prompt ran
13,9 tok/s at ctx 32k and 4,8 tok/s at ctx 128k — a 2,9× penalty from the larger KV
pool, on the identical engine and pack.

[O] The engine's own log shows the KV growing by **evicting experts**
(`KV grows to 4352 cells … 20 taken from the experts`), so a longer context means
fewer experts resident. [H] That is the plausible mechanism behind the curve; it is
not a controlled finding and it does not apply to route C.

## S5. Route B: per GB of VRAM

Source entry: former §8a-b.

| Configuration | Decode per GB VRAM | Prefill per GB VRAM | Probe score per GB |
| --- | ---: | ---: | ---: |
| llama.cpp `UD-Q4_K_XL` (A) | 1,8–2,7 tok/s | 20,7 tok/s | 0,657 |
| **Strata Compact (B)** | **5,8 tok/s** | **144 tok/s** | 0,645 |
| Strata Balanced (B) | 3,2 tok/s | 38,4 tok/s | 0,595 |

[I] Derived by dividing the S2 figures by the measured VRAM peaks. Because those
figures are route-B only and the probe is n=14, this table is **indicative**: it
compares pack sizes as much as engines, and the "score per GB" column is a ratio of
two numbers each carrying its own uncertainty.

## S6. Quality probe (built because Strata ships none)

Source entry: former §8a-1. Exact-match items with a strict `ANTWOORD: <value>`
reply shape at temperature 0. A 12-item set proved non-discriminating (every
configuration 100 %), so a **14-item hard set** was used: multi-digit
multiplication, Python execution traces, `int('0x1f',16)`, divisor counting, time
arithmetic.

| Engine / pack | Hard probe | Tokens | Wall time |
| --- | ---: | ---: | ---: |
| llama.cpp `UD-Q4_K_XL` (A) | **14/14** | 566 | 39 s |
| Strata Ultra (B) | **14/14** | 577 | 110 s |
| Strata Compact (B) | 13/14 | 651 | 13 s |
| Strata Balanced (B) | 13/14 | 1 398 | 165 s |

[O] Compact missed `47 × 83` (answered 3911); Balanced missed `int('0x1f',16)` with
an empty reply.

> **What this does and does not prove.** n=14, so one item is 7 percentage points.
> 14/14 versus 13/14 is **not** evidence of general quality parity, and a pack that
> matches on this set can still differ on long-context reasoning, code, or
> instruction following. It is a smoke test with a small discriminating set, not a
> benchmark. No perplexity run exists for any Strata route, and no long-context
> quality measurement exists for any route at all.

## S7. Route B: looping, first attempt (superseded)

> **SUPERSEDED by S12.** The "loop on" configuration in this entry never had a loop
> loaded: `--loop-adapter` in a run config's `args` is filtered out silently. The
> numbers below therefore compare two identical stock configurations, and any
> conclusion about looping drawn from them is void. Kept because the method failure
> is the lesson, and because the streaming-throughput trap it exposed is still real.

Source entry: former §8a-2. Measured on Balanced, context 32k, prompt ~35 tokens,
256 output tokens, non-streaming:

| Config | Generated | Reasoning tokens | Wall time | Throughput |
| --- | ---: | ---: | ---: | ---: |
| loop **on** | 214 | 48 | 10,96 / 8,79 s | 19,5 / 24,3 tok/s |
| loop **off** | 233 | 48 | 9,89 / 8,40 s | 23,6 / 27,7 tok/s |

Also recorded here, and still valid: a streaming-derived decode figure reported
**1 139 tok/s** with loop on. That is chunk batching, not throughput — the stream
delivered most tokens in one chunk, so `total − ttft` collapsed.

## S8. Route B: GPU placement and pinning

Source entries: former §8a-3 and §8a-4.

`CUDA_VISIBLE_DEVICES` cannot pin route B:

```
supervisor env : CUDA_VISIBLE_DEVICES=1        (honoured, only the 5060 Ti visible)
engine child   : CUDA_VISIBLE_DEVICES=0,1      (Strata overrides it)
                 CUDA_DEVICE_ORDER=PCI_BUS_ID
result         : 11 573 MiB on GPU0, GPU1 untouched
```

[O] Strata sets the child's visibility itself, so an outer `CUDA_VISIBLE_DEVICES` is
silently replaced. Hand-edited `gpu`/`gpu_roles` in a profile are also ignored
(`"gpu was edited by hand, gpu_roles ignored"`).

`--device` is the working lever for route B:

| Attempt | Engine received | Where VRAM landed |
| --- | --- | --- |
| default | no GPU flags | **11,6 GB on the 3060**, 5060 Ti idle |
| `strata launch --gpu 0,1 --split-engine on` | *no GPU flags reach the engine* | still all on the 3060 |
| `--gpu 0,1` added to the profile args | `--gpu 0,1` | still all on the 3060 |
| **`--device 1` added to the profile args** | `--device 1` | **15,0 GB on the 5060 Ti**, 3060 free |

[O] `--gpu` is an alias of `--device` (one card); `--gpu 0,1` is not a split
request. **Route B cannot use two cards** — upstream issue
[#8000](https://github.com/Niko1221/Strata/issues/8000), still open: *"selecting
both GPUs loads only one, and the wrong one"*, reported on a 16 GB + 12 GB pair.
Route C is the route that splits (S13).

[M] Forcing the fast card roughly doubles route-B throughput:

| 256K context, Compact | on the 3060 (default) | on the 5060 Ti (`--device 1`) |
| --- | ---: | ---: |
| Decode, short prompt | 46,4 | **90,4** |
| Decode, ~8K depth | 9,1 | **18,0** |
| GPU utilisation | 70 % | 100 % |

## S9. RLIMIT_MEMLOCK: the lock works, the gain does not

Source entry: former §8a-3b. The engine warned:

```
the PLE table (20.3 GiB) was not locked in RAM: this program may lock only
0.0 GiB (RLIMIT_MEMLOCK) … the lock was measured up to 6% faster in decode (#4671)
PLE table: the lock in RAM failed (): reading rows from the drive
```

Host default was 8 MiB soft **and** hard. Raised with a **transient** unit (no unit
file left behind):

```
sudo systemd-run --unit=strata-memlock --uid=flip --gid=flip \
  --working-directory=/home/flip/strata -p LimitMEMLOCK=infinity \
  --setenv=HOME=/home/flip \
  /home/flip/strata/control/bin/strata serve --profile <json> --host 127.0.0.1 \
  --port 11460 --parallel 1 --ready-file <path>
```

[O] The lock then succeeds: `PLE table: locked in RAM (20.3 GiB; RAM budget 98.0 GiB,
experts pinned 7.2 GiB)`, engine RSS ~28,6 GiB, `Max locked memory: hard=unlimited`.

| | Prefill | Decode median | Load |
| --- | ---: | ---: | ---: |
| PLE **not** locked (page cache warm) | 595–649 | 50,2–50,5 | 3,2–4,5 |
| PLE **locked** | 584,2 | 51,1 | 3,8 |

[M] No measurable gain. [O] `buff/cache` held 75 GiB of 99 GiB, so the rows were
being served from RAM anyway. The lock matters under memory pressure; on this box it
buys nothing today.

## S10. Route B: operational facts

Source entry: former §8b.

| Fact | Result |
| --- | --- |
| VRAM while idle | **held**: 10 999 MiB steady over 75 s, engine stays alive |
| RAM/VRAM split (Ultra, ctx 32k) | engine RSS **24,3 GiB**, VRAM only 3,3 GiB — nearly the whole pack mapped from RAM; Ultra's prefill consequently 53 tok/s |
| Stop via SIGTERM on the supervisor | **2,0 s**, VRAM fully released, 0 engine processes |
| Concurrency | `--parallel 1`: three simultaneous requests 8,3 / 24,1 / 15,2 s, 8,0 tok/s aggregate. `--parallel 3`: 18,8 / 19,1 / 19,2 s, **10,0 tok/s aggregate**. Slots work; parallelism buys ~25 % aggregate for ~3× per-request latency |
| Multi-GPU flag | `split_engine: on` + `gpu: [0,1]`: no placement effect, log says *"gpu was edited by hand, gpu_roles ignored"* |

**Coexistence with llama-server — two different results, both real, different
conditions:**

| Condition | Result |
| --- | --- |
| Route B **Compact at ctx 128k** (11,5 GiB) beside a loaded Qwen4 | **failed**: `failed to allocate CUDA0 buffer of size 881 908 224` (≈841 MiB short) |
| Route B **Ultra at ctx 32k** (3,3 GiB) beside a loaded Qwen4 | **loaded and served** |

[M] Coexistence therefore depends on the engine's context/VRAM footprint, not on a
blanket rule. [O] It also depends on llama's side: production Qwen4 occupies **both**
cards (8 123 + 12 835 = 20 958 MiB measured), so there is no free card in the
default configuration — there is only free *slack*, and how much varies.

## S11. The autotuner

Source entry: former §8b-1. Strata ships `strata tune plan|run|auto`, searching
eleven dimensions: `ple_io`, `kv`, `kv_grow`, `expert_cache`, `host_core`,
`pool_affinity`, `pool_workers`, `spec_min_p`, `vram_reserve`, `pcie_frac`,
`prompt_cache_tail`.

Invocation that works (`--mode api` requires all three of config, prompt, expect):

```
strata tune run --mode api --config <run-config>.json --engine <engine-binary> \
  --backend cuda --model <model> --api-prompt "…" --api-expect "<right answer>" \
  --trials 8 --time 1100 --repeats 2
```

[O] The guards are the point: it refuses to measure without a `--config` ("the
candidate's flags are the ones it boots with") and without an `--api-expect`
("without an expectation a fast wrong answer cannot be told from a fast right
one"). Protocol mode calls the engine without `--serve` and dies on the usage line.

**8 trials, stock versus best (route B, ctx 32k):**

| | tok/s |
| --- | ---: |
| baseline (stock) | 121,67 |
| best candidate | **126,06 (+3,6 %)** |

Recommended: `--kv fp16` (stock ran `int8`), `--ple-io direct`, `--expert-cache 0`,
`--host-core first`, `--pool-affinity all`, `--pool-workers 0`, `--spec-min-p 0.001`,
`--vram-reserve-mib 256`, `--pcie-frac 0.75`.

**Same depth curve with those flags:**

| Depth | stock (int8) | tuned (fp16) |
| ---: | ---: | ---: |
| ~2,1K | 53,0 | 49,5 |
| ~8K | 18,1 | 18,8 |
| ~16K | 13,9 | **11,2** |

[M] Tuning does **not** fix the route-B depth collapse; at 16K it is worse. Stock
route-B numbers are within ~4 % of what the tuner found.

## S12. Looping, done properly (supersedes S7)

Source entry: former §8b-2. An engine flag added to a run config's `"args"` is
filtered against the engine's whitelist (`STRATA_SERVE_FLAGS`). `--loop-adapter` is
**not** on it, so it is dropped silently — the API says so once asked:

```
loop_passes: engine was started without --loop-adapter (only 1 is valid, got 3)
```

**Every T=2/T=3 comparison in this log before this entry measured no loop.** The
flat results were not "looping has no cost"; no loop was loaded. The same silence
explains upstream issue [#8403](https://github.com/Niko1221/Strata/issues/8403).

Done properly via `strata launch --loop on` — the only route that passes the flag.
Engine log then shows `--loop-adapter … --loop-passes 2` and
`loop T=2 core=[12,28) coda=12 (compact) mixer rank 56, 28 LoRA pairs`, i.e. the
loaded depth was **T=2**:

| Per-request | tok/s | reasoning tokens |
| --- | ---: | ---: |
| `loop_passes: 1` (stock) | **76,0 / 80,8** | 50 |
| `loop_passes: 2` (looped) | **53,5 / 54,4** | 50 |

[M] Looping costs **~32 %** throughput at ctx 32k (**~55 %** at ctx 262144, S13b) and
leaves the reasoning-token count **identical**. Third-party reports agree on the cost
(38,3 vs 60,4 tok/s; 42,8 vs 92,3).

> **Correction (operator, 2026-12-08): the purpose of looping is output *quality*, not
> speed or token count.** The reasoning-token comparison above is a **proxy**, and a
> weak one: a loop can improve an answer while emitting the same number of reasoning
> tokens, and it can also spend them differently. **No quality measurement for looping
> exists in this log** — not at T=2, not at T=3, for either route. The correct
> statement is therefore: *the cost is measured (~32 % at 32k, ~55 % at 262k); the
> benefit is unmeasured.* Anyone turning looping on is paying a known price for a
> hoped-for gain, and only a proper evaluation (the 14-item probe is too weak — see
> the quality caveat in the deployment contract) can tell whether the price buys
> anything.

[U] **T=3 was never actually loaded.** Profiles that configured T=3 had the flag
filtered out, so no T=3 measurement exists — only T=2.

## S13. Route C: the layer split works

Source entry: former §8b-3, the result that supersedes S3, S4 and the first verdict
in S17.

Route B runs on the narrow `strata-q4-lite` engine, which has no layer split
(upstream [#8000](https://github.com/Niko1221/Strata/issues/8000)). Route C runs on
the full `strata` engine and does split, as upstream
[#8011](https://github.com/Niko1221/Strata/issues/8011) reports.

Measured with **our own weights** (`UD-Q4_K_XL`, 37 GB, downloaded by Strata):

```
strata launch --family qwen4-35b-a3b --model UD-Q4_K_XL --context 32k --gpu 0,1 …
strata serve:     layer split: layers 0-15 (CUDA0), 16-39 (CUDA1), one hand-off per window
strata generate:  CUDA1 expert cache 4974 slots (10.26 GiB), 4974 of its 6144 profiled pairs
strata serve:     layer split: 89% of the experts resident
```

[O] RTX 3060: layers 0–15, 9 533 MiB. RTX 5060 Ti: layers 16–39, 15 163 MiB. Both
cards working (30 % / 62 % utilisation during the run).

| Depth | **Route C: Strata + layer split** | Route A: llama.cpp, same weights | Route B: `.strata` Compact, 1 card |
| ---: | ---: | ---: | ---: |
| ~2,1K | **103,0** | 43,1 | 53,0 |
| ~8K | **95,9** | 40,3 | 18,1 |
| ~16K | **90,4** | 60,9 | 13,9 |
| ~32K | **94,4** | — | — |
| Hard probe (n=14) | **14/14** | 14/14 | 13/14 |
| Wall time on the probe | **12 s** | 39 s | 13 s |

[O] Load average during these runs was 9,5–12,7 — the machine was busy and route C
held 90–103 tok/s.

> **Comparability warning.** This table mixes measurement methods. Route A's decode
> is llama's internal `predicted_per_second` (prefill excluded); routes B and C are
> **end-to-end non-streaming wall clock** (prefill included in the first request,
> discarded by warming). A same-order ratio between A and C is therefore
> **indicative, not exact** — the two numbers do not measure the identical interval.

> **Extrapolation limit at the time of writing.** That table was taken at **context
> 32k and depth ≤32k**; production runs `-c 262144`. It was therefore **not** evidence
> that route C could hold a production-sized allocation. That gap was closed on
> 2026-12-08 — see S13b below.

## S13b. Route C at production context (2026-12-08)

Engine **0.1.77** (the install self-updated from 0.1.76 when the launch started),
`--context 262144`, `--kv int8`, `--gpu 0,1`, `--layer-split auto`, load average
11,6–14,2 on a busy host.

**It loads and serves:**

```
/v1/models: max_model_len 262144, context_length 262144, status: loaded
VRAM RTX 3060    9 063 MiB of 12 288  (74 %)
VRAM RTX 5060 Ti 15 167 MiB of 16 311 (93 %)   <- the tight card
```

| Measurement | Result |
| --- | ---: |
| Decode, short prompt (45 tok), 256 out | **96,7 / 127,2 tok/s** |
| Decode ~32K depth (31 888 tok), cache-warm, 3 runs | **121,2 / 122,2 / 118,4 tok/s** |
| Route A at ~32K depth, same box (§8b-4/L14) | 46,1 tok/s |

[M] The 262 144 allocation does **not** cost short-context speed on this route:
~120 tok/s at 32K depth here versus 94,4 tok/s on the earlier **32k-context** run.
Route B lost 2,9× going from ctx 32k to ctx 128k at the same depth (S4) — that penalty
is a route-B property.

**An estimate that the measurement refuted.** Before running this test, the contract
carried an [I] estimate of ~26,5 GiB with the RTX 3060 as the binding card. Reality:
**23,7 GiB**, with the **5060 Ti** binding at 93 %. Predicting VRAM from part counts
was not good enough; the load test settled it.

**Looping at 262 144 also works** [M]: `--loop on` starts with
`--loop-adapter … --loop-passes 2 --loop-coda universal` in the engine command line
(verified — not silently dropped this time), VRAM 9 273 + 15 175 MiB, and the model
answered `47 × 83` correctly as `ANTWOORD: 3901`. Throughput cost at this context:
**~55 %** (short 40,6/57,8 tok/s; 32K depth 53,8 tok/s cache-warm), against ~32 % on
route B at ctx 32k.

**Detach behaviour, measured.** `strata launch … --no-tui` prints the address and
**exits while the server keeps serving**: the launch PID was gone and the server on
:11460 was alive under its own PID. A `killpg` on the launch process would leave an
orphan holding the GPU — use `strata launch --stop`, or prefer `serve` for anything an
adapter must supervise.

**Still open:** depth beyond ~32K (64K / 128K / 232K) and a quality set large enough to
compare engines. Production context *fits*; production *speed at long depth* is
untested.

## S13d. "q4_lite" in the engine path does not mean the lite engine

Checked 2026-12-08 because the running path is confusing: route C executes

```
/home/flip/.local/share/strata/components/shapes/q4_lite/engine/0.1.77-linux-x86_64-cuda-cuda13/strata
```

The directory says `q4_lite` but the binary is `strata` and reports **`strata 0.1.77`**. Three
different binaries exist and only one of them is the narrowed engine:

| Binary | Reports | Supports `--layer split` | Used by |
| --- | --- | --- | --- |
| `components/shapes/q4_lite/engine/0.1.77-…/strata` (254 MB) | **strata 0.1.77** | **yes** | route C |
| `engine/strata` (232 MB) | strata 0.1.75.1 | yes (older install copy) | — |
| `engine/strata-q4-lite` (207 MB) | strata-q4-lite 0.1.75.1 | **no** (zero mentions in `--help`) | route B |

**"Shape" is a model-family component, not a capability tier.** From
`strata_control/shape_engine.py`: *"place: `<components>/shapes/<shape>/engine/<version>-…/`,
beside the Strata engine's `<components>/engine/` and never inside it"*, and the module names
Hy4-Flash and Inkling-2-Mini as other shapes. So the Qwen4-lite **shape** simply ships the
full `strata` engine; it is not a reduced build.

Route B profiles declare `component:strata-q4-lite/strata-q4-lite` — a different program, which
is why route B cannot split and route C can. **It is a different binary, not a flag.**

## S13c. Route C at deep prompts, and with looping (2026-12-08)

Engine 0.1.77, `--context 262144`, `--kv int8`, `--gpu 0,1`, `--layer-split auto`.
Method: for each depth one cold request (prefill + 256 output tokens) and one
identical warm request; prefill = t(cold) − t(warm), decode = tokens / t(warm).
Needle = a code placed mid-context, asked back at the end.

**No loop** (load average 7,8–10,3):

| Target depth | Actual prompt | Prefill | Decode | Needle | VRAM |
| ---: | ---: | ---: | ---: | --- | --- |
| 16K | ~16K | 7,2 s (2 449 tok/s) | **86,5** | OK | 9 067 / 15 229 MiB |
| 64K | ~64K | 25,3 s (2 791 tok/s) | **89,3** | OK | — |
| 128K | ~128K | 38,2 s (3 683 tok/s) | **79,8** | OK | — |
| 232K | ~232K | 85,5 s (2 987 tok/s) | **73,4** | OK | — |

**With loop** (`--loop-adapter … --loop-passes 2 --loop-coda universal`, verified in
`/proc/<pid>/cmdline`), two independent runs because the host load moved:

| Depth | Prefill (loop) | Decode (loop) | Needle |
| ---: | ---: | ---: | --- |
| 16K | 12,9–14,7 s | 54,8 / 48,4 | OK |
| 64K | 53,3–57,5 s | 50,4 / 51,5 | OK |
| 128K | 75,1–81,1 s | 50,0 / 49,2 | OK |
| 232K | 167,4–187,6 s | 46,8 / 46,5 | OK |

> **Load confound, stated plainly.** The loop arms ran at load average 20–32 and the
> no-loop arm at 7,8–10,3, because another agent's test suite was running. The two loop
> runs agree with each other (46–55 tok/s), and a Strata run at load 7,8 was *faster*
> than one at 3,7 (86,5 vs 78,4), so decode is not strongly load-sensitive in this
> range — but **the loop penalty is indicative, not exact**: roughly 40 % off decode
> and ~2× slower prefill. A same-load A/B is still owed.

**Needle at three positions, near the full context.** Filler was denser than assumed,
so the real prompts were larger than targeted: **140 877** and **255 277 tokens** — the
latter within 7 000 of the 262 144 limit:

| Context | start | middle | end |
| --- | --- | --- | --- |
| ~141K tokens | OK | OK | OK |
| ~255K tokens | OK | OK | OK |

**Prefix reuse works, at both settings:**

| Run | No loop (154 039-token prompt) | With loop (105 339-token prompt) |
| --- | ---: | ---: |
| 1st | 59,0 s (cached 0) | 25,6 s (cached 81 920) |
| 2nd | **0,8 s** (cached 154 035) | **1,6 s** (cached 105 335) |
| 3rd | 0,8 s | 1,7 s |

**Files actually opened** (`/proc/<pid>/cmdline`, `/proc/<pid>/maps`, `/proc/<pid>/fd`,
engine log — not the launcher's claims):

```
pack        …/packs/qwen4-35b-a3b-ud-q4_k_xl   782 MB total (dense.bin 809 MB)
native      …/models/…/trunk40.gguf
ple-gguf    …/models/…/Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf   (PLE table 10,7 GiB)
expert-prof …/models/…/expert-profile-40x256.bin   (10 240 ranked pairs)
mtp         …/models/…/mtp-rt
loop        …/models/…/Qwen4-35B-A3B-Loop.safetensors   — only with --loop on
```

`Qwen4-35B-A3B-Compact.strata`, `-Balanced.strata`, `-Ultra.strata`,
`-PLE-Q8_0.gguf`, `-MTP.strata` and `-Vision.strata`: **zero occurrences** in maps and
fds. The `packs/compact|balanced|ultra` directories that do exist are only **23 MB**
each — metadata, not weights. So route C depends on the GGUF plus small derived
artifacts, and does not read the tier packs.

**Both GPUs work** — sampled during a 128K request:

| | Strata, no loop | Strata + loop | llama.cpp (232K prefill) |
| --- | ---: | ---: | ---: |
| GPU0 RTX 3060 | 58 % avg, 100 % peak | 32 % avg, 100 % peak, 77 W | 53 % avg, 78 % peak, 68 W |
| GPU1 RTX 5060 Ti | **82 % avg, 100 % peak** | 59 % avg, 100 % peak, 69 W | **8 % avg, 18 % peak, 23 W** |
| server CPU / RSS | — | server 2 %, engine 183 % / 50,6 GiB | 115 % / 29,4 GiB |

llama.cpp with `--cpu-moe` leaves the faster card nearly idle and pays on the CPU;
route C keeps both cards computing. **Route C also uses more system RAM** (50,6 vs
29,4 GiB), so "memory is used better" is true for VRAM and not for RAM.

**Clean shutdown**: `strata launch --stop` → port closed, VRAM back to 115 / 292 MiB,
zero engine processes, within 12 s.

## S13e. Relocating the data directory: what broke and why (2026-12-08)

The operator required all model files under `~/models`. Two wrong approaches and one
right one, recorded because the wrong ones cost a 37 GB re-download.

**Wrong 1 — move the tree and repoint `settings.json` by hand.** After
`mv ~/.local/share/strata/Strata-data ~/models/strata/Strata-data` and editing
`data_dir`, a launch no longer recognised the model and started downloading 37,1 GB.
Its setup log showed it hashing and then failing on the **old** path.

**Wrong 2 — hardlink the shards to deduplicate, then move.** The links worked
(`~/models` and the data dir shared an inode), but it made the failure harder to read:
when Strata replaced a shard with a partially downloaded file, the name lost the link
while our canonical copy stayed intact — good — yet Strata then reported a SHA mismatch
(`df7f699d…` against the pin `c70ce391…`) and kept the file as `.bad`. **The canonical
GGUF was never damaged**; verified by hashing both before and after.

**Right — Strata's own mechanism.** Restore the old layout, then:

```
strata launch --model UD_Q4_K_XL … --data-dir ~/models/strata --move-data
```

[O] It moved the 139 GB tree, updated `~/.config/strata/settings.json`, and served
immediately. Log line: *"The model already installed here is somewhere else than the
folder you gave, so Strata uses the folder you gave and points this launch at it."*

**Lesson.** Strata's readiness check does not accept a model file it did not place
itself, even at the pinned SHA-256. Hand-moving the data tree is therefore not a
supported operation; `--move-data` is.

**Cleanup afterwards.** A nested `Strata-data/Strata-data` (58 GB) was left by the
failed attempt; its `trunk40.gguf` hashed identical to the new copy and the rest were
equal-size duplicates, so it was removed. Final layout:

```
~/models/gguf/<model>/     our GGUFs (llama.cpp)
~/models/strata/models/    Strata's copy + derived trunk40.gguf + sidecars
~/models/strata/packs/     prepared artifacts
~/.local/share/strata/     components + install only (1,8 GB)
```

## S14. Route A: llama.cpp's own depth reference

Source entry: former §8b-4. Production configuration (`-c 262144`,
`-ctk q8_0 -ctv q8_0`, `--cpu-moe`, MTP 2), llama's own
`timings.predicted_per_second`, three warm runs per depth:

| Depth | Decode |
| ---: | ---: |
| ~16K | 54,8 tok/s |
| ~32K | 46,1 tok/s |
| ~64K | 34,4 tok/s |

[M] llama.cpp loses **37 %** between 16K and 64K. Load average ran 14,7 → 7,3 across
those depths, which biases the shallow point downward — the 37 % is a floor.

[I] For long agent sessions this is the cost that matters: a session growing from
25K to 65K loses about a third of its decode speed, which on a 3 000-token
reasoning step is minutes per step.

## S15. Two measurement traps on this host

Source entry: former §8b-5.

**1. Measuring on the backend port bypasses Guardian's bookkeeping.** Guardian
unloads after `idle_unload_minutes: 5` (in
`config/providers/ai-kvm2-local.settings.yaml`), guarded by `active_requests > 0`
(`app/proxy/lifespan.py:341`). A script talking to `127.0.0.1:11440` directly is
invisible to that counter:

```
20:41:45 Guardian: 💤 Idle for 5.4m (limit 5m) — auto-unloading to free VRAM
20:41:46 POST http://127.0.0.1:11441/unload → 200 OK   (the 67K request died with a 503)
```

[O] The guard is correct; the traffic was invisible. Any measurement longer than
five minutes must go through the gateway on 11434.

**2. `f_sim_best` decides whether you pay a re-prefill.** llama-server logs the LCP
similarity used to pick a slot. Normal agent steps sit at 0,95–0,999 and re-process
only the delta (measured: 124 tokens). One step that dropped to **0,597** forced a
21 191-token re-prefill — 72 s, 21 % of that run:

```
20:33:25  f_sim_best = 0.991
20:33:34  f_sim_best = 0.597   ← the expensive step
20:34:46  f_sim_best = 0.997
```

[O] The prefix had genuinely changed on the client side (not a cache eviction, not a
slot reset). Below ~0,9 you are buying tens of thousands of recomputed tokens.

## S16. The prefill investigation (no conclusion)

Source entries: former §8b-6 and §8b-7. An external agent reported 25K prefill at
261,8 tok/s and 77K at 126,1 tok/s; the same prompts measured here gave 569,8 and
532,2 tok/s. A ~4× gap on identical work became an investigation.

| Prompt | Tokens | Time | Prefill | Load |
| ---: | ---: | ---: | ---: | ---: |
| ~25K | 24 889 | 43,7 s | **569,8 tok/s** | 2,39 |
| ~77K | 76 739 | 144,2 s | **532,2 tok/s** | 4,09 |

**Hypotheses raised and then eliminated:**

| Hypothesis | Test | Result |
| --- | --- | --- |
| Cold page cache | agent measured `disk_read` 813 MB, `majr` 1 711, cache 74,8 → 75,2 GB on a 25K prefill | **refuted** — the weights were in RAM |
| State at model load | unload, reload, three identical 25K prefills | **refuted** — 475,3 / 511,7 / 510,3 tok/s |
| Ambient CPU load | **controlled A/B/A**: 12 burner processes, same prompt | **refuted** — see below |
| Gateway route | same prompt direct vs via 11434 | **refuted** — 54,5 s vs 53,3 s |
| `cache_prompt` | same 27,8K JSON prompt, flag on/off | **refuted** — 294,58 vs 294,77 tok/s |
| Chunking | per-batch progress lines compared | **refuted** — both report on the same 4 096 boundaries |

**The controlled load test** (same server, same 24 892-token prompt, only load
varied):

| Run | Prefill | Load before → during |
| --- | ---: | --- |
| A baseline | 394,9 tok/s | 7,88 → 4,58 |
| B with 12 CPU burners | **424,0 tok/s** | 6,45 → **12,72** |
| C baseline | 441,6 tok/s | 11,07 → 7,09 |

[M] Prefill was **not slower under load**; it was faster at load 12,72 than at 7,88.
Burners were cleaned up by exact PID.

**What does move prefill: content shape, ~30 %** (same token count, interleaved, two
rounds):

| Content | Tokens | Prefill |
| --- | ---: | ---: |
| plain prose | 25 621 | **470,1 tok/s** |
| JSON / agent-shaped | 25 645 | **330,6 tok/s** |
| plain prose | 25 621 | **481,1 tok/s** |
| JSON / agent-shaped | 25 645 | **335,3 tok/s** |

[H] With `--cpu-moe` the experts run on the CPU and different text routes to
different experts at different cost. The correlation is reproducible; the mechanism
is not isolated.

**Final state of the question:**

| Condition | Prefill |
| --- | ---: |
| plain prose, 25,6K | 470–481 tok/s |
| synthetic JSON, 25,6K | 331–335 tok/s |
| synthetic JSON, 27,8K | 294,6 tok/s |
| **real agent prompt, 25,1K** | **202 tok/s** |

[U] **Unexplained: ~1,45×** between a real agent prompt and synthetic JSON of the
same size. Investigation stopped deliberately: the residual is 1,45× on a
~2-minute cold prefill, while the measures already available (smaller context,
bounded tool output, fresh session) are worth more and need no theory. The next step,
if anyone wants it, is to replay a real captured agent request directly against the
backend — Guardian's capture holds the bodies.

[U] One test remains deliberately not performed: forcing cold page cache with
`drop_caches`, which is system-wide and would slow every other agent on the host.
That is an operator decision.

**Depth costs little for prefill**: 569,8 → 532,2 tok/s from 25K to 77K (−6,6 %)
[M]. Decode behaves the opposite way: 43,7 → 29,8 tok/s from 37K to 67K [M].

## S17. Verdicts, and how they were superseded

Source entry: former §8c. Two verdicts were published and both were later revised.
They are kept so the reasoning trail is visible.

**Verdict 1 (2026-12-07, superseded):** "llama.cpp stays the production engine;
Strata loses badly above ~8K depth and is not a candidate at 262K." — Correct for
route B. **Superseded by S13**, which shows the depth collapse is a property of the
single-card `.strata` route.

**Verdict 2 (2026-12-08, revised the same day):** route C is 1,5–2,4× faster than
route A on identical weights at identical probe score, flat from 2,1K to 32K depth.
The original boundary — "not tested at production context" — was **removed by
measurement** the same day: route C loads and serves at `-c 262144` with ~120 tok/s at
32K depth (S13b). The remaining boundary is **depth beyond ~32K**, not the context
allocation, plus an unmeasured quality comparison.

**What survives both revisions:**

- Route B has a hard depth limitation on one card; its niche is short context.
- Route C's measured advantage holds at a **262 144-token allocation** (S13b); what is
  still untested is **depth beyond ~32K**, not the context size.
- No quality measurement exists for any Strata route at long context.
- The n=14 probe cannot establish parity.
- Looping costs ~32 % (ctx 32k) / ~55 % (ctx 262 144) at T=2, and **its quality
  benefit is unmeasured** — the reasoning-token proxy is not a quality result.

**What died with the revisions**, recorded so nobody repeats them:

| Claim | Why it died |
| --- | --- |
| "Strata's decode collapses with depth" (as an engine property) | It is route-B-with-one-card; route C is flat at 32k |
| "The curves cross at 4K, so Compact only wins under 4K" | Route B only; route C changes the picture |
| "Looping changes nothing (±0,3 tok/s)" | No loop was loaded; the real cost is ~32 % |
| "Ambient load explains 4× prefill" | Controlled A/B/A refuted it |
| "Cold page cache explains the prefill gap" | Direct I/O counters refuted it |
| "RSS below weights+engram proves lazy disk reads" | RSS cannot distinguish process pages from page cache |

## S13f. The updated MTP draft heads: measured, and rejected (2026-12-08/09)

**What upstream changed.** Two commits titled "Update MTP weights (1207)" in
`Qwen/Qwen4-35B-A3B` — `e45bb952` at 2026-12-07 12:22Z and `c93e56b8` at 2026-12-08 06:25Z —
touch the MTP draft module only. The main weights are unchanged; this is a speculative-decoding
speed change, not a quality fix. Unsloth grafted the first one into its GGUFs on 2026-12-07
(commits 13:35–21:12Z: the graft script, the `mtp-*` rename, the benchmarks in the README) and
publishes the result as `MTP/mtp-Qwen4-35B-A3B-Q8_0.gguf`
(2 006 805 984 B, sha256 `09ee7bbd…`). The second revision is not in its repo yet.

**How Strata gets its drafter — and why it was stale.** Not from our GGUF.
`strata_control/qwen4_family.py` builds `mtp-rt` from `MTP_REPO = Qwen/Qwen4-35B-A3B` at the
**pinned** `HF_REVISION = 849378c8…` (the 2026-12-04 commit), reading only the 31 `mtp.*` tensors
by HTTP range requests: `tools/mtp_fetch.py fetch` → `tools/mtp_pack.py --experts q8_0` →
`tools/mtp_rt.py`. Our installed runtime was built 2026-12-07 20:14 from that pin, so it carried
the drafter of December 4 — two MTP revisions old. A pinned revision is a reproducibility
feature; here it also meant the improvement could not arrive on its own.

**What was done.** Downloaded the verified sidecar, checked its sha256 against the LFS hash from
the HF tree (match), and converted it with `tools/mtp_qwen4_rt.py` — the "published sidecar"
converter, not the pack chain — producing dense.bin 1 148 401 664 B + experts.bin 855 638 016 B
(1,9 GB, against 882 MB for the old runtime). Stamped it with `prepared_files.stamp(d, "mtp_rt")`;
`REQUIRED` is 0, so an unstamped runtime would have been accepted as version 0 as well — the
stamp documents provenance, it does not gate the start. The old runtime was moved aside, never
deleted.

**Result — A/B/A, same prompts, cache-warm, ctx 262 144, `--gpu 0,1`, kv int8:**

| workload | old drafter | updated drafter | draft acceptance |
| --- | ---: | ---: | --- |
| counting task, ~31 888-token prompt | 127,3 / 129,8 tok/s | 130,1 / 132,6 tok/s | 93,5 % → 98,8 % |
| reasoning task, 400 tokens | **112,9 tok/s** | 108,2 tok/s | 73,4 % → **62,4 %** |

The regression has a cause, and it is not the drafter's accuracy: on the reasoning workload the
updated drafter **proposes more and lands fewer** — 314 draft tokens against 271, of which 196
against 199 were accepted. More speculative work, less payoff, so the net is negative.

**Upstream's claim did not reproduce.** Unsloth measures 1,31× → 1,51× on one B200 with 13
prompts (chat, code, math, 8K context, 384 tokens, 3 drafts). That is a different machine and a
different workload mix, and the two workloads here are not that mix. Neither result refutes the
other; the point is that the gain is **workload-dependent**, and on the operator's workload it is
not there.

**Decision.** The December-4 drafter stays in use. The updated runtime is kept as
`mtp-rt.unsloth-dec7` (1,9 GB) for a larger sample, with the caveat that loading it costs ~1 GB
more memory than the old one — material on a 12 GB card.

**Reusable facts.** `STRATA_MTP_REVISION` (environment) overrides the pinned revision for
`mtp_fetch.py`; `--repo` accepts a full resolve base URL but then the tensors are *not* checked
against the pinned SHA-256; `prepared_files.stamp()` is how a hand-built runtime records its
provenance. The engine's flag parser rejects unknown flags loudly (`unknown argument: --lora`,
exit 2), so a mistyped option cannot be mistaken for a working one.

On route A the same question is answered differently: llama.cpp's `--spec-type draft-mtp` reads
whatever MTP the GGUF carries, so it needs the graft (Unsloth's `graft_mtp.py`, MTP bytes only,
sha256-guarded). This measurement makes that graft unnecessary rather than pending.

## S18. Quantization: the ISTA-DASLab GSQ-RCO build, verified but out of reach (2026-12-09)

**What it is.** `ISTA-DASLab/Qwen4-35B-A3B-GSQ-RCO-GGUF`, created 2026-12-05: 951 905 downloads
and 1 046 likes within four days, with two papers behind it (GSQ, arXiv 2604.18556; RCO, arXiv
2605.00649). It is not a uniform quantization: RCO assigns a quantization type **per tensor** by a
gradient-based sensitivity search under a total size budget, and GSQ quantizes each tensor
accurately at the assigned type.

| build | bits/weight | size |
| --- | ---: | ---: |
| IQ2_S | 2,75 | 13,4 GB |
| Q2_K_XL | 3,00 | 14,5 GB |
| IQ3_XXS | 3,25 | 15,5 GB |
| IQ3_S | 3,50 | 16,6 GB |

Ours is `UD-Q4_K_XL` at 36,0 GB (24,7 + 11,5), so the middle of that table is less than half.
The token embedding stays BF16 in every build and the 20 B n-gram embedding ships as a separate
shared file; in the checkpoint's architecture the routed experts hold 32,2 B of the 34,5 B that
the bit-width is measured over, which is why the per-tensor search spends its freedom there.

**Why it cannot be used here.** Strata runs catalogue models only. The Qwen4 catalogue offers
`Compact, Balanced, Ultra, UD-Q4_K_XL, UD-IQ4_XS, UD-IQ3_XXS, UD-Q5_K_XL, UD-Q6_K_XL, UD-Q8_K_XL`
— no ISTA entry — and `--model-path` rejects a GGUF Strata does not know. Verified:
`launch --model GSQ-RCO-IQ3_S --family qwen4-35b-a3b --plan` answers *"Qwen Qwen4-35B-A3B has no
size GSQ-RCO-IQ3_S"*. This is the same wall as the multilingual LoRA (S-notes, 2026-12-08): no
adapter input, and no foreign weights.

**A trap worth recording.** `Q4_K_M_MTP_Q8_0`, `SQ-96` and `GSQ-RCO-IQ3_S` all appear in the
model list `strata launch` prints, and none of them belongs to Qwen4 — they are Hy4-Flash and
Inkling-2-Mini builds. Quoting a name from that list without asking the family is how a wrong
conclusion gets written down; it happened once here and was caught by asking the catalogue.

**What Strata can run in the same bit class.** `UD-IQ4_XS` (9,0 GB still to fetch, 12 GB of the
model already present) and `UD-IQ3_XXS` (5,7 GB to fetch, 12 GB present). These are Unsloth
quants at a comparable budget — **not** the ISTA method — so they answer "does a smaller model
change the verdict", not "is GSQ-RCO better per bit".

**Why it still matters.** At 262 144 the binding constraint was VRAM: 24 232 MiB of 28 672, with
the 5060 Ti at 93 %. A ~16 GB model frees roughly 19 GB — room for a longer context, a larger KV
cache, or a card that is not at its ceiling. The test is therefore defined and **not run**: route C
at 262 144 with `UD-IQ3_XXS`, measuring VRAM, decode and a quality probe.

**Operator decision (2026-12-09):** do not run it now. Recorded because a smaller quantization is
of interest for smaller devices; not scheduled against this host.

## S19. Loop and MTP together: the policy says no, the engine says yes (2026-12-09)

**The question.** The operator asked whether MTP and looping really cannot run together. The
recorded answer had been "no", on the strength of Strata's own gate — and that gate turns out to be
a precaution, not a limitation.

**What the code does.** `qwen4_family.loop_drops_mtp(build, backend, loop)` is `True` for the GGUF
build on CUDA, and `qwen4_kind.extra_args()` acts on it: `--mtp`, `--spec` and `--spec-min-p` are
stripped and the plain `--spec 2` is restored, with the note *"The draft layer is off while Loop
(2 steps) is on."* Hand-written loop flags in `args` are stripped too — `qwen4_loop` is the only
switch (*"no Loop flag of either spelling reaches the engine, whoever wrote it"*), which is why
adding `--loop-adapter` to the profile produced an unchanged 31-argument argv.

**Why it looked like a hard rule, and why it is not.** The docstring gives its own reason: *"Q4-LOOP
**has not run** the MTP drafter together with `--loop-adapter` on the `strata` engine"* — and in the
same sentence, *"NOT on a .strata tier on a Mac (**measured: MTP works there with the Loop**)"*. So
the combination is measured working elsewhere; the GGUF/CUDA case is simply untested. Nothing in the
engine binary forbids it for `qwen4exp` (the `ERR DEVICE_LOOP requires MTP_GRAPH and MTP_CACHE_ONLY`
string is `hy4_flash`, and it points the other way — a loop that *demands* MTP).

**The test.** `loop_drops_mtp` patched to `False` in a wrapper module (no vendor file touched), a
profile carrying both `qwen4_loop` and the MTP arguments, engine started on port 11462 with 16 384
context. Production on :11460 was never touched; the test engine was stopped and its directory
removed afterwards.

The bypassed build produced 37 arguments with both sets present:

```
--mtp …/mtp-rt  --spec 3  --spec-min-p 0.5
--loop-adapter …/Qwen4-35B-A3B-Loop.safetensors  --loop-passes 2  --loop-coda universal
```

**Result — it starts and it drafts:**

| request | decode | drafts accepted |
| --- | ---: | ---: |
| thinking **on** (loop 2 passes + MTP) | **67,5 tok/s** | 72 of 87 (83 %) |
| thinking **off** (single-pass + MTP) | **107,2 tok/s** | 22 of 24 (92 %) |

VRAM 9 097 + 15 161 = 24 258 MiB, no error in the engine log, and the MTP verify machinery is
visibly alive next to the loop (`strata verify: capturing the 2-token window`).

**A second finding, and it changes how a Loop profile should be built.** The supervisor announces at
start: *"loop_direct_t1: non-thinking requests (enable_thinking=false) run stock single-pass
(loop_passes=1) unless overridden"*. The loop cost is therefore paid **only when a request actually
loops**: 67,5 versus 107,2 tok/s is ~37 %, in line with the ~32 % measured at ctx 32k, but a
non-thinking request pays nothing.

**What this does not prove.** One prompt of 40 tokens, 120 and 37 generated tokens, 16 384 context,
one slot. It is a feasibility result, not a benchmark. The pair can still misbehave at 262 144, with
parallel slots, or over long generations — and the vendor may have had reasons beyond "not run yet".
A longer measurement at production context must precede any production use.

**Consequence for the second profile.** Per policy it would lose the drafter (~45–55 tok/s at 262k);
with the gate relaxed it keeps both. Relaxing it means a local vendor patch (maintenance debt, and
`strata update` would discard it) or an upstream request — and the docstring's "has not run … yet"
invites the latter. Evidence for that report is the table above plus the raw serve lines kept in
`/tmp/looptest-uitkomst/`.

## S20 — `--moe-cache-mib` was leaving a third of the VRAM idle (llama variant)

**Observation (operator, 2026-12-11 12:43 CET):** with Qwen4 on the llama engine only about
70 % of the VRAM is used, so too much stays in RAM and the engine is slower than it needs to be.

**The observation is correct.** Measured on the running engine at 00:35Z:

| card | used | total | used % |
| --- | ---: | ---: | ---: |
| RTX 3060 (GPU0) | 8 591 MiB | 12 288 MiB | 70 % |
| RTX 5060 Ti (GPU1) | 11 670 MiB | 16 311 MiB | 72 % |

8 338 MiB of VRAM was doing nothing. **The cause is a knob, not a limit.** `--cpu-moe` keeps every
MoE expert in host RAM by design — that is what makes the 12 GB + 16 GB split work at all. The
matching knob is `--moe-cache-mib`: *"GPU cache size in MiB for the MoE experts kept in the CPU;
with multiple GPUs it is split among them like the layers (`--tensor-split`)"*, default 0
(disabled). The profile carried 9000, which is 3 600 MiB on GPU0 and 5 400 on GPU1, and the rest of
the cards was simply never used. Every expert outside that cache has to be streamed over PCIe
during prefill and decode.

**Change:** `--moe-cache-mib 9000 → 15500` in the llama profile of caretaker's
`models.local.settings.yaml` (gitignored live config, backed up to
`models.local.settings.yaml.bak-moecache-20261211T114426Z`). Sized to the measured free space, not
to a round number: 15 500 splits 6 200 / 9 300 MiB, which lands at

| card | used | total | used % |
| --- | ---: | ---: | ---: |
| GPU0 | 11 123 MiB | 12 288 MiB | 90 % |
| GPU1 | 15 568 MiB | 16 311 MiB | 95 % |

**Measurements** — same host, same binary, same engine, one variable, engine restarted between
arms (`POST /unload` + `POST /ensure {"model":"qwen4-35b-a3b@llama"}`):

| workload | cache 9000 | cache 15500 | delta |
| --- | ---: | ---: | ---: |
| decode, 400 tokens warm, n=3 vs n=5 | 52,3 – 57,2 tok/s | 62,9 – 63,7 tok/s | **+11 %** |
| prefill, 22 255-token prompt | 141 tok/s · 157,6 s | 222 tok/s · 100,1 s | **+57 %** |
| VRAM growth over 22 255 tokens | +79 MiB | +86 MiB | ≈ 4 MiB per 1k tokens |

Two honesty notes on those numbers. The best samples at 15500 reached 68,7 – 69,1 tok/s, but the
*sustained* figure is ~63; the 9000 arm was re-measured after the first 15500 arm precisely to keep
that from becoming the claim. And the prefill arm is the one that matters for real work — 36 % less
wall time on the same prompt is worth more than the decode delta, because a cold request pays
prefill first.

The A/B/A ordering was 9000 → 15500 → 9000 → 15500 so the change could not be confused with warm-up:
the slowest 15500 arm (62,9) still beats the fastest 9000 arm (57,2).

**What this does not prove.** No run at 200k+ context, one slot, one prompt, no parallel slots, and
`--moe-cache-cpu-share` was left at its default 0.00 (misses upload rather than compute on the host).
Extrapolating the 4 MiB/1k growth to the declared 262 144 would consume ~1 GB more and leave roughly
700–800 MiB headroom — feasible on paper, unverified in practice. If long-context work ever becomes
the normal case, trim the cache back to ~14500 rather than trusting the extrapolation.

**Follow-ups this opens.** (a) the 9000 came from a production backup and was never justified — a
number nobody chose; (b) `--moe-cache-cpu-share` is a second, untouched lever on the same trade-off;
(c) `--tensor-split 0.40,0.60` against a 12 GB + 16 GB pair is 42,9/57,1 by capacity, so the split
is slightly over-weighted to the smaller card — harmless today because both cards land at 90/95 %,
but it is the next knob if the cache is ever pushed further.

## S21 — Why a Strata cold start takes 30-110 s, and what can actually be shortened

**Question (operator, 2026-12-14):** "why does a cold start with strata take so long, can it be sped up?"

Measured on aikvm3 with the engine's own log (it carries no per-line time, so the phases had to be
attributed by tailing the file and stamping arrival times — see the log finding at the end).

**Phase breakdown of one cold start (release → ready ≈ 80 s):**

| phase | cost |
| --- | ---: |
| GPU-0 GEMM library warmup (`STRATA_PREFILL_WARM=0` skips) | **50 929 ms** |
| GPU-1 same warmup | 1 183 ms |
| expert cache, 3840 slots from the profile | 1.2 s (5 905 MB/s) |
| layer split / verify windows / session setup | ~4 s together |

**The warmup has a distribution, and it is card-specific.** Across every start in the log:

```
GPU0  n=111  min=11 807  median=20 933  p95=83 299  max=83 299  mean=22 905  (ms)
GPU1  n=109  min=591     median=785     p95=7 759   max=7 759              (ms)
```

Median ratio **26.7×**; no start among 111 puts GPU1 near GPU0's floor. Same code, same model, same
run — the warmup is per-card autotuning and the two cards differ by an order of magnitude.

**Two regimes, not one.** A cold start is not a single cost:

| start kind | dominant term | observed |
| --- | --- | --- |
| first start after long idle (cold page cache) | **file loading** — 10.7 GiB PLE table + 782 MB pack | >112 s loading alone; killed before any warmup line |
| restart with warm page cache | **GPU-0 warmup** | 31-87 s total, of which 16.5-68.8 s is the warmup |

Readiness across 12 served starts of one night (warm page cache): min 31 s, median 42 s, max 87 s.
The 120 s wake budget (`CARETAKER_STRATA_WAKE_TIMEOUT` default) exceeds that sample's maximum, so
these starts do **not** explain the intermittent deadline misses — the misses came from the other
regime, and the sample was never evidence for the budget in the first place.

The only cold-cache start observed was killed after **>112 s of loading and before any warmup line
appeared**, so its total readiness time is unknown: the cold-cache regime has a floor and no
measured distribution. Combining that floor with the warm-cache warmup maximum is an illustration,
not a measurement: 112 + 83 = **195 s**, which neither the 170 s caretaker budget nor Guardian's
180 s `activation_deadline_seconds` covers.

170 s was chosen as 10 s below the gateway deadline, deliberately: a caretaker budget *above* it
moves the refusal into Guardian instead of removing it. It is adequate for every warm-cache start
observed (max 87 s) and it does not make a cold-cache start fit — that one is bounded by the disk
and by cache residency rather than by patience, which is why the remedy there is not a bigger
constant.

**Wasted starts are countable without touching the log.** The supervisor writes one timed
`[strata] … engine started` line per activation:

```
"engine started" lines   117
"session is up" lines    111
difference                 6   (12-08 23:02 & 23:03, 12-09 10:32, 12-11 02:00, 12-11 15:15, 12-14 02:00)
```

**Not a defect: two concurrent ensures are two waiters on one start.** Two accepted activations
three seconds apart were initially read as a double load; the start lines show one start at
02:03:03 with both responses at 02:04:27 and 02:04:30, and no second start until 02:14:52. Join-in-
flight works; what is missing is only that the response does not say it joined instead of loaded.

**The log itself is the reason this needed external instrumentation.** Both writers are inside the
strata tree: the supervisor opens the file (`serve/server.py`, `appendlog.open_append`) and gives the
engine child the same handle as `stderr`. The supervisor's lines carry
`%Y-%m-%d %H:%M:%S` — local time, no zone — and the child's lines carry no time at all, so a 51 s
phase and a 2 ms phase are indistinguishable. On aikvm3 `TZ=Etc/UTC`, so those supervisor
timestamps happen to *be* UTC and a reader can line them up against a UTC record without noticing
anything (measured: `02:03:03` + 84 s = `02:04:27`, matching the caller's UTC response exactly).
The format does not say that. On a host with a real offset the same file would silently shift by an
hour with nothing in it to show the change, which is the difference between "correct" and
"accidentally correct". Fixing it means patching a vendored tree
(`/home/flip/strata` is not a git repository and ships `SHA256SUMS.txt`) or asking upstream, which
needs the operator's permission; the operator chose to leave it. The half that looked "already done"
is the half that would fool the next reader: a timestamp nobody can interpret without knowing the
host's zone — and here it is only right because the host's zone is UTC.

**What this does not prove.** One host, one model, one binary (0.1.77). The p95 applies to the
warm-cache regime only. `STRATA_PREFILL_WARM=0` was **not** measured here: skipping the warmup moves
its cost to the first request, so the A/B takes two numbers (cold start *and* first-request latency,
with the warmup value attached per run as a covariate) and runs in a window where no other engine
holds the cards.

**Follow-ups.** (a) the warmup A/B, after the running campaign releases; (b) the
26.7× asymmetry is an upstream question for Niko1221/Strata — if the warmup is genuine per-card
autotuning, one of those numbers is wrong by an order of magnitude; (c) the idle-release churn was
measured at 2.66 % of run wall time on one night (118 s of replacement against 4 439.6 s), so an
engine-hold is not justified on that evidence yet.

## S22 — Strata: a manual layer split (K=18) fills the 3060 and lifts prefill 9.7 %, decode flat

**Question (operator, 2026-12-15):** let Strata use as much of the VRAM as possible, the way
`--moe-cache-mib 15500` did for llama (S20); expect the same boost. Measured in the maintenance
window of 2026-12-15 20:25–20:38Z on the upgraded engine (**0.1.81**, control 0.1.82 / v0.2.32),
model `qwen4-35b-a3b` (UD-Q4_K_XL GGUF, 262 144 context).

**Where the VRAM actually stood** (production profile, `layer_split: auto` → K=15): the auto split
runs layers 0-14 on the 3060 and 15-39 on the 5060 Ti. The 3060 holds all 3 840 expert pairs of its
layers (6.80 GiB), the 5060 Ti 5 139-5 144 of its 6 400 (10.54 GiB) — **88 % of the experts
resident**, decode hit rate 97.9-99.5 %. Yet 2 989 MiB on the 3060 and 758 MiB on the 5060 Ti were
free after load. Two knobs look like they could spend that: `--expert-cache N`, which on the 3060
already sits on its 3 840-pair ceiling, and `--vram-reserve-mib 512`; the per-card expert caches
(`--expert-cache-device1..3`) and `--peer-device` are rejected beside `--layer-split` (engine 0.1.81
help: *"Not with --layer-split"*). The only real lever is a **manual split**: `layer_split` is the
first layer of the later card, so `"18"` gives the 3060 layers 0-17 (4 608 pairs) and the 5060 Ti
18-39 (5 632 pairs) — more of the 3060's idle memory turns into resident experts.

**Method.** Test port 11461, one fresh load per arm with the production args unchanged except the
one knob (`--expert-cache auto --prefill 4096 --vram-reserve-mib 512 --kv int8 --mtp …
--spec 3 --spec-min-p 0.5 --max-context 262144 --kv-resident 16384`). Per arm: expert slots and
free VRAM from the engine's own start lines, VRAM per card after load, 3 × 400-token decode (one
short warm-up first), one 24 535-token prefill (`max_tokens: 1`), then stop and verify the VRAM was
released (1/2 MiB between arms). Pass 1 ran `auto → k18 → k19 → reserve256`; because the host load
average fell from ~10 to ~7 during that pass, the two leading arms were repeated alternating
(`auto → k18 → auto → k18`) — three independent loads each, ranges below.

| arm | split / resident | slots CUDA0 / CUDA1 | VRAM after load (3060 / 5060 Ti) | free after load | decode 3×400 warm, tok/s | prefill 24 535 tok |
| --- | --- | --- | ---: | ---: | --- | --- |
| **auto** (3 loads) | auto → K=15 · 88 % | 3 840 / 5 139-5 144 | 8 941 / 15 152 MiB | 2 989 / 758 | 103.2, 117.3, 119.2 · 93.9, 105.5, 113.1 · 106.9, 117.4, 109.6 | 8.090 / 7.888 / 8.017 s → **3 032.9 / 3 110.4 / 3 060.2** |
| **k18** (3 loads) | "18" (0-17 / 18-39) · **96 %** | 4 608 / 5 172-5 210 | **10 683** / 15 152 MiB | 1 247 / 758 | 111.3, 115.8, 113.3 · 113.9, 116.3, 113.8 · 113.2, 113.7, 114.7 | 7.222 / 7.412 / 7.247 s → **3 397.2 / 3 310.0 / 3 385.6** |
| k19 (1 load) | "19" (0-18 / 19-39) · 98 % | 4 846 / 5 214 | 11 229 / 15 152 MiB | 701 / 758 | 110.2, 112.5, 111.7 | 7.509 s → 3 267.2 |
| reserve256 (1 load) | auto → K=16 · 92 % | 4 096 / 5 294 | 9 527 / 15 408 MiB | 2 403 / 502 (CUDA1 **LOW**) | 106.5, 115.2, 112.8 | 7.500 s → 3 271.2 |

**Verdict — the llama-sized boost does not exist here.**

- **decode is flat**: warm runs 2-3, auto 113.7 vs k18 114.6 tok/s = +0.8 %, inside the noise. Auto's
  first run after a fresh load is the unstable one (93.9-106.9); k18 is steady at 113-116. Auto's
  K=15 was already right for decode.
- **prefill wins +9.7 %** for k18: 3 067.8 → 3 364.3 tok/s mean over three loads each, with
  non-overlapping ranges. k19 (+6.5 %) and reserve256 (+6.6 %) trail it, and reserve256 also makes
  auto pick K=16 and leaves CUDA1 at 502 MiB — the engine logs a LOW warning ("a full card can stall
  a request").
- **k18 is the only candidate that won**: 96 % of the experts resident (from 88 %), the 3060 at
  10 683 / 12 288 MiB (from 8 941), 1 247 MiB still free, 5060 Ti unchanged, no LOW warning.

**Change (operator approved 2026-12-15):** `layer_split: auto → '18'` in the `qwen4-35b-a3b` strata
entry of caretaker's `models.local.settings.yaml` (backup
`models.local.settings.yaml.bak-pre-layersplit-20261215T215531Z`); `qwen4-35b-a3b-loop` stays on
auto (not measured). Verified live: profile `layer_split "18"`, argv `--layer-split 18
--conversation-cache-mib 23552`, engine log `CUDA0 runs layers 0-17`, `CUDA1 runs layers 18-39,
expert cache 5210 slots`, `96% of the experts resident`, VRAM 10 683 / 15 152 MiB, `/v1/models`
200 with `max_model_len 262144`.

**Finding on the way in (caretaker#81).** After the edit, `POST /strata/release` +
`POST /strata/ensure` returned 200 in 35 s but regenerated the **old** profile (`auto`, K=15,
8 941/15 152 MiB): `caretaker/strata.py` `_resolve_target → _variant_for → _catalog()` reads
`manager.models`, and `_maybe_reload_config` is only called from the llama paths and `/status`. A
`GET /status` first, then release + ensure, produced the `'18'` profile. Filed by Loopwarden as
[caretaker#81](https://github.com/m0nklabs/caretaker/issues/81).

**What this does not prove.** One host, one model, one engine version (0.1.81); prefill is one
prompt per fresh load; decode runs were noisy and the repeat was prompted by a falling load
average. A manual split is fixed: auto would re-place the layers when a future engine, context or
model change moves the optimum, whereas `'18'` will not. No completion tok/s was measured on k18
after the change — the bench's llama campaign took the GPU at 21:58:12Z right after the argv
verification.

**Follow-ups.** (a) one real completion on k18 in a GPU gap; (b) caretaker#81 (make `/strata/ensure`
re-read the catalog); (c) measure `qwen4-35b-a3b-loop` separately if it ever becomes a production
target (it carries a loop adapter and different spec args).
