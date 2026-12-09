# Qwen4 GGUF/CUDA: Loop T=2 with MTP on — one data point for upstream issue #8296

**Status:** data point, not a report of its own. The question this document was first written to ask
is already upstream: [Niko1221/Strata#8296](https://github.com/Niko1221/Strata/issues/8296), section
*"The second half: `loop_drops_mtp`"*. The same holds for the silent stripping of MTP flags from a
run config's `args`: [Niko1221/Strata#7970](https://github.com/Niko1221/Strata/issues/7970). A new
issue would be a duplicate of both.

**Why the document exists anyway:** #8296 asks for the CUDA cell — *"a global flip would want the
CUDA/Metal cells run too"* — and the CUDA data point already there is for the **Titus** adapter.
What follows is the **official dual-coda** `Qwen4-35B-A3B-Loop.safetensors` on GGUF/CUDA.

**Status of this file:** local evidence, not filed. Posting it as a comment on #8296 needs the
operator's word.

**Hardware:** 2× Xeon E5-2697A v4, 100 GiB RAM, RTX 3060 12 GiB (CUDA0) + RTX 5060 Ti 16 GiB (CUDA1)

## 1. The question

`strata_control/qwen4_family.py:391` states:

```python
def loop_drops_mtp(build, backend=None, loop=None) -> bool:
    """Does the Loop stand in for the draft layer?  Yes on the GGUF build (CUDA, Metal: Q4-LOOP
    has not run the MTP drafter together with --loop-adapter on the `strata` engine) and on a
    .strata tier on the standalone strata-q4-lite (the engine turns it off with the Loop); NOT on
    a .strata tier on a Mac (measured: MTP works there with the Loop)."""
```

`serve/qwen4_kind.py` acts on it: when the Loop is on, `--mtp`, `--spec` and `--spec-min-p` are
stripped and the plain `--spec 2` is restored, with the note *"The draft layer is off while Loop
(2 steps) is on."*

The stated reason is **"has not run … yet"**, and the same docstring records the combination
**measured working** on a `.strata` tier on a Mac. The GGUF-build gate therefore reads as a
precautionary default rather than a demonstrated limitation.

## 2. What was tested

The gate was bypassed at one point only, by patching the module attribute in a wrapper process —
no vendor file was modified:

```python
from strata_control import qwen4_family as qf
qf.loop_drops_mtp = lambda *a, **k: False
# then strata_cli.cli.main(["serve", "--profile", <profile>, ...])
```

This drives the real `serve.server.engine_args()`, so the resulting argv is what the product would
have built with the gate open. The engine was started on a spare port (11462) at 16 384 context,
one slot, while the production engine was left untouched on its own port.

## 3. The argv the engine received (37 arguments)

```
--pack packs/qwen4-35b-a3b-ud-q4_k_xl
--native models/qwen4-35b-a3b/trunk40.gguf
--native-dense-gguf models/qwen4-35b-a3b/trunk40.gguf
--ple-gguf models/qwen4-35b-a3b/Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf
--expert-profile models/qwen4-35b-a3b/expert-profile-40x256.bin
--expert-cache auto --prefill 4096 --vram-reserve-mib 512 --kv int8 --vision
--mtp models/qwen4-35b-a3b/mtp-rt --spec 3 --spec-min-p 0.5
--max-context 16384 --kv-resident 16384 --layer-split auto
--loop-adapter models/qwen4-35b-a3b/Qwen4-35B-A3B-Loop.safetensors --loop-passes 2 --loop-coda universal
```

Both the MTP drafter and the Loop adapter are present at the same time.

## 4. Result: it starts, and it drafts

Startup in ~50 s, layer split across 2 GPUs, VRAM 9 097 MiB (CUDA0) + 15 161 MiB (CUDA1) =
24 258 MiB, no error in the engine log, and the MTP verify machinery active beside the Loop
(`strata verify: capturing the 2-token window`).

Verbatim `strata serve` lines, same prompt for both requests:

```
prompt 40 tokens = 0 reused + 40 read in 774 ms (51.7 tok/s), 120 generated in 1778 ms (67.5 tok/s), drafts accepted 72 of 87, 1 checkpoints
prompt 41 tokens = 0 reused + 41 read in 499 ms (82.1 tok/s), 37 generated in 345 ms (107.2 tok/s), drafts accepted 22 of 24, 1 checkpoints
suffix drafts: 4 windows, 7 of 14 drafts accepted
```

- thinking **on** (Loop, 2 passes) — **67,5 tok/s**, drafts **72 of 87** (83 % acceptance)
- thinking **off** (single-pass) — **107,2 tok/s**, drafts **22 of 24** (92 % acceptance)

Answers were correct in both cases (a small arithmetic prompt with 82 reasoning tokens in the
thinking case).

## 5. A second observation, possibly worth documenting either way

The supervisor announces at start:

```
[strata] loop_direct_t1: non-thinking requests (enable_thinking=false) run stock single-pass
         (loop_passes=1) unless overridden
```

So the Loop cost is paid **only when a request actually loops**. That makes a Loop profile cheaper
in practice than its worst case suggests, and it is a property worth stating in the docs next to
`loop_drops_mtp`.

## 5b. Two corrections found while reading the source again

**`loop_ready` and `loop_drops_mtp` are different questions, and only the second one costs the drafter.**

```python
LOOP_READY = {("strata","cuda"): True, ("strata","hip"): True, ("strata","metal"): True,
              ("gguf","cuda"):   True, ("gguf","hip"):   False, ("gguf","metal"):  True}
```
`("gguf","cuda")` is therefore **True**: Loop is available on this build, and this deployment does not need any `LOOP_READY` change. `loop_drops_mtp` is a separate precaution layered on top of it, and it defers to `loop_ready`:

```python
def loop_drops_mtp(build, backend=None, loop=None) -> bool:
    return bool(loop) and loop_ready(build, backend) and (
        is_gguf_build(build) or uses_standalone_host(build, backend))
```

**`--spec 2` is restored, not lost.** The drop substitutes `GGUF_PLAIN_SPEC = ["--spec", "2"]` (`qwen4_family.py:636`), so a Loop profile that loses the drafter still carries a plain speculative setting rather than no `--spec` at all.

**The strip sites are asymmetric, and there are six of them.** Every `_without(...)` call that removes the drafter flags, with the exact flag list and whether the plain spec is substituted back:

| site | flags stripped | restores `["--spec","2"]` | note |
|---|---|---|---|
| `serve/qwen4_kind.py:208` | `--mtp --spec --spec-min-p --batch-mtp` | yes | draft layer off |
| `serve/qwen4_kind.py:216` | same four | yes | draft files missing |
| **`serve/qwen4_kind.py:224`** | **`--mtp --spec --spec-min-p`** | yes | **the Loop branch — leaves `--batch-mtp` standing** |
| `serve/qwen4_kind.py:337` | `--mtp --spec` | **no** | `.strata` tier, Loop on |
| `serve/qwen4_kind.py:341` | `--mtp --spec` | **no** | engine without a draft layer |
| `serve/qwen4_kind.py:350` | four | **no** | `.strata` tier |

Three sites restore the plain spec, three do not, and the flag lists differ between two, three and four flags. Two consequences for anyone writing the upstream flip:

1. **A flip that only changes the GGUF paths leaves three sites stripping `--spec` without substituting the plain value** — a half-converted gate, the same failure class as a field that silently does not take part.
2. **The Loop branch (224) leaves `--batch-mtp` behind while removing its precondition.** The engine documents the flag as `--batch (opt-in, needs --mtp and --spec): each slot also verifies one MTP proposal per window`. Whether this build ignores it, warns, or misbehaves is **not verified** — that would need a start with `--batch-mtp` present, which this deployment never sends. It is recorded here because the next person should check it rather than assume the flag is inert.

**Acceptance evidence for a Loop profile: use the load marker, not the VRAM.** The engine logs this line on a successful Loop load (three occurrences in this host's logs):

```
strata generate: loop adapter loaded (T=2 core=[12,28) coda=12 hooks=56 mode=dual_coda cd_omega=1.000 cd_thinking=1)
```

It names the pass count, the core range, the mode and the hook count, so it proves the adapter is loaded rather than inferred. VRAM is a weak proxy and easy to get wrong by a factor of 1024: the same figure quoted in MiB and GiB differs by ~2.4%, which is larger than the difference between a drafter-on and drafter-off start. Report memory in MiB (what `nvidia-smi` prints) as an observation, and gate on the marker plus the argv.

## 6. What this does not establish

- One prompt, 40 tokens; 120 and 37 generated tokens; 16 384 context; one slot. A feasibility
  result, not a benchmark.
- Not tested at 262 144 context, with parallel slots, or over long generations.
- The pair may still be inadvisable for reasons beyond "not run yet" (VRAM headroom, edge cases in
  the draft/verify interaction). Our run left 727–2 906 MiB free during the verify captures, which
  is not generous.

## 7. The concrete asks

1. Does the GGUF/CUDA gate in `loop_drops_mtp` reflect a known defect, or is it a precaution?
   If it is a precaution, would you accept the flag combination — and if so, under what conditions?
2. If the combination is intended to stay closed, the note could say *why* (a specific defect, a
   VRAM bound, an untested interaction), so operators do not read "has not run yet" as a promise
   that it might.
3. `--mtp DIR` is accepted by the engine but absent from `--help` (it appears only in prose:
   *"--mtp DIR is still needed for DIR/draft_vocab.bin"*). Worth listing, since a flag that is not
   documented is a flag that gets written into the wrong place.

**No vendor issue tracker was found from this host.** The distribution contains no repository,
support URL or contact address; the only URL-shaped strings are `https://github.com/` and the
placeholder `https://strata.example.com`. Filing therefore needs a channel the operator holds.