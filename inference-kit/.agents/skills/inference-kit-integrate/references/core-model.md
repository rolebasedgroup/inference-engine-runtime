# Core programming model (registry / gate chain / merging / external plugins)

Source anchors: `inference_kit/registry.py`, `inference_kit/runtime.py`, `inference_kit/feature_loader.py`. If this document and the source disagree, the source wins.

## Table of contents

1. [Registration API](#registration-api)
2. [Context / Injection / ApplyResult](#data-shapes)
3. [Gate chain and switch semantics](#gate-chain)
4. [Merge rules](#merge-rules)
5. [Self-proof discipline](#self-proof-discipline)
6. [External feature plugins (IK_FEATURE_DIR)](#external-plugins)
7. [Test conventions](#test-conventions)

## Registration API

```python
from inference_kit import registry
from inference_kit.engines import SGLANG, VLLM   # engine constants are the strings "sglang"/"vllm"
from inference_kit.registry import Context, Injection, ApplyResult, SkipFeature, ConfigError

def plan(ctx: Context) -> Injection: ...
# or
def apply(ctx: Context) -> ApplyResult: ...

registry.register(
    "my_cache",            # name is the switch: IK_MY_CACHE; lowercase snake_case
    level=2,               # risk axis 0-3
    engines=(SGLANG,),     # non-empty; unsupported engines are gated out with a recorded reason
    plan=plan,             # exactly one of plan / apply, else ValueError
    cost="none",           # none | startup | runtime; metadata only, never part of a decision
)
```

- **Import-time registration**: the module top level only calls register, nothing else. Built-in references: `inference_kit/features/access_log_filter.py` (plan, per-engine dispatch), `numa_affinity.py` (plan, version gating), `python_pipe_size.py` (apply, probe + idempotent patch).
- Registration order is injection order. Duplicate names and reserved names (`all`/`wrapped`/`feature_dir`/`dry_run`) raise ValueError.
- The module-level `_REGISTRY` exists only for self-registration; every decision function takes features explicitly, so tests never touch global state.

## Data shapes

```python
Context(engine: str, argv: Sequence[str], env: Mapping[str, str])  # frozen, read-only
# ctx.argv_has_flag("--load-format"): whether the user already passed the flag (--x v or --x=v)
# exec path: argv is the user command verbatim; in-process path: argv is always empty → env-only gating

Injection(env={}, argv=(), note="", warnings=())
# argv is appended after the user's argv — never inserted or reordered
# note: a one-line Summary description (e.g. the resolved configuration)
# warnings: things the user should see but that do not stop the feature (correctness risk, known limitation)

ApplyResult(applied: bool, note="", warnings=())
# applied=False + note=reason means "not installed"; never use an exception to say "not applicable"
```

Exception semantics (plan channel only):

| Exception | Meaning | Consequence |
|---|---|---|
| `SkipFeature(msg)` | Not applicable to this launch (missing dependency, wrong version, user already specified it) | Soft skip; msg lands in the Summary's SKIPPED section |
| `ConfigError(msg)` | Self-contradictory configuration whose continuation would **silently take the wrong path** | Hard block, exit 78. The only justified startup block; never fires under `IK_ALL=0` |

## Gate chain

Decision order (`registry.decide`); every rejection records the most specific reason:

```
IK_<NAME>=0 → disabled ("disabled by IK_<NAME>=0")
engine not in engines → skip (list the supported engines)
IK_<NAME>=1 → force-enable (bypasses level, not engine support or plan's own prechecks)
level <= IK_ALL → enabled
otherwise → skip ("level N > IK_ALL=M")
```

- `IK_ALL` unset defaults to **0** (fully inert; explicit opt-in required); unparseable values fall back to the default; clamped to 0-3.
- Truthy set `1/true/yes/on`, falsy `0/false/no/off` (case-insensitive); anything else counts as unset.
- **In-process extra gate: `IK_WRAPPED`.** The launcher stamps `IK_WRAPPED=1` when it execs a recognized engine; without the marker no IK_* value can enable an in-process feature — activation must trace back to an explicit wrapper invocation. It is a debuggability gate, not a security boundary (forging it by hand still works).

## Merge rules

`registry.plan` merges the deltas of every enabled feature:

- **User env wins**: if the user already set a key with a different value, nothing is injected and a warning records "kept user's KEY=...".
- **Feature conflicts**: the earlier registration wins; a warning names both sides and the outcome.
- argv is simply appended (avoiding user-specified flags is the feature's job via `ctx.argv_has_flag`).
- Unrecognized engine (`engine=None`) → inert plan; the command passes through untouched, external plugins do not load, IK_WRAPPED is not stamped.

## Self-proof discipline

- Launcher: prints the Feature Summary before exec (ENABLED with each env/argv line, SKIPPED with each reason, WARNINGS, FEATURE PLUGINS load report). `IK_DRY_RUN=1` prints without exec'ing.
- Inside the engine (`runtime.render`): at most one `[inference-kit] <name>: applied|NOT applied|skipped — ...` line per enabled feature, plus one line per warning. **With no IK_* switch set the output must be empty** — an engine ignoring inference-kit must be byte-identical to one where it was never installed. Two exceptions: a user-forced (`IK_<NAME>=1`) feature rejected by a gate must speak up; a missing IK_WRAPPED with any activation request gets one line naming the fix.
- `runtime.apply_all` never raises: a crashing feature is recorded as a not-applied outcome; the engine must survive.

## External plugins

Directories listed in `IK_FEATURE_DIR` (`os.pathsep`-separated **absolute** paths) hold top-level `*.py` files or packages (with `__init__.py`) that import-register exactly like built-ins. Both activation paths load them: the launcher (after engine detection, before any decision) and the engine process (via the sglang plugin entry, after the wrapper gate). Same programming model, same gate chain, same Summary.

- `_`/`.`-prefixed entries are skipped (helpers live there); the directory is **not** added to sys.path (a plugin named `sglang.py` cannot shadow the real package); relative imports inside packages work.
- Directories are processed in order, files sorted by name; normalized duplicates load once; loaded once per process (the engine calls its entry point more than once).
- Failures are isolated per plugin and reported line by line in the Summary's FEATURE PLUGINS section: import exceptions, **registering zero features** (a top-level entry must be a plugin, not a helper), reserved/duplicate names. Directory-level errors (relative path, missing directory) are recorded too.
- The engine process does not repeat load failures (the launcher already reported them on the same stderr).
- Trust model: plugin code runs in the launcher and in every engine process; `IK_FEATURE_DIR` is deployment configuration on par with `pip install`, not a security boundary.

## Test conventions

- unittest style (pytest-compatible): `uv run --with pytest pytest tests/ -q`; ruff for lint/format.
- Gate-logic tests call `registry.decide/plan` with features passed explicitly, never relying on the global registry; when a module-level registry/cache is involved, use that module's test seam (e.g. `feature_loader._reset()`).
- The engine is not installed in the test environment: mock `importlib.metadata.version` / `installed_version`, fabricate engine modules with `ModuleType` (see `tests/test_vllm_plugin.py`, `tests/test_numa_affinity.py`).
- Every feature's tests cover at least: default inert, each gate branch, user-value precedence, skip reasons, and (apply) idempotence plus crash survival.
- Verify the CLI layer with `IK_DRY_RUN=1` (see `tests/test_cli.py`).