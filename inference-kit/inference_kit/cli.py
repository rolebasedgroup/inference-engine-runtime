"""inferenceKit launcher.

Pipeline::

    argv[1:] -> detect engine -> registry decides -> features produce deltas
             -> merge / conflicts -> Feature Summary -> execvpe

Three rules that must never be broken:

1. ``os.execvpe`` replaces this process — never fork a subprocess. Inside a
   container that keeps signal forwarding and zombie reaping free.
2. If the command is unrecognized, exec it through *unchanged*. inferenceKit
   must stay an optional layer, never a required step that can fail startup.
3. inferenceKit accepts no flags of its own. ``argv[1:]`` is the engine
   command verbatim; all configuration comes from ``IK_*`` env vars.
"""

from __future__ import annotations

import os
import shlex
import sys
import textwrap
from collections.abc import Mapping

from inference_kit import engines, feature_loader, registry
from inference_kit import features as _features  # noqa: F401  (registers features)
from inference_kit.registry import ConfigError, Plan

USAGE = """\
usage: inferencekit <engine command...>

inferenceKit takes no flags of its own; everything after the program name is
the engine command, passed through verbatim. Configure via IK_* env vars:

  IK_ALL=<0-3>        enable every feature at or below this risk level
  IK_<FEATURE>=0|1    force one feature off or on, ignoring IK_ALL
  IK_DRY_RUN=1        print the Feature Summary and exit without exec'ing
  IK_WRAPPED=1        set automatically on the exec'd engine — features only
                      apply in processes launched by inferencekit

features:
  python_pipe_size (level 1)  enlarge multiprocessing spawn pipes to 64 KB (works
    around vendor kernels defaulting to 8 KB); in-process via sglang.srt.plugins.
    IK_PYTHON_PIPE_SIZE_BYTES=<bytes>  explicit capacity (131072, 64k, 1m);
                                       default 65536; inert unless the feature is on
  access_log_filter (level 1)  keep listed endpoints out of the HTTP access log.
    IK_ACCESS_LOG_FILTER_ENDPOINTS=/health,/metrics  comma-separated paths; no
    default, so an unset list filters nothing. Entries must start with '/' (the
    rest are dropped with a warning), and glob characters match literally. A
    sglang '/' entry silences every access log. sglang >= 0.5.8 injects
    --uvicorn-access-log-exclude-prefixes (prefix match, so /health also covers
    /health_generate); vLLM >= 0.16.0 injects
    --disable-access-log-for-endpoints (exact path match). SKIPPED, never
    injected: an old, undetectable or boundary-pre-release version; a flag the
    user already passed; a vLLM logging config file (--log-config-file or
    VLLM_LOGGING_CONFIG_PATH), which vLLM prefers over the injected flag.
  numa_affinity (level 2)   pin engine workers to their GPU's NUMA node.
    vLLM >= 0.19.2: injects --numa-bind (numactl + multi-node required);
    sglang: nothing injected, the Summary explains what the engine already
    does (auto-binds since 0.5.10)

external feature plugins:
  IK_FEATURE_DIR=<dir[:dir...]>  load extra features from feature-plugin
                                directories (absolute paths, ':'-separated).
                                Every top-level *.py file or package registers
                                features via inference_kit.registry.register,
                                the same model as the built-ins above; plugin
                                code runs in the launcher and in every engine
                                process.

examples:
  inferencekit sglang serve --model-path Qwen/Qwen3-8B --tp 8
  inferencekit vllm serve Qwen/Qwen3-8B
"""

_TRUE = frozenset({"1", "true", "yes", "on"})


def _flag(env: Mapping[str, str], name: str) -> bool:
    return env.get(name, "").strip().lower() in _TRUE


def _wrap(prefix: str, text: str, width: int) -> list[str]:
    """Wrap ``text`` under ``prefix``, continuation lines aligned beneath it.

    Injected argv is shown as one shell-quoted line rather than one token per
    line: the point is to let the reader compare it against what they will see
    in ``ps``, and a token list does not read like a command.
    """
    body = textwrap.wrap(
        text,
        width=max(width - len(prefix), 20),
        # Break only at spaces: a flag split across lines (say
        # ``--remote-instance-weight-loader-`` / ``backend``) is exactly what
        # makes a summary unreadable.
        break_on_hyphens=False,
        break_long_words=False,
    ) or [""]
    pad = " " * len(prefix)
    return [prefix + body[0]] + [pad + line for line in body[1:]]


def _render_feature_plugins(report: feature_loader.LoadReport, width: int) -> list[str]:
    """The FEATURE PLUGINS section: what each directory contributed, and every failure."""
    lines = ["FEATURE PLUGINS"]
    for directory in report.dirs:
        plugins = [p for p in report.loaded if os.path.dirname(p.path) == directory]
        names = ", ".join(sorted(n for p in plugins for n in p.features))
        head = f"{directory}: {len(plugins)} loaded"
        if names:
            head += f" ({names})"
        lines.extend(_wrap("  ", head, width))
    for failure in report.failures:
        lines.extend(_wrap("  ", f"failed: {failure.path}: {failure.error}", width))
    return lines


def render_summary(plan: Plan, feature_report: feature_loader.LoadReport | None = None) -> str:
    """The Feature Summary.

    Two things it must always do: show every injected value, because after exec
    the command in ``ps`` no longer matches what the user typed and this is the
    only explanation; and give a reason for every skip, because a silent skip is
    indistinguishable from an optimization that did not help.
    """
    width = 78
    lines = [
        " inferenceKit Feature Summary ".center(width, "="),
        (
            f"engine: {plan.engine or 'unrecognized (passing through untouched)'}"
            f"   IK_ALL={plan.level}"
        ),
        "-" * width,
    ]

    enabled = [d for d in plan.decisions if d.enabled]
    skipped = [d for d in plan.decisions if not d.enabled]

    provenance = feature_report.provenance if feature_report is not None else {}

    lines.append("ENABLED")
    if enabled:
        for decision in enabled:
            name = decision.feature.name
            if name in provenance:
                name += f" (feature plugin: {os.path.basename(provenance[name])})"
            # Pad to the name column, but never below two spaces: an
            # annotated plugin name overruns the column and must not
            # glue itself to level=.
            detail = f"  {name}{' ' * max(22 - len(name), 2)}level={decision.feature.level}"
            injection = decision.injection
            if injection is not None and injection.note:
                detail += f"  {injection.note}"
            lines.append(detail)
            if injection is not None:
                if injection.argv:
                    lines.extend(_wrap("    + argv: ", shlex.join(injection.argv), width))
                for key in sorted(injection.env):
                    lines.extend(_wrap("    + env:  ", f"{key}={injection.env[key]}", width))
    else:
        lines.append("  <none>")

    lines.append("SKIPPED")
    if skipped:
        for decision in skipped:
            lines.append(f"  {decision.feature.name:<22}{decision.reason}")
    else:
        lines.append("  <none>")

    if plan.warnings:
        lines.append("WARNINGS")
        for warning in plan.warnings:
            lines.append(f"  {warning}")

    if feature_report is not None and feature_report.dirs:
        lines.extend(_render_feature_plugins(feature_report, width))

    lines.append("=" * width)
    return "\n".join(lines) + "\n"


def main() -> None:
    argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help"):
        sys.stderr.write(USAGE)
        raise SystemExit(0 if argv else 2)

    env = os.environ
    engine = engines.detect(argv)

    # External feature plugins load only for a recognized engine: an
    # unrecognized command is passed through untouched and must not run
    # plugin code.
    feature_report = feature_loader.load(env) if engine is not None else None

    try:
        plan = registry.plan(registry.registered(), engine, argv, env)
    except ConfigError as exc:
        # The one case where we refuse to start: continuing would silently take
        # the wrong path. IK_ALL=0 disables every feature and so every precheck.
        sys.stderr.write(f"[inferencekit] refusing to start: {exc}\n")
        raise SystemExit(78)  # EX_CONFIG

    dry_run = _flag(env, "IK_DRY_RUN")
    feature_plugins_active = feature_report is not None and feature_report.dirs
    if dry_run or not plan.is_noop or plan.warnings or feature_plugins_active:
        sys.stderr.write(render_summary(plan, feature_report))

    final_argv = list(argv) + list(plan.argv_extra)
    final_env = dict(env)
    final_env.update(plan.env)
    if engine is not None:
        # Runtime state, not user config: the launcher stamps the marker so
        # in-process features (engine plugin path) can tell a wrapped launch
        # from a stray env var. Never set on an unrecognized command — that
        # path stays byte-identical to running without inference-kit.
        final_env[registry.WRAPPED] = "1"

    if dry_run:
        sys.stderr.write("[inferencekit] IK_DRY_RUN=1, not exec'ing. Would run:\n")
        sys.stderr.write("  " + shlex.join(final_argv) + "\n")
        raise SystemExit(0)

    try:
        os.execvpe(final_argv[0], final_argv, final_env)
    except OSError as exc:
        sys.stderr.write(f"[inferencekit] failed to exec {final_argv[0]!r}: {exc}\n")
        raise SystemExit(127) from exc


if __name__ == "__main__":
    main()
