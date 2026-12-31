# Usage mode 2: library / in-process

Source anchors: `inference_kit/runtime.py`, `plugins/sglang.py`, `plugins/vllm.py`, `extension_loader.py`.

## Shape

inference-kit is loaded **by the engine process itself** as a library: once the wheel is installed, the engine's official plugin discovery calls the entry point and inference-kit installs in-process patches. How the two modes divide the work:

| | wrapper (exec) | library (in-process) |
|---|---|---|
| Timing | before the interpreter starts | inside the engine process, before objects are constructed |
| Capability | env + argv deltas | monkey-patches, engine hooks |
| Activation | `IK_ALL` / `IK_<NAME>` | the same gate chain **+ the `IK_WRAPPED` gate** |
| Self-proof | Feature Summary | `[inference-kit]` stderr lines |

Both halves share one registry and one gate chain, so what the launcher Summary says and what actually happens inside the engine can never disagree.

## Activation chain and the IK_WRAPPED gate

```
inferencekit <engine command> (recognized) → exec stamps IK_WRAPPED=1
  → engine starts → entry point register()
  → wrapper gate passes → extension_loader.load(env) (the same external directories)
  → runtime.apply_all(engine) → per-feature gates → apply(ctx) → render output
```

- **Without IK_WRAPPED, no IK_* value can enable an in-process feature**: starting the engine directly (bypassing the wrapper) produces only one line — "disabled — launch via 'inferencekit ...'" — when something asked for activation. This is deliberate: activation must trace back to an explicit wrapper invocation, not a stray env var. It is a debuggability gate, not a security boundary.
- Integration docs therefore always say "launch via the wrapper"; there is no wrapper-free library enablement path. A custom host that embeds inference-kit must stamp `IK_WRAPPED=1` itself and understand that this declares "this process chain was started with wrapper semantics".
- External plugin directories are inherited through exec; the engine process imports the same directories again (cached per process, so repeated entry-point calls never re-register).

## Current channel coverage

- **SGLang**: `sglang.srt.plugins` → `plugins/sglang.py`, fully wired into the registry (wrapper gate + external plugins + apply_all + render). The primary channel for apply features.
- **vLLM**: `vllm.general_plugins` → `plugins/vllm.py`, currently an opt-in scaffold (`IK_VLLM_PLUGIN=1`, version pinned to 0.20.2, BlockPool call-counting patch) **not yet wired into the registry gate chain**. See `references/vllm.md`.

## Direct API (custom hosts / tests)

```python
from inference_kit import registry, runtime
from inference_kit import features  # noqa: F401 — importing registers the built-ins
from inference_kit.engines import SGLANG

registry.register("my_patch", level=1, engines=(SGLANG,), apply=my_apply)

report = runtime.apply_all(SGLANG, env)   # never raises; crashes become not-applied
text = runtime.render(report)             # empty string when nothing was asked for (byte-identical discipline)
```

- Context on `apply_all`: `argv` is always empty, `env` is the process environment → features gate on env only.
- `ApplyReport.wrapped` defaults to True for hand-built reports only; the real path reads IK_WRAPPED from env.
- Render discipline: at most one line per enabled feature plus one per warning; a gate-rejected non-forced feature stays silent; a forced-but-rejected feature and a request without a wrapper must speak up.

## Apply-feature implementation discipline

1. **Idempotent**: every engine process (including ones that spawn no workers) runs it; use a function/class attribute marker to prevent double wrapping, and strip the old wrapper when parameters change.
2. **Never raise to say "not applicable"**: return `ApplyResult(applied=False, note=reason)`; genuine crashes are caught by apply_all as not-applied — the engine must survive.
3. **Probe before promising**: for platform-dependent mechanisms (fcntl, /proc, numactl), first prove they work on this host (see python_pipe_size `_probe`); on failure return with the reason.
4. **Preserve engine semantics**: wrappers pass through return values and exceptions unchanged (see the vllm scaffold's BlockPool wrapping and tests).
5. **Import the engine lazily**: never at module top level; if the import inside apply fails → applied=False.
6. Fork/spawn boundaries: for global-state swaps use a lock plus refcounting, and register `os.register_at_fork` child reset (see python_pipe_size).

## Verification

- Local: mock engine modules and test apply_all/render gate behavior and output discipline (`tests/test_runtime.py`, `test_plugins_sglang.py`).
- Activation chain: start via the wrapper and confirm the Summary's "applied in-process" plus the engine stderr `[inference-kit]` line; start bypassing the wrapper and confirm nothing applies and the hint is correct.
- When real-engine (GPU) validation is unavailable, state it is unverified; do not claim completion.