# vLLM-side integration

Source anchors: `inference_kit/plugins/vllm.py`, `scripts/smoke_vllm_plugin.py`, `docs/VLLM_BUILD.md`, `Dockerfile`.

## How the two channels look on vLLM

**Exec channel (plan)**: append argv/env to `vllm serve` / `python -m vllm.entrypoints.openai.api_server`. access_log_filter injects one flag as a single comma-separated string (vLLM declares it as one `str`, so a second token would be read as a positional argument):

```
--disable-access-log-for-endpoints /health,/metrics
```

Matching is by exact path, so `/health` does not cover `/health_generate`. A logging config file (`--log-config-file`, defaulting to `VLLM_LOGGING_CONFIG_PATH`) takes precedence over the flag in vLLM, so either one makes the feature skip.

Another exec-injection example: `--numa-bind` (≥ 0.19.2, default off; requires the numactl binary and multiple NUMA nodes — missing either → SkipFeature with a reason; see numa_affinity).

**In-process channel (engine plugin)**: entry-point group `vllm.general_plugins` → `inferencekit` → `inference_kit.plugins.vllm:register`.

## Current state of the plugin scaffold (important)

`plugins/vllm.py` is currently an **opt-in scaffold**. Unlike the sglang plugin, it is **not yet wired into the registry gate chain**:

- Its own switch `IK_VLLM_PLUGIN=1` enables it (independent of the launcher's `IK_ALL`); by default it neither imports vLLM, patches anything, nor probes the version.
- Version pin: accepts only vLLM **0.20.2** (a `+local` build suffix is allowed); anything else raises RuntimeError. Adapt and validate before upgrading.
- The patch: wraps `BlockPool.get_new_blocks`, calls the engine implementation unchanged, and counts successful calls in `_inferencekit_allocation_calls` — it only proves the plugin ran; it changes no LRU, refcount, return value, or error. Install is idempotent (`_inferencekit_patched` marker).
- `VLLM_PLUGINS` whitelist: when unset, vLLM auto-discovers; when set, `inferencekit` must be **added**, never overriding other required plugins.

To turn a new tuning into a vLLM in-process feature, there are two paths:

1. **Follow the scaffold pattern** (dedicated switch + version pin + idempotent patch): suitable for engine-level experiments unrelated to the framework gate chain; copy the existing register() and its tests.
2. **Wire it into the registry**: make register() follow the sglang.py flow (wrapper gate → extension_loader.load → runtime.apply_all(VLLM) → render) and write the tuning as an `apply` feature. This is the framework direction, but it is a change to the plugin entry — tell the user explicitly and add tests.

## Verification layers

1. **Local contract tests** (no vLLM): mock `version` and the engine module; cover default-off-without-probing, version rejection, idempotence, and preserved return values/exceptions (`tests/test_vllm_plugin.py`).
2. **Image-build smoke**: `scripts/smoke_vllm_plugin.py` calls vLLM's official `load_general_plugins()` and validates off/on against a real BlockPool; it must print two lines `INFERENCEKIT_VLLM_SMOKE_OK {"enabled": false/true, ...}`. It only exercises CPU-side KV metadata — **it does not replace GPU serving validation**.
3. **Real GPU startup**: on an exclusive cluster, confirm ordinary inference and actual plugin loading. A passing smoke ≠ a finished feature.

## Version and injection discipline

- Probe with `installed_version("vllm")`, no engine import; unknown/old version → SkipFeature; never pass a flag the engine may not understand.
- User already wrote `--load-format` / NUMA-related flags → do not override (`ctx.argv_has_flag`).
- A dual-engine feature dispatches on `ctx.engine` inside one plan (the access_log_filter reference): symmetric pass-through with asymmetric injection is normal, not a reason to split features.