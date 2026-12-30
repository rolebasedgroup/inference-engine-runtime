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

import dataclasses
import os
import shlex
import sys
import textwrap
from collections.abc import Mapping

from inference_kit import (
    config_file,
    engine_plugins,
    engines,
    extension_loader,
    registry,
)
from inference_kit import features as _features  # noqa: F401  (registers features)
from inference_kit.registry import ConfigError, Plan

USAGE = """\
usage: inferencekit <engine command...>

inferenceKit takes no flags of its own; everything after the program name is
the engine command, passed through verbatim. Configure via IK_* env vars:

  IK_ALL=<0-3>        enable every feature at or below this risk level
  IK_<FEATURE>=0|1    force one feature off or on, ignoring IK_ALL
  IK_SCENARIO=<name>  activate a named scenario: a pool of features plus a
                      verified default level. Non-members stay off whatever
                      IK_ALL says; members run while their level is at or
                      below the effective level — your explicit IK_ALL if
                      set, else the scenario's verified level
  IK_DRY_RUN=1        print the Feature Summary and exit without exec'ing
  IK_WRAPPED=1        set automatically on the exec'd engine — features only
                      apply in processes launched by inferencekit
  IK_ENGINE=<name>    set automatically next to IK_WRAPPED: the recognized
                      engine, read by the process-start hook
  IK_ENGINE_PLUGINS_BLOCK=<names>
                      comma-separated engine plugin (entry-point) names to
                      keep the engine from loading. inference-kit observes
                      installed plugins in the Feature Summary (never
                      loading them) and rewrites the engine's own allowlist
                      (SGLANG_PLUGINS / VLLM_PLUGINS); a user-set allowlist
                      always wins
  IK_CONFIG_FILE=path explicit config file. Without it, inferencekit.toml /
                        .inferencekit.toml / pyproject.toml ([tool.inferencekit])
                        is searched from the working directory upward; the
                        first file found wins. Same keys as the env vars
                        (kebab-case: level, dry-run, extension-dir, and a
                        [features.<name>] table per feature with `enabled`
                        and that feature's own keys). Explicit env vars
                        always override the file.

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
  observability (level 2, sglang)  turn on the engine's telemetry signals and
    hook them in-process. One feature, four signals, each its own switch:
    IK_TRACE=1            --enable-trace + OTLP endpoint; in-process: request
                          root spans normalised to 'chat {model}' + gen_ai
                          attributes, trace-id ratio sampling, spans only for
                          requests carrying traceparent, a first_token event,
                          a request_end JSONL line per request and the client
                          x-request-id on the root span
    IK_FPM=1              --enable-forward-pass-metrics; in-process: publisher
                          gated to attention-CP rank 0, decode batches without
                          seq_lens_cpu skipped
    IK_KV_EVENTS=1        --kv-events-config
    IK_METRICS=1          --enable-metrics (the only signal on by default)
    Unset signals default to off except IK_METRICS. A flag the user already
    passed is kept (that signal's flags are not injected). Each signal's
    packages are probed before injection; a missing one skips that signal
    only, with the pip install command in the Summary.
    IK_TRACE_OTLP_ENDPOINT=<url>  collector for --otlp-traces-endpoint; falls
                          back to OTEL_EXPORTER_OTLP_ENDPOINT; trace is skipped
                          when neither is set
    IK_TRACE_LEVEL=2             SGLANG_TRACE_LEVEL
    IK_TRACE_ASYNC=1             inject SGLANG_TRACE_ASYNC=1 (async exporter)
    IK_TRACE_SAMPLER_ARG=0.1     root span sampling ratio in [0, 1]
    IK_TRACE_REQUIRE_HEADER_KEEP_INTERNAL=1  keep native tracing for
                          engine-internal contexts (mooncake, hicache) when
                          gating headerless requests
    IK_FASTAPI_TELEMETRY=off|header  FastAPI native HTTP telemetry when trace
                          is on: off (default) disables it for every request;
                          header keeps it for requests carrying traceparent
    IK_FPM_IPC_NAME=ipc:///var/run/sglang-fpm/fpm  FPM IPC base name
    IK_KV_EVENTS_CONFIG=<json>   --kv-events-config value (JSON object)

extensions:
  IK_EXTENSION_DIR=<dir[:dir...]>  load extensions from directories (absolute
                                   paths, ':'-separated). Every top-level *.py
                                   file or package contributes to the registry
                                   via inference_kit.registry.register and/or
                                   define_scenario — the same model as the
                                   built-ins above; extension code runs in the
                                   launcher and in every engine process.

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
        # Break at spaces, never at hyphens: a flag split across lines (say
        # ``--remote-instance-weight-loader-`` / ``backend``) is exactly what
        # makes a summary unreadable. A token longer than the whole line is
        # still hard-broken: the 78-column invariant is absolute — a
        # 200-character blob must not blow out the summary either.
        break_on_hyphens=False,
        break_long_words=True,
    ) or [""]
    pad = " " * len(prefix)
    return [prefix + body[0]] + [pad + line for line in body[1:]]


def _row(name: str, detail: str, width: int, indent: str = "  ") -> list[str]:
    """One Summary row: fixed name column, detail beside it or folded under.

    A name that overruns the column (annotation included) takes the whole
    first line and the detail moves to a continuation line at the injection
    indent — a row must never glue the name and the detail together.
    """
    fold = f"{indent}    "
    if len(name) > 24:
        lines = [f"{indent}{name}"]
        lines.extend(_wrap(fold, detail, width) if detail else [])
        return lines
    head = f"{indent}{name:<26}"
    if not detail:
        return [head.rstrip()]
    if len(head) + len(detail) <= width:
        return [head + detail]
    return [head.rstrip()] + _wrap(fold, detail, width)


def _render_extensions(report: extension_loader.ExtensionReport, width: int) -> list[str]:
    """The EXTENSIONS section: what each directory contributed, and every failure."""
    lines = ["EXTENSIONS"]
    for directory in report.dirs:
        extensions = [p for p in report.loaded if os.path.dirname(p.path) == directory]
        names = ", ".join(sorted(n for p in extensions for n in p.features))
        head = f"{directory}: {len(extensions)} loaded"
        if names:
            head += f" ({names})"
        lines.extend(_wrap("  ", head, width))
    for failure in report.failures:
        lines.extend(_wrap("  ", f"failed: {failure.path}: {failure.error}", width))
    return lines


def _render_engine_plugins(report: engine_plugins.GateReport, width: int) -> list[str]:
    """The ENGINE PLUGINS section: installed / blocked / injected allowlist /
    blocked-but-unreachable / warnings — restructured per spec §3.3."""
    lines = ["ENGINE PLUGINS".ljust(33) + "observed only; never loaded by inference-kit"]
    lines.append("  installed:")
    if report.entries:
        for entry in report.entries:
            detail = f"{entry.group:<24}"
            if entry.dist:
                detail += f"{entry.dist}"
            if not entry.blockable:
                detail += "  [not blockable]"
            lines.extend(_row(entry.name, detail.strip(), width, indent="    "))
    else:
        lines.append("    <none>")
    if report.blocked:
        lines.append("  blocked:")
        for request in report.blocked:
            lines.extend(_row(request.name, f"by {request.source}", width, indent="    "))
    if report.inject:
        lines.append("  injected allowlist:")
        for key in sorted(report.inject):
            lines.extend(_wrap("      ", f"{key}={report.inject[key]}", width))
    if report.unreachable:
        lines.append("  blocked but unreachable:")
        for request, reason in report.unreachable:
            lines.extend(_row(request.name, reason, width, indent="    "))
    if report.warnings:
        lines.append("  warnings:")
        for warning in report.warnings:
            lines.extend(_wrap("      ", warning, width))
    return lines


def _level_note(plan: Plan) -> str:
    """The level line's provenance sentence — a full sentence, not a
    parenthetical code (spec §3.3): 'from the scenario (IK_ALL was not
    set)' / 'from IK_ALL (overrides the scenario's 1)' / 'from the config
    file'. Empty when the level is a pure default — nothing to say."""
    if plan.level_source == "scenario":
        return f"{plan.level}, from the scenario (IK_ALL was not set)"
    if not plan.level_source:
        return ""
    label = "from IK_ALL" if plan.level_source == "ik_all" else "from the config file"
    if plan.scenario_dial is not None and plan.scenario_dial != plan.level:
        return f"{plan.level}, {label} (overrides the scenario's {plan.scenario_dial})"
    return f"{plan.level}, {label}"


def render_summary(
    plan: Plan,
    extension_report: extension_loader.ExtensionReport | None = None,
    report: engine_plugins.GateReport | None = None,
) -> str:
    """The Feature Summary.

    Two things it must always do: show every injected value, because after exec
    the command in ``ps`` no longer matches what the user typed and this is the
    only explanation; and give a reason for every skip, because a silent skip is
    indistinguishable from an optimization that did not help.
    """
    width = 78
    lines = [
        " inferenceKit Feature Summary ".center(width, "="),
        f"engine:   {plan.engine or 'unrecognized (passing through untouched)'}",
    ]
    if plan.scenario is not None:
        lines.append(f"scenario: {plan.scenario}")
    note = _level_note(plan)
    if note:
        lines.append(f"level:    {note}")
    lines.append("-" * width)

    enabled = [d for d in plan.decisions if d.enabled]
    skipped = [d for d in plan.decisions if not d.enabled]

    provenance = extension_report.provenance if extension_report is not None else {}

    lines.append(f"ENABLED ({len(enabled)})")
    if enabled:
        for decision in enabled:
            name = decision.feature.name
            if name in provenance:
                name += f" (extension: {os.path.basename(provenance[name])})"
            detail = f"level={decision.feature.level}"
            injection = decision.injection
            if injection is not None and injection.note:
                detail += f"  {injection.note}"
            lines.extend(_row(name, detail, width))
            if injection is not None:
                if injection.argv:
                    lines.extend(_wrap("      + argv: ", shlex.join(injection.argv), width))
                for key in sorted(injection.env):
                    lines.extend(
                        _wrap(
                            "      + env:  ",
                            f"{key}={injection.env[key]}",
                            width,
                        )
                    )
    else:
        lines.append("  <none>")

    lines.append(f"SKIPPED ({len(skipped)})")
    if skipped:
        for decision in skipped:
            lines.extend(_row(decision.feature.name, decision.reason, width))
    else:
        lines.append("  <none>")

    if report is not None and not report.is_quiet:
        lines.extend(_render_engine_plugins(report, width))

    if plan.warnings:
        lines.append("WARNINGS")
        for warning in plan.warnings:
            lines.extend(_wrap("  ", warning, width))

    if extension_report is not None and extension_report.dirs:
        lines.extend(_render_extensions(extension_report, width))

    lines.append("=" * width)
    return "\n".join(lines) + "\n"


def main() -> None:
    argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help"):
        sys.stderr.write(USAGE)
        raise SystemExit(0 if argv else 2)

    engine = engines.detect(argv)
    env: Mapping[str, str] = os.environ
    config: config_file.FileConfig | None = None
    if engine is not None:
        # Rule 2: an unrecognized command is exec'd through unchanged, so
        # the config file is only consulted once the engine is ours. A hard
        # file failure here may refuse *this* start, never a pass-through.
        try:
            config = config_file.read(os.environ)
        except config_file.ConfigFileError as exc:
            sys.stderr.write(f"[inferencekit] refusing to start: {exc}\n")
            raise SystemExit(78)  # EX_CONFIG
        env = {**config_file.framework_values(config), **os.environ}

    # External extensions load only for a recognized engine: an
    # unrecognized command is passed through untouched and must not run
    # extension code.
    extension_report = extension_loader.load(env) if engine is not None else None

    if config is not None:
        # Phase two: external extensions have registered by now, so their
        # [features.<name>] sections validate like the built-ins'.
        file_env, file_warnings = config_file.feature_values(config)
        for warning in (*config.warnings, *file_warnings):
            sys.stderr.write(f"[inferencekit] config: {warning}\n")
        env = {**file_env, **env}

    try:
        plan = registry.plan(
            registry.registered(),
            engine,
            argv,
            env,
            external=(
                frozenset(extension_report.provenance)
                if extension_report is not None
                else frozenset()
            ),
        )
    except ConfigError as exc:
        # The one case where we refuse to start: continuing would silently take
        # the wrong path. With no explicit gesture (no IK_<NAME>=1, no
        # IK_SCENARIO) IK_ALL=0 disables every feature and so every precheck.
        sys.stderr.write(f"[inferencekit] refusing to start: {exc}\n")
        raise SystemExit(78)  # EX_CONFIG

    if (
        plan.level_source == "ik_all"
        and "IK_ALL" not in os.environ
        and config is not None
        and "level" in config.framework
    ):
        # The file set the dial, the user's env only carried it forward: the
        # note must name the true source (spec §3.3).
        plan = dataclasses.replace(plan, level_source="file")

    report = (
        engine_plugins.gate(
            engine,
            env,
            [d.feature for d in plan.decisions if d.enabled],
            plan.env,
        )
        if engine is not None
        else None
    )

    dry_run = _flag(env, "IK_DRY_RUN")
    extension_dirs_active = extension_report is not None and extension_report.dirs
    if (
        dry_run
        or not plan.is_noop
        or plan.warnings
        # A resolved scenario is an explicit gesture even when it enables
        # nothing: the summary header is the only evidence the name resolved.
        or plan.scenario is not None
        or extension_dirs_active
        or (report is not None and not report.is_quiet)
    ):
        sys.stderr.write(render_summary(plan, extension_report, report))

    final_argv = list(argv) + list(plan.argv_extra)
    final_env = dict(env)
    # The gating mechanism owns the engine allowlist keys: a feature trying
    # to set them was already warned inside gate(); filter the delta so the
    # mechanism's own value (report.inject) is the only one that lands.
    final_env.update(
        {key: value for key, value in plan.env.items() if key not in engine_plugins.MANAGED_KEYS}
    )
    if engine is not None:
        # Runtime state, not user config: the launcher stamps the marker so
        # in-process features (engine plugin path) can tell a wrapped launch
        # from a stray env var. Never set on an unrecognized command — that
        # path stays byte-identical to running without inference-kit.
        final_env[registry.WRAPPED] = "1"
        final_env[registry.ENGINE_VAR] = engine
        if report is not None:
            final_env.update(report.inject)
        if config is not None and config.path is not None:
            # Pin the file for the in-process half: it re-reads exactly this
            # file instead of re-discovering from a possibly different cwd,
            # so both halves can never disagree about the configuration.
            final_env[config_file.CONFIG_FILE_VAR] = config.path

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
