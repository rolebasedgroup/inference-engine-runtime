# SGLang-side integration

Source anchors: `inference_kit/plugins/sglang.py`, `inference_kit/features/access_log_filter.py`, `numa_affinity.py`, `python_pipe_size.py`.

## How the two channels look on SGLang

**Exec channel (plan)**: the launcher appends argv/env to a `sglang serve` / `python -m sglang.launch_server` command, then execs. access_log_filter injects one flag, with one token per path (`nargs="*"`):

```
--uvicorn-access-log-exclude-prefixes /health /metrics
```

Matching is by prefix, so `/health` also covers `/health_generate`. What can go into argv goes into argv (visible in `ps`); the rest goes into env.

**In-process channel (apply)**: entry-point group `sglang.srt.plugins` → `inference_kit.plugins.sglang:register`. Once the wheel is installed, SGLang discovers it and calls register() in **every process**: the launcher process before `prepare_server_args` and every `proc.start()`, and each scheduler subprocess before `Scheduler` is constructed. This is currently the only engine activation channel for apply-type features.

## Version constraints (check before writing a feature)

| Mechanism | Version | Handling |
|---|---|---|
| Plugin framework (sglang.srt.plugins) | ≥ 0.5.11 | Older releases have no activation channel; an apply feature cannot take effect |
| Scheduler NUMA auto-binding | ≥ 0.5.10 (on NVIDIA platforms with no switch); `SGLANG_AUTO_NUMA_BIND` default-on since 0.5.18 | The engine already does it → the feature only contributes a Summary note, never injects (the numa_affinity reference) |
| `--uvicorn-access-log-exclude-prefixes` | ≥ 0.5.8 | Unknown version → SkipFeature; never pass a flag the engine may not understand |

Always probe versions with `inference_kit.engines.installed_version("sglang")` (importlib.metadata, no engine import), then parse with `inference_kit.version.parse_version`: prereleases (`0.5.18rc1`) count as carrying that cycle's features. A new feature that **injects a flag** on the strength of that comparison should also gate the boundary cycle on `inference_kit.version.is_final_release` — an rc/dev build of the release that added the flag may predate the merge, and an unknown argparse flag aborts engine startup (the access_log_filter reference). `numa_affinity`'s vLLM `--numa-bind` branch predates that rule and still injects on the permissive reading; do not copy it as the default.

## Engine-side discipline

- **User-explicit-value precedence** also covers the engine's own switches: if the user set `SGLANG_AUTO_NUMA_BIND=0`, the feature must not re-enable the engine mechanism.
- `SGLANG_PLUGINS` is SGLang's own plugin whitelist: users can scope inference-kit out without touching IK_* configuration. If the user already has a whitelist, the integration notes should say "add to it", not "replace it".
- apply runs once per engine process (including processes that spawn no workers) → **must be idempotent**; probe before patching (see python_pipe_size's `_probe`: prove F_SETPIPE_SZ works on this host before promising it).
- In-process load failures stay silent (the launcher Summary already reported them on the same stderr; a scheduler × N process tree must not repeat one line per process).
- A plugin module **never imports the engine that loads it** (the `plugins/__init__.py` convention); when an engine object is needed, import lazily inside apply and return `ApplyResult(applied=False, note=...)` on failure.

## Checklist for a new apply feature

1. `inference_kit/features/<name>.py`: `apply(ctx)` + `registry.register(name, level=..., engines=(SGLANG,), apply=apply)`.
2. Gate on `ctx.env` only (argv is always empty); config values use `IK_<NAME>_<PARAM>`.
3. An idempotence marker (e.g. a function attribute `_ik_<name>`) prevents double wrapping; a reinstall with different parameters strips the old wrapper first (see python_pipe_size `_install`).
4. Tests mock engine modules and platform calls (Linux-only calls like fcntl get a module seam).
5. Activation-chain verification: `IK_ALL=N inferencekit sglang serve ...` → the launcher Summary records "applied in-process by the engine plugin" → the engine process stderr shows `[inference-kit] <name>: applied — ...`. Without IK_WRAPPED (engine started directly, bypassing the wrapper) nothing may take effect.