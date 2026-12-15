## 0. CORRECTION (2026-12-07, after reading caretaker's own charter)

This proposal originally framed Strata as a **consumer module beside
`comfy.py`/`tts.py`/`stt.py`**. That is wrong for caretaker as it is documented:

`caretaker/AGENTS.md:3` (since 2026-11-30, PR #26) declares **"One controller,
many engines"** and names the engines explicitly: *"llama.cpp today, with sglang,
colibri and **strata** planned as adapters (`ServerProcess`), not as separate
repositories."* `PLAN.md:28` draws the same line from the other side: Comfy, TTS
and STT are *workload-specific adapters*, not engines.

So Strata is an **engine**, and its home is the existing `ServerProcess` seam —
`SystemdServerProcess` and `DirectServerProcess` are the two current
implementations — not a fourth consumer next to Comfy.

The consumer pattern is still the right *shape* for the mechanics (readiness
probe, idle watcher, VRAM gate), but it must hang off the engine path.

# Strata × Caretaker — integration proposal

> **Status: proposal, nothing approved, no code written.** Author: the tuning
> session (nickname `Tunewright`), 2026-12-07. Raised because the operator asked
> Loopwarden to make caretaker "compatible with Strata" and pointed at this
> session for the plan. Facts below were read from primary sources (Strata's own
> repositories and docs) and from caretaker's code on this host; every claim that
> was **not** verified is marked `UNVERIFIED` rather than assumed.

## 1. What Strata is — and what it is not

Strata ([Niko1221/Strata](https://github.com/Niko1221/Strata), **MIT**, open
source) is a **separate inference engine with its own server**, not another
`llama-server` binary:

- it ships its own engine (`engine/`, and `strata-q4-lite` for the Qwen4-35B-A3B
  `.strata` packs), its own model packs, its own profile/config system, a
  desktop app and a terminal app;
- it serves an **OpenAI-compatible API** plus an Anthropic endpoint:
  `POST /v1/chat/completions`, `POST /v1/responses`, `POST /v1/messages`;
- it is started as `strata serve --profile <cfg> --host 127.0.0.1 --port <p>`
  (or `strata launch`, which resolves and downloads a pack);
- it has a built-in end-to-end probe: `strata connect <id> --check --output json`
  (sends a prompt and a tool call, reports both outcomes).

**Consequence for the design question in caretaker:** Strata belongs on the
**`ServerProcess` engine seam** (see §0), because the controller is declared as
"one controller, many engines". What does *not* fit today is the contents of
`_build_args_string` and `classify_oom`: those are llama.cpp specifics sitting in
the generic controller. Strata is configured by *profile*
(`strata serve --profile <cfg>`), not by `-m <gguf>`, so the switch needs an
engine-owned way to describe "what to launch" — that is the real refactor, and it
is worth doing **when Strata lands**, not before.

That makes the change **medium, not large**: one new module + one provider entry,
and `manager.py` keeps serving llama.cpp exactly as it does now.

## 2. The contract Strata would plug into

Caretaker's consumer pattern, as measured in the code on 2026-12-07:

| Piece | Existing example | Proposed for Strata |
| --- | --- | --- |
| module | `caretaker/tts.py` | `caretaker/strata.py` |
| endpoints | `/tts/status`, `/tts/ensure`, `/tts/release` | `/strata/status`, `/strata/ensure`, `/strata/release` |
| URL | `CARETAKER_TTS_URL` | `CARETAKER_STRATA_URL` (default `http://127.0.0.1:11460`) |
| start / stop | `CARETAKER_TTS_START_COMMAND` / `_STOP_COMMAND` | `CARETAKER_STRATA_START_COMMAND` / `_STOP_COMMAND` |
| idle | `CARETAKER_TTS_IDLE_SECONDS` | `CARETAKER_STRATA_IDLE_SECONDS` |
| VRAM gate | `_gpu_free_mb()` + `_MIN_FREE_MB` + `_STOP_LLAMA` (as in `stt.py`) | same three knobs |

Readiness probe: `GET /v1/models` on the Strata server is the cheapest
OpenAI-shaped check; `strata connect <id> --check --output json` is the richer
one and is worth using for the acceptance test, not for every poll.

## 3. Port — do not use 8081

The Strata docs and the loop fork both use `127.0.0.1:8081`. **On this host 8081
is already claimed by Open WebUI** (`PORTS.md:26`, a LAN-published Docker port,
currently listening). Proposed instead: **11460** (internal only, free, next to
our managed-backend range; `11440` llama, `11441` caretaker, `11434`/`11437`
Guardian). `PORTS.md` must be updated in the same pass as the binding, as usual.

## 4. Model formats — GGUF works, the existing registry mostly does not

- Strata reads **standard GGUF**: its providers are ISTA-DASLab (GSQ-RCO),
  **Unsloth** (`UD-Q4_K_XL`, `UD-IQ4_XS`, `UD-IQ3_XXS`), Gyro, Ornith. Our Qwen4
  quantisation family is on that list.
- It also has its own packs for Qwen4-35B-A3B: Compact 11,49 GB (12 GiB card),
  Balanced 22,64 GB (24 GiB), Ultra 28,08 GB (32 GiB).
- **But** our local layout is not one of its shapes: we hold a single
  `…-00001-of-00002.gguf` plus a separate Q8_0 engram via `--ple` and no bundled
  IQ4_NL part 2. Whether Strata accepts that directory as-is is
  `UNVERIFIED` — assume it wants its own shard set until measured.
- Therefore: **`models.local.settings.yaml` does not become a Strata registry.**
  Expect a separate, small profile list (e.g. `qwen4-compact`, `qwen4-balanced`)
  mapped to Strata profile files.

## 5. What is still unknown — measure before coding

Three facts decide whether the idle/VRAM machinery is even needed, and none is
established yet:

1. `UNVERIFIED` — does Strata hold VRAM while idle, or release it? If it holds,
   it needs the `IDLE_SECONDS` watcher like TTS/Comfy.
2. `UNVERIFIED` — can Strata and a loaded `llama-server` coexist within 28 GB, or
   must llama unload first (a `STOP_LLAMA`-style gate)? Our llama config leaves
   ~4 GB free, so coexistence looks unlikely.
3. `UNVERIFIED` — does Strata have slot/concurrency control comparable to
   `--parallel`? Not found in the docs read so far.

## 6. Phasing

| Phase | Deliverable | Touches manager.py? |
| --- | --- | --- |
| **0 — engine seam** | move llama-specifics (`_build_args_string`, `classify_oom`, binary path) behind an engine-owned adapter, so a second engine can describe its own launch; no behaviour change | **yes, by design** |
| **1 — lifecycle** | a Strata `ServerProcess` implementation spawning `strata serve --profile …`, readiness on `GET /v1/models`, idle watcher, VRAM gate, port 11460 + `PORTS.md` | via phase 0 |
| **2 — model selection** | `/strata/ensure {"profile": "qwen4-balanced"}` with a profile→config map | no |
| **3 — Guardian routing** | a `strata-local` provider (`base_url http://127.0.0.1:11460/v1`) with its models/aliases | no |

Phase 1 alone answers "caretaker is compatible with Strata" in the sense the
word is used for comfy/tts/stt. Phases 2–3 are what make it usable from clients.

**Looping is a separate, later decision**: the loop lives in a fork
(`aiordanescu/Strata`, branch `qwen4-titus-loop`) and is switchable per request
(`"loop_passes": 1` is byte-identical to stock). It changes no part of phases 1–3.

## 7. Acceptance criteria for "compatible"

- `/strata/status` reports `up`/`down` and idle time correctly.
- `/strata/ensure` returns only after `/v1/models` answers; a failed start
  reports a typed error, not a hang.
- the idle watcher stops Strata after `CARETAKER_STRATA_IDLE_SECONDS`.
- the VRAM gate refuses to start below `_MIN_FREE_MB` and honours `_STOP_LLAMA`.
- a chat completion through Guardian via the strata provider returns
  `finish_reason: stop`.
- **regression**: a llama.cpp model still loads and answers through caretaker
  exactly as before (the Qwen4 path, `ai-kvm2-local/qwen/qwen4-35b-a3b`).

## 8. Ordering against the two open deploys

Strata is **additive and touches no running path**, so it can go in parallel with
the Guardian deploy and the comfy unit cutover. The one shared resource is
`PORTS.md`; whoever edits the binding updates that file, and only once.
Sequencing preference: land the two existing deploys first (they are already
reviewed and only need execution), then Phase 1 — but Strata does not block them
and they do not block Strata.

## 9. Risks

- **Adoption risk**: Strata's own hardware validation for the loop is one RTX 5080
  (`sm_120`); `sm_86` (our 3060) is compile-only in that fork and was never run.
- **Toolchain drift**: `strata-q4-lite` documents CUDA 12.9; this host has only
  **CUDA 13.1** (`V13.1.115`) and `nvcc` is **not on PATH**. Any build recipe must
  set `PATH=/usr/local/cuda-13.1/bin:$PATH` and `-DQ4LITE_CUDA_ARCH="86;120"`.
- **Two engines, one budget**: 28 GB of VRAM cannot hold this llama.cpp config
  and Strata at once; the gate must be real, not advisory.
- **Scope creep**: the registry must not grow Strata concepts. Keep the two
  configuration worlds separate.
