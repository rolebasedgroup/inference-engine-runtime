---
name: inference-kit-integrate
description: Convert a tuning that has already been validated in a specific scenario (env vars, launch flags, monkey-patches, system knobs) for an inference engine into an inference-kit feature or engine plugin, and produce integration instructions. Covers both the sglang and vllm engines and both the wrapper and library usage modes. Use this skill whenever the user mentions inference-kit, inferencekit, IK_* switches, IK_EXTENSION_DIR, feature plugins, sglang.srt.plugins, vllm.general_plugins, or wants to productize a startup/runtime tuning, "turn it into a feature", "integrate it into inference-kit", or "add a plugin to an engine" — even when they do not name inference-kit explicitly.
---

# inference-kit Tuning Integration

inference-kit is an **optional optimization layer** for LLM inference engines (SGLang / vLLM): an exec wrapper injects env/argv deltas before launch, and an in-process plugin installs patches inside the engine process. Its value is not any single tuning but pulling scattered tunings into one enablement chain (the gate chain), one merge rule (the user's explicit value wins), and one self-proof mechanism (the Feature Summary).

The job of this skill: take a tuning that has been proven effective in some scenario, convert it into one or a group of implementations that honor the inference-kit contract, and produce integration instructions.

## Why the contract matters more than the implementation

The dominant failure mode for this class of optimization is **silent failure** — it presents as "still slow" or "wrong results" and is very hard to attribute. The framework therefore enforces three rules, and every converted implementation must inherit them:

1. **Nothing is silent.** Every skip records a reason in the Summary; every injection is visible line by line.
2. **The user's explicit value wins.** Never overwrite an env var the user already set or a flag they already passed; record a warning or skip instead. Presets are defaults, not fences.
3. **Never become a startup failure point.** Unrecognized commands pass through untouched; a crashing feature must not take the engine down; `IK_ALL=0` is a byte-for-byte equivalent escape hatch.

## Workflow

### Step 1: Understand how the tuning takes effect

Confirm four things with the user (or extract them from the description/code). All four matter:

- **Mechanism**: what exactly does the tuning change? An env value / an engine flag / an in-process patch / a system call?
- **Timing**: when must it take effect? Before the interpreter starts (env read once at import time) → only the exec channel can do it; before an in-process object is constructed → the in-process channel.
- **Engine and version**: on which engine and version was it validated? Is the mechanism specific to that version or universal?
- **Cost and risk**: zero behavior change? Requires environment understanding (misconfiguration can hurt)? Carries a runtime performance cost?

Do not guess when the mechanism is unclear — ask. A wrong timing judgment is the most common source of rework.

### Step 2: Choose the channel and the home

**Channel decision** (full contract in `references/core-model.md`):

| Tuning shape | Channel | Registration shape |
|---|---|---|
| Expressible as env / argv | exec channel | `plan(ctx) -> Injection` |
| Must monkey-patch an in-process engine/stdlib object | in-process channel | `apply(ctx) -> ApplyResult` |
| Needs the engine's official hook framework (e.g. SGLang HookRegistry) | engine plugin layer | see `references/sglang.md` / `references/vllm.md` |

A feature declares **at least one** of plan / apply (both when one switch must inject launch flags and hook the running engine). When the same tuning works differently on the two engines (common — the inversion-of-control direction differs), dispatch on `ctx.engine` inside one feature's plan; do not split it into two features.

**Home decision**:

| Situation | Home |
|---|---|
| Requires importing the engine itself to implement | **Not inference-kit** — belongs to the engine side. inference-kit never imports the engine; that is an architectural guarantee, not a convention |
| Generic, belongs in the main repo | `inference_kit/features/<name>.py` (built-in feature) |
| Scenario-specific, must not enter the main repo | External extension directory loaded via `IK_EXTENSION_DIR` (contract in `references/core-model.md` §External plugins) |
| Must alter in-process engine behavior through the engine's official plugin entry | Extend `inference_kit/plugins/<engine>.py` (read the engine reference first) |

Note: adding a built-in feature requires one documentation line in `cli.USAGE` — `tests/test_cli.py` enforces that every registered feature appears there. That is a documentation touch, not a framework change. The external-plugin route needs zero tracked-file changes.

**Level (risk axis) decision**:

- IK1: equivalent optimization, zero behavior change (e.g. restoring an upstream default, or a semantics-preserving patch of generic stdlib behavior like python_pipe_size)
- IK2: requires environment understanding (depends on an external service, resource binding) **or carries compatibility risk — including any monkey-patch of engine-internal objects/functions**, because engine internals are not a stable API
- IK3: structural / compatibility risk — replacing engine components, changing numeric behavior, or patches verified against a single release whose seam is not confirmed
- Tunings with a runtime performance cost (e.g. trimming CUDA graph capture): set level by risk and record `cost="runtime"`. The risk axis and the cost axis are orthogonal — do not file a low-risk high-cost tuning under IK1 and let users believe it is the safest option.

### Step 3: Implement

Read the matching reference before writing code:

- Programming model, gate chain, merge rules, test conventions → `references/core-model.md` (**required**)
- SGLang mechanics, version constraints, injection surface → `references/sglang.md`
- vLLM mechanics, version pinning, plugin whitelist → `references/vllm.md`

Implementation discipline (every built-in feature follows it; see `inference_kit/features/*.py`):

- **Import-time registration, no top-level side effects**: the module body only calls `registry.register(...)` — no printing, no patching, no threads.
- **The name is the switch**: `name="my_cache"` → `IK_MY_CACHE=0/1`. Configuration values go in `IK_<NAME>_<PARAM>`; the switch itself is always a pure 0/1. Reserved names `all`/`wrapped`/`dry_run`/`extension_dir` and duplicates are refused.
- **Probe versions without importing the engine**: use `inference_kit.engines.installed_version()` (importlib.metadata). Only add a version gate when the mechanism is actually version-dependent — an unknown env var is inert and harmless, so do not invent gates the task did not need. When a gate is needed, prefer `>=` over a strict `==` pin unless only the pinned version was verified.
- **Skip with `SkipFeature` (soft, reason recorded); use `ConfigError` (hard, blocks startup) only for self-contradictory configuration.** The latter is the only justified reason to block startup, and it must satisfy "continuing would silently take the wrong path" — e.g. a central-mode deployment configured with a decentralized backend. When unsure, use SkipFeature plus a warning.
- **`plan` must be side-effect free**: no directory creation, no file writes, nothing that would make `IK_DRY_RUN=1` change anything. Any probing must be read-only.
- **In-process apply must be idempotent** (it runs once per engine process), must **never raise to say "not applicable"** (use `ApplyResult(applied=False, note=reason)`), and should probe that the mechanism works on this host before promising it.
- **In-process features may gate on env only**: `ctx.argv` is always empty on that path (a spawn child's sys.argv is multiprocessing bootstrap noise).

### Step 4: Verify

Repo tests use unittest (`uv run --with pytest pytest tests/ -q` or `python3 -m unittest discover`); lint with ruff. Write tests for the new feature covering at least:

1. Default-off (no IK_* → zero behavior change)
2. Every gate-chain branch (forced switch, unsupported engine, level too low)
3. User-explicit-value precedence (no overwrite when env is set / flag is passed)
4. Skip/failure paths carry a reason
5. In-process extras: idempotent install, a crash does not kill the engine, return-value / error semantics preserved

End-to-end self-proof: `IK_DRY_RUN=1 inferencekit <engine command>` prints the Summary without exec'ing — check every injection and every skip reason. When real-engine validation (GPU startup) is beyond local capability, tell the user that step is still pending; do not claim it is verified.

### Step 5: Produce integration instructions

After implementation, document both usage modes (full commands and env tables live in `references/wrapper.md` for the process wrapper and `references/library.md` for library / in-process).

```markdown
## <feature name> integration notes
- Channel / level / switch: plan|apply, level=N, IK_<NAME>=0|1
- Configuration: IK_<NAME>_<PARAM>=... (meaning, default)
- Enable (wrapper): IK_ALL=N inferencekit <engine command>
- Enable (external plugin): IK_EXTENSION_DIR=<dir> plus the wrapper command
- Self-proof: what the Summary should show; in-process, the [inference-kit] lines
- Escape hatch: IK_<NAME>=0 or IK_ALL=0
- Verified / unverified: local tests, dry-run, real engine startup — state each
```

## Boundaries

- Runtime concerns (LoRA hot-loading, metrics, router registration) → Patio, not inference-kit.
- Pod-admission-time work (securityContext capabilities, pre-scheduling annotations) → a separate admission webhook; exec physically cannot do it.
- Do not add abstractions for "maybe later": one tuning, one feature. The framework code (registry/cli/runtime) needs no changes for a new feature — except the documentation line in `cli.USAGE` that an existing test requires. That is the framework's proof of maturity.