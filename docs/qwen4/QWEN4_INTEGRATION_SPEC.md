# Qwen4-35B-A3B Integration Spec — Guardian local managed provider

> Status: **phase 1 executed, phase 2 pending** (2026-12-04). Backend build and
> model download artefacts exist on disk; the model has **not** been loaded yet,
> no config entry written, no service touched, nothing pinned. Operator decision
> pending on the turbo4 departure (§2.4) and the production switch (§9).
> Evidence labels: **[V]** = verified in this session by reading code, GGUF bytes,
> vendor docs or live system state (see §11 for the command); **[I]** = inferred
> from verified facts; **[A]** = assumption, validate at execution time.

## 0. Goal

Make `Qwen/Qwen4-35B-A3B` the local daily driver on the managed host, on
**vanilla upstream llama.cpp** (no TurboQuant fork), with:

- an explicit RAM/VRAM/SSD split (experts in RAM, engram table on NVMe, attention+KV on GPU),
- the largest context that does not degrade quality ("max context without rot"),
- KV cache quantisation that is not the lossy default `q4_0`.

Model: 35B total / 3B active MoE + 20.5B-value n-gram ("Engram"/PLE) table +
2B MTP head, 40 layers of `3 × (Gated DeltaNet → MoE) + 1 × (Qwen Sparse
Attention → MoE)`, 1,048,576 native context, vision projector, Apache-2.0.
Base checkpoint `Qwen/Qwen4-35B-A3B` (created 2026-12-03); quants from
`unsloth/Qwen4-35B-A3B-GGUF` [V].

## 1. Verified model budget (UD-Q4_K_XL, from the GGUF header itself)

Parsed out of shard 1 with a minimal GGUF reader (range-read over HTTPS), so these
are byte-exact, not estimates [V]:

| Component | Size | Placement |
| --- | ---: | --- |
| Routed expert tensors (256 experts × 40 layers) | **21.94 GB** | host RAM (mmap page cache) + GPU expert cache |
| Attention + SSM/GDN + shared-expert + norms | 2.02 GB | VRAM |
| `token_embd` + output | 0.71 GB | VRAM |
| MTP / NextN layer | 0.04 GB | VRAM + draft |
| **Engram table** `per_layer_token_embd.weight` (128 × 160,003,584) | 11.52 GB (IQ4_NL) · 21.76 GB (Q8_0) · 40.96 GB (BF16) | **NVMe, lazily read** |
| Vision projector `mmproj-BF16.gguf` | 0.90 GB | VRAM (independent of `-ngl`) |

Arch metadata read from the same header [V]: `block_count 41` (40 + MTP),
`context_length 1048576`, `expert_used_count 8`, `expert_feed_forward_length 512`,
`head_count 16 / head_count_kv 2`, `key_length 256`, `rope.dimension_count 64`,
`rope.freq_base 1e7`, `indexer.head_count 4 / key_length 128 / **top_k 2048**`,
`ssm.conv_kernel 4 / state_size 128`, `full_attention_interval 4`,
`nextn_predict_layers 1`.

Engram quality per variant, from the vendor's own table [V]: relative RMSE vs
BF16 = 0.0053 (Q8_0), 0.0377 (Q5_1), 0.0758 (IQ4_NL); Q8_0 has the same mean KLD
as BF16 on UD-Q4_K_XL, IQ4_NL costs ~6 %. **Q8_0 is the sweet spot** — it lives
on disk, so the extra 10 GB costs disk, not RAM.

## 2. llama.cpp — the update is mandatory, not optional

### 2.1 Why

Production backend today: `worktrees/b11790-tq4` (**upstream b11790, 2026-10-21**,
TurboQuant+ fork) pinned through
`/etc/systemd/system/llama-server.service.d/30-flashnext-backend.conf` [V].

`qwen4exp` as an architecture has existed since 2026-08-27 (PR #27742), so that
binary *recognises* the arch. What it lacks is **Qwen4-35B-A3B support proper**:
[ggml-org/llama.cpp#33626](https://github.com/ggml-org/llama.cpp/pull/33626)
("model: qwen4", merged 2026-12-03) adds the in-tree chat template
(`models/templates/Qwen4-35B-A3B.jinja`), the tokenizer pre-type
`LLAMA_VOCAB_PRE_TYPE_QWEN35` + `ignore_merges`, `LLM_TYPE_35B_A3B`, the dense-FFN
path in `src/models/qwen4exp.cpp`, and the tool-call parser changes [V]. The Oct
binary also predates `--ple`/`--shard` (#31185, 2026-11-09) [V, `grep -c '"--ple"' common/arg.cpp` = 0].

Given the shipped Jinja template is explicitly "for compatibility only" and the
reference tokenizer distinguishes control tokens at ID level, running this
checkpoint on the pre-#33626 binary is a tokenizer/template hazard, not a
performance question.

### 2.2 What is now built

`worktrees/v111-cu128`, tag **v1.1.1** (commit `1579b0254`, 2026-12-04) [V]:

```
cmake -DGGML_CUDA=ON -DCMAKE_CUDA_COMPILER=/usr/local/cuda-12.8/bin/nvcc \
      -DCMAKE_CUDA_ARCHITECTURES="86;120" -DBUILD_SHARED_LIBS=ON \
      -DGGML_NATIVE=ON -DGGML_CUDA_FA=ON -DLLAMA_CURL=ON
```

Deliberately mirrors the production build flags (`GGML_NATIVE`, graphs on, shared
libs, arch `86;120`) so the only delta is the version. Verified: reports
`1.1.1-dev (build 12977)`, enumerates both GPUs, and `--help` contains `--ple`,
`--shard`, `--moe-cache-mib`, `--moe-cache-cpu-share`, `--cpu-moe`,
`--n-cpu-moe`, `--lazy-mode`, `--load-mode`, `--spec-type`, `--numa`,
`--fit-target`, `--kv-unified-per-slot` [V].

Two deviations to fix before this becomes the production pin:

- **KV-quant coverage.** This build has the default kernel set
  `GGML_CUDA_FA_QUANTS=q4_0-q4_0;q8_0-q8_0;f16-f16;bf16-bf16;f8_e4m3-f8_e4m3`
  [V, CMakeCache]. Any **asymmetric K/V pair** (e.g. `-ctk q8_0 -ctv q4_1`) is not
  compiled and falls back to the f16 kernel with a warning
  (`docs/build.md`) [V]. Rebuild with `-DGGML_CUDA_FA_QUANTS=all` if that option
  wins the bench.
- **Runtime linkage.** nvcc was pinned to 12.8 but `ldd` resolves
  `libcudart.so.13` from `/usr/local/cuda-13.3` [V]. It runs, but pin
  `-DCUDAToolkit_ROOT=/usr/local/cuda-12.8` for reproducibility.

### 2.3 Flag facts that cost time if guessed (all [V] in v1.1.1)

- `--ple` is an **alias of `--shard`** (`{"--ple", "--shard"}, "FNAME,..."`),
  documented as "extra GGUF shards for the model … paths may live anywhere,
  including on different drives". This is the mechanism for putting the engram on
  a different disk than the weights.
- There is **no `--engram` flag**; the engram is the `per_layer_token_embd`
  tensor, handled by `-ot per_layer_token_embd=CPU` plus lazy reads.
- `--lazy-mode on|auto|off` (default `auto` = lazy only for marked tensors
  > 4 GiB) **requires mmap**: `use_mmap = load_mode ∈ {mmap, mmap+mlock, auto}`,
  and `lazy mode auto` is downgraded to `off` when `!use_mmap` [V,
  `src/llama-model-loader.cpp`, `src/llama-model.cpp`]. **`--load-mode none`
  disables mmap**, therefore disables SSD-served engram.
- `--moe-cache-mib N` = GPU cache for experts kept on the host, "split among the
  GPUs like the layers (`--tensor-split`)"; `--moe-cache-cpu-share F` = share of
  cache misses computed on the CPU instead of uploaded (default `0.0`) [V].
- `--spec-type draft-mtp` loads the MTP head **from the main GGUF**; no second
  file needed for unsloth quants [V].
- `-ctk/-ctv` are global, not per-layer, and the **QSA indexer cache inherits
  them** (`src/llama-memory-hybrid-idx.cpp`) — quantising K also quantises the
  block-selection keys [V].
- KV types accepted: `f32, f16, bf16, f8_e4m3, q8_0, q4_0, q4_1, iq4_nl, q5_0,
  q5_1`; FA kernels are compiled per `type_K-type_V` pair [V].

### 2.4 The turbo4 collision (blocks a vanilla switch)

16 entries in the caretaker model registry use `kv_type: turbo4`
(gemma-4-26B ×3, qwen3.8-27b ×7, granite, qwen3.5-9b ×4, viescore2-era leftovers)
[V, `grep -c`]. turbo2/3/4 exist only in the fork (block layouts in
`ggml/src/ggml-common.h`: turbo4 = 66 B / 128 values = **4.125 bpw**, turbo3 =
50 B = 3.125, turbo2 = 34 B = 2.125) [V]. A vanilla v1.1.1 binary **cannot serve
those entries**.

Two ways out, operator decision:

- **(A) Merge v1.1.1 into the TurboQuant+ fork and rebuild** — keeps turbo4 and
  both VRAM-fit reverts (`#23907`, `#23485`); more work, no regressions.
- **(B) Migrate those entries to `q8_0` and run vanilla** — simpler, but KV
  roughly doubles for those models (see §5 for why that may still be fine) and
  the two fit reverts are lost.

Recommendation: **(B) for the Qwen4 path only, (A) before flipping the host-wide
pin** — Qwen4 needs a build with #33626; the rest of the fleet needs a decision
either way.

## 3. Serving recipe (target, unverified until the load test)

```
-m <shard 1>  --ple <engram-Q8_0.gguf_file>
-c 262144 -ngl 99 --tensor-split 0.43,0.57
--cpu-moe --moe-cache-mib 17000
-ctk q8_0 -ctv q8_0 -fa on --jinja
--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU
--mmproj mmproj-BF16.gguf --parallel 1
--spec-type draft-mtp --spec-draft-n-max 2
-ub 512 --host 127.0.0.1 --port <test port> --slot-save-path <slots>
```

VRAM arithmetic (27.9 GB usable across both GPUs, 0.6 GB other processes):
2.77 GB non-expert + 3.2 GB KV (256K, q8_0) + ~2 GB graph/compute → ~8 GB, leaving
~18 GB expert cache = ~77 % of the 21.94 GB expert set resident on the GPUs.

### 3.1 Blocker: the launch-args builder hard-codes `--load-mode none`

`caretaker/manager.py::_build_args_string()` (mirrored byte-identically in the
guardian) always emits

```
-m {path} -c {ctx} -ngl {ngl} -ctk {kv} -ctv {kv} --host … --slot-save-path … --load-mode none
```

[V, `caretaker/manager.py:845-848`]. With `none` → no mmap → `--lazy-mode` inert →
the engram becomes **fully resident in RAM** and nothing is served from disk.
`scripts/start_llama.sh`'s fallback ARGS also carry `--no-mmap`.

Proposal (small, testable, backwards-compatible): add an optional
`load_mode` key to the model config, defaulting to `none` so every existing entry
keeps byte-identical args, and emit `--load-mode <value>` from it. Must land in
**both** builders at once — the contract is "byte-identical to the guardian's
`_build_args_string`". Interim workaround for benchmarking only: append
`--load-mode mmap --lazy-mode on` through `extra_args` (later flag wins).

## 4. Context policy — 262,144, and the evidence for it

The QSA indexer budget is a **fixed 2048 tokens per query** (512 blocks × 4
tokens); it does *not* scale with context [V: GGUF `indexer.top_k 2048`,
`config.json indexer_budget`, vendor docs, architecture paper]. At 1M context a
query therefore attends to ~0.2 % of the sequence; the rest is compressed by the
DeltaNet state.

Degradation is documented in the architecture paper's own table (same QSA family)
[V]:

| Metric | 128K | 256K | 512K | 1M |
| --- | ---: | ---: | ---: | ---: |
| RULER | 99.89 | 99.62 | 98.95 | 93.00 (512K–1M band) |
| **MRCR 8-needle** | **95.98** | **93.00** | **40.53** | **26.44** |

Multi-needle recall collapses between 256K and 512K. That is the "context rot"
line: **256K is the knee**. Every official serving recipe ships 256K
(`-c 262144`). Recommending 262,144 for the daily driver, 1M only as an explicit
second entry with the caveat.

KV cost is small because only the 10 QSA layers grow (30 DeltaNet layers carry a
constant recurrent state): **22.5 KiB/token** including the indexer cache [V,
arch metadata × 10 layers]:

| Context | f16 | q8_0 | q4_1 | turbo4 |
| ---: | ---: | ---: | ---: | ---: |
| 128K | 3.02 GB | 1.60 GB | 0.94 GB | 0.78 GB |
| **256K** | 6.04 GB | **3.20 GB** | 1.88 GB | 1.55 GB |
| 512K | 12.08 GB | 6.40 GB | 3.77 GB | 3.10 GB |
| 1M | 24.16 GB | 12.80 GB | 7.53 GB | 6.19 GB |

## 5. KV cache type policy

Recommendation order for this model:

1. **`-ctk q8_0 -ctv q8_0`** (default) — 3.2 GB at 256K, effectively lossless.
2. **f16** if the expert cache can spare 2.8 GB — zero quantisation loss, and at
   256K it still fits.
3. **`-ctk q8_0 -ctv q4_1`** if a 4-bit-ish K/V cache is wanted (2.5 GB) — but this pair is
   **not compiled** in the documented build, so it only behaves as intended after a rebuild.
   The recorded set (§2.2, the build's `CMakeCache.txt`, and the source default in
   `ggml/CMakeLists.txt:208`) is `q4_0-q4_0;q8_0-q8_0;f16-f16;bf16-bf16;f8_e4m3-f8_e4m3`:
   every **asymmetric** K/V pair — `q8_0`/`q4_1` included — falls back to the f16 kernel with
   a warning, so the memory saving is real while the speed is f16 speed. Benchmark it only
   after rebuilding with `-DGGML_CUDA_FA_QUANTS="…;q8_0-q4_1"`. `f8_e4m3` *is* in the set, as
   the symmetric pair `f8_e4m3-f8_e4m3`; `iq4_nl` is the type that is accepted by the CLI but
   absent from it.
4. **Never `-ctk q4_0` on this architecture**: RoPE sensitivity *and* the indexer
   inherits `-ctk`, so `q4_0` K degrades block selection, not just values.

Why turbo4 is not needed here: at 256K it saves 0.14 GB vs `q4_0` and 1.65 GB vs
`q8_0` out of a ~18 GB expert cache. Measured +11 % decode for turbo4 exists on
this hardware (`FORK_BENCHMARK_NOTES.md`, Qwen3.6-35B, 89.1 vs 80.3 tok/s) but was
measured against a `q4_0` baseline on a fully GPU-resident model. Two facts from
our own handoffs argue against it: turbo4 **corrupted** greedy/format-critical
output on small models (`caretaker docs/HANDOFF.md` 2026-10-22: viescore2 garbled,
`llama3.2` broke "reply exactly: OK", 27B-class stayed coherent), and the fork
additionally auto-upgrades K→q8_0 at GQA 8:1, so "turbo4" was already effectively
asymmetric.

## 6. Upstream defects that constrain the settings

- [#33673](https://github.com/ggml-org/llama.cpp/issues/33673) — CUDA illegal
  memory access with `--spec-type draft-mtp --spec-draft-n-max ≥ 2` **combined
  with** `--parallel 2`+ on this exact model; clean at depth 1, `-np 1`, or with
  `GGML_CUDA_DISABLE_GRAPHS=1`. → run depth 2 only with a single slot, or depth 1
  when serving multiple slots.
- [#33723](https://github.com/ggml-org/llama.cpp/issues/33723) — MTP `hnorm` uses
  a per-stream grouped RMSNorm instead of the global one; draft acceptance is
  ~59.9 % instead of 62.3 %. Expect MTP to underperform until fixed.
- None of this blocks the text path.

## 7. Bench plan (not yet run)

Variant matrix on a scratch port, one server per variant, warm-up + fixed greedy
prompts, server-reported timings, VRAM/RAM sampled per variant (reuse the
`scripts/bench_qwen36_variants.py` pattern — it already does launch → health →
3 runs → teardown → wait-for-VRAM-release):

1. engram **SSD** (`--lazy-mode on`, mmap) vs **RAM** (`--lazy-mode off`) → the
   price of the SSD split; also the cold-prefill penalty at 32K/128K prompts.
2. `--moe-cache-mib` 12k / 15k / 17k / 19k → how far the expert cache can grow.
3. MTP off / n-max 1 / n-max 2 → real acceptance and the #33673 boundary.
4. `-ub` 256/512/1024 × `-ctk q8_0` / `f16` → prefill throughput vs VRAM.
5. context 128K / 256K / 512K → prefill at depth + TTFT.
6. `--numa off|distribute` × `-t/-tb` → only meaningful once the host has two
   NUMA nodes (`VM_HOST_SETUP.md` §2.1).

`llama-bench` (v1.1.1) **cannot** cover items 1–3: it has no `--ple`, no
`--cpu-moe`, no `--moe-cache-mib`, no `--spec-type` [V]. `llama-fit-params`
optimises memory fit, not throughput, and also cannot load a `--ple`-only set.
`tools/tuning` in llama.cpp is a **Metal kernel tuner**, not a settings tuner [V].

## 8. Host, VM and BIOS

Moved to **[`docs/VM_HOST_SETUP.md`](../VM_HOST_SETUP.md)** (2026-12-04): board
identity, the memory-channel finding, PCIe/CPU2 lane wiring, what the firmware
exposes, the VM-definition gaps and the BIOS checklist for the on-site pass.

Only two host facts matter for *this* model:

- **The CPU expert path may be limited by memory bandwidth**, but that bottleneck
  has not yet been demonstrated for this model. EDAC/controller evidence shows
  two populated channels with two DIMMs each, not four channels. The earlier
  ~55–60 GB/s ceiling was based on global-scope sysbench logical reads and is
  withdrawn. CPU2 with 2+2 DIMMs may expose four populated channels in aggregate;
  actual bandwidth and model speed depend on board wiring, memory placement,
  thread affinity and QPI traffic. See
  [`memory-before.md`](../../data/aikvm2-memory-baseline-2026-12-04/memory-before.md) for the
  replacement baseline and `VM_HOST_SETUP.md` §2.1 for the qualified CPU2 plan.
  No thread/NUMA setting is benchmark-proven optimal yet.
- **Where the engram file lives**: it is the only file read randomly per token, so
  it belongs on the DRAM-cached NVMe; `--ple` may point at a different drive than
  the weights. Storage map and the 2 TB NVMe assessment: `VM_HOST_SETUP.md` §2.6/§3.

## 9. Open decisions (operator)

1. **Production switch route** — merge v1.1.1 into the TurboQuant+ fork (§2.4 A)
   or migrate the 16 turbo4 entries to `q8_0` and go vanilla (B). Recommendation:
   B to unblock Qwen4 now, A before changing the host-wide pin.
2. **1M as a second registry entry** next to the 256K daily driver, or not.
3. **`load_mode` config key** in caretaker *and* guardian (§3.1) — approve the
   code change; it is the difference between a RAM-only engram and a real
   RAM/NVMe split.
4. ~~flashrom read-only SPI dump on `.K`~~ — attempted 2026-12-04, **not possible on this board**; see `VM_HOST_SETUP.md` §2.3 for the evidence and the two remaining routes.
5. **Where the models live long-term** — today `~/models` on the guest root; the
   9100 Pro is the better home and `--ple`/`--shard` explicitly allows the engram
   to live on a different drive than the weights, so the paths do not all have to
   move.

## 10. Session state at handoff (2026-12-04, ~21:40 CET)

- Build **done and verified**: `~/llama_cpp_official/worktrees/v111-cu128/build/bin/llama-server`,
  `1.1.1-dev (build 12977, commit 1579b0254)`.
- Model artefacts in `~/models/qwen4-35b-a3b/` [V]: `mmproj-BF16.gguf`
  (902,822,144 B) complete; `UD-Q4_K_XL/…-00001-of-00002.gguf` (24.72 GB) and
  `engram/Qwen4-35B-A3B-engram-Q8_0.gguf_file` (21.76 GB) still in flight —
  the HF transfer stalls repeatedly at the tail without a token; a resume loop is
  running. Suggest setting `HF_TOKEN` to lift the rate limit.
  **Deliberate**: shard 2 (`…-00002-of-00002.gguf`, the bundled IQ4_NL table) is
  *not* downloaded — the Q8_0 table is loaded through `--ple` instead.
- Nothing was pinned, no service restarted, no registry entry written, no file
  under `config/` touched.
- The production backend stays on `b11790-tq4` and is untouched.

## 11. Verification commands used (repeatable)

Host/VM checks in full: `VM_HOST_SETUP.md` §6.

```bash
# model budget straight from the GGUF header (no download of the body)
python3 /tmp/ggufprobe/parse_gguf.py            # minimal reader; totals in §1

# upstream facts
curl -s https://api.github.com/repos/ggml-org/llama.cpp/releases/latest
grep -n '"--ple"\|lazy-mode\|moe-cache-mib\|spec-type' common/arg.cpp   # at tag v1.1.1
grep -n 'use_mmap\s*=' src/llama-model-loader.cpp

# this host
lscpu | grep -E "Socket|Core|Thread|NUMA"
sudo dmidecode -t 0 -t 2 -t 16 -t 17 ; cat /sys/devices/system/edac/mc/mc*/dimm*/dimm_label
sudo lspci -tv ; sudo lspci -vv | grep -E "LnkCap|LnkSta"
sudo virsh dumpxml <vm> | grep -E "<vcpu|<topology|<numa|<disk|driver name"
sudo dmidecode -t slot
```

Cross-repo: the model-registry side of this work (Q8KV/turbo4 mismatch, `load_mode`
key) is filed as a dated finding in `caretaker-llamacpp/docs/HANDOFF.md`.