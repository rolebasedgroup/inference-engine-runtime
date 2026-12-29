# Usage mode 1: process wrapper (exec launcher)

Source anchors: `inference_kit/cli.py`, `engines.py`.

## Shape

The `inferencekit` command accepts no flags of its own: `argv[1:]` is the engine command verbatim; all configuration comes from `IK_*` env vars. Pipeline:

```
engine detection → load external plugins → gates → plan deltas → merge/conflicts → Feature Summary → os.execvpe
```

Three rules that must never break: execvpe replaces the process (no fork — signal forwarding and zombie reaping stay free in a container); unrecognized commands exec untouched (an optional layer that can never become a required startup step); no flags of its own (pass-through is unambiguous, no `--` separator needed).

## Recognized launch forms

| Command | Verdict |
|---|---|
| `sglang serve ...` / `python -m sglang.launch_server ...` | sglang |
| `vllm serve ...` / `python -m vllm.entrypoints.openai.api_server ...` | vllm |
| Anything else (scripts, shell -c, unknown engines) | Passed through untouched; no plugins, no IK_WRAPPED |

## Environment variables at a glance

| env | Effect |
|---|---|
| `IK_ALL=0..3` | Enable every feature with level ≤ N; unset defaults to 0 (fully inert) |
| `IK_<FEATURE>=0/1` | Force one feature off/on (1 bypasses level, not engine support or prechecks) |
| `IK_DRY_RUN=1` | Print the Summary and the final command without exec'ing |
| `IK_FEATURE_DIR=<abs[:abs...]>` | External feature-plugin directories |
| `IK_WRAPPED=1` | Stamped automatically by the launcher; never set by users |
| `IK_<FEATURE>_<PARAM>` | Feature configuration values (switch and value stay separate) |

Built-in configuration examples: `IK_ACCESS_LOG_FILTER_ENDPOINTS` (access_log_filter), `IK_PYTHON_PIPE_SIZE_BYTES` (python_pipe_size).

## Integration

In a container or deployment, prefix the engine command with one word:

```yaml
command: ["inferencekit", "sglang", "serve", "--model-path", "...", "--tp", "8"]
env:
  - name: IK_ALL
    value: "2"
```

Or in a shell: `IK_ALL=2 inferencekit vllm serve Qwen/Qwen3-8B`. Install with `pip install .` (zero runtime dependencies; entry `inferencekit = inference_kit.cli:main`).

Kubernetes note: work that must happen at Pod admission time (securityContext capabilities, pre-scheduling NUMA annotations) is out of the wrapper's reach and belongs to a separate admission webhook; that webhook can also inject the command prefix so users never edit YAML.

## Reading the Summary (self-proof)

Printed to stderr before exec: ENABLED lists every injected argv/env line (matching what `ps` will show), SKIPPED gives every reason, WARNINGS covers kept user values, feature conflicts, and correctness reminders, and FEATURE PLUGINS reports external-directory loads and failures. **The first troubleshooting step is always reading the Summary**: for "still slow", first determine whether the feature is ENABLED or skipped, and at which gate.

`IK_ALL=0` (or no IK_* at all) is the byte-for-byte escape hatch: argv/env identical to what the user typed. ConfigError is the only case that blocks startup (exit 78), and the escape hatch disables it too.