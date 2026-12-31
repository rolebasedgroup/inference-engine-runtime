"""In-process half of the framework — loaded inside the engine by its plugin
entry point (``sglang.srt.plugins`` today), never by the launcher.

The enablement gates are shared with the exec half: the same ``IK_ALL`` /
``IK_<NAME>`` switches decide, so the Feature Summary the launcher printed
and what the plugin actually does inside the engine can never disagree.
One gate is ours alone: the wrapper marker (``IK_WRAPPED``, set only by the
``inferencekit`` launcher when it recognized the engine). Without it no
in-process feature applies, so activation always traces back to an explicit
wrapper invocation instead of a stray env var.

Rendering discipline: at most one ``[inference-kit]`` stderr line per enabled
feature, plus one per warning the feature recorded. Gate-disabled features
print nothing — an engine started with no ``IK_*`` switches must stay
byte-identical to one where inference-kit was never installed. The one
exception is a user-forced feature (``IK_<NAME>=1``) that a gate then
rejected: that silence would be a lie, so it gets a line. The second
exception is the wrapper gate: absent marker plus any activation request
prints exactly one line naming the fix. The third is an unknown scenario
name: exactly one fallback line per process.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from inference_kit import config_file, deps, registry
from inference_kit.registry import ApplyResult, Context, Feature


@dataclass(frozen=True)
class ApplyOutcome:
    feature: Feature
    enabled: bool
    """Passed the same gate chain the exec half uses."""
    applied: bool
    """The patch actually installed."""
    reason: str
    note: str = ""
    warnings: Sequence[str] = ()
    """Non-fatal notices the feature asked the user to see (one line each)."""
    forced: bool = False
    """The user set ``IK_<NAME>=1`` explicitly."""


@dataclass(frozen=True)
class ApplyReport:
    engine: str | None
    level: int
    scenario: str | None = None
    """Name of the active scenario preset, if IK_SCENARIO resolved."""
    scenario_warnings: Sequence[str] = ()
    """Unresolved-name and broken-scenario warnings the user must see
    in-process; the launcher's Summary already explained unregistered
    members — but a broken scenario refused by the launcher only reaches
    this path when the runtime was wired by hand, so it is shown here too."""
    wrapped: bool = True
    """Whether the wrapper marker was present — features refuse to apply
    without it. Defaults to True so hand-built reports are not gated."""
    outcomes: Sequence[ApplyOutcome] = ()


def apply_all(engine: str, env: Mapping[str, str] | None = None) -> ApplyReport:
    """Run every registered in-process feature whose gates pass.

    Never raises: a feature that crashes must not take the engine down with
    it — the failure is recorded as a not-applied outcome instead.

    The :class:`~inference_kit.registry.Context` handed to ``apply`` carries
    an empty ``argv`` on this path: the plugin runs in every engine process,
    and a spawn child's ``sys.argv`` is multiprocessing bootstrap noise, not
    the user's command. In-process features must gate on ``env`` alone.
    """
    if env is None:
        # Defensive only: the sglang plugin passes the merged env explicitly.
        # Bare calls (tests, hand-wiring) still see file config.
        env = config_file.merged(os.environ, quiet=registry.is_wrapped(os.environ))
    resolution = registry.resolve_scenario(env, engine)
    scenario = resolution.scenario
    level = registry.effective_level(env, scenario)
    # Soft (unknown name) lines print only when nothing resolved — same as
    # before. Broken lines always print: the launcher refused this launch,
    # so reaching here means the runtime was hand-wired, and silence would
    # hide a configuration the operator believed was active.
    unknown = resolution.warnings if scenario is None else ()
    scenario_warnings = (*unknown, *resolution.broken)
    wrapped = registry.is_wrapped(env)
    outcomes: list[ApplyOutcome] = []

    for feature in registry.registered():
        if feature.apply is None:
            continue
        forced = registry.is_forced(feature, env)
        if not wrapped:
            # Wrapper gate, ahead of the switch/engine/level chain: without
            # the launcher's marker no IK_* value can turn a feature on, so
            # activation always traces back to an explicit `inferencekit`
            # invocation rather than a stray env var.
            outcomes.append(
                ApplyOutcome(
                    feature,
                    False,
                    False,
                    "not launched via the inferencekit wrapper (IK_WRAPPED not set)",
                    forced=forced,
                )
            )
            continue
        decision = registry.decide(feature, engine, level, env, scenario)
        if not decision.enabled:
            outcomes.append(
                ApplyOutcome(
                    feature,
                    False,
                    False,
                    decision.reason,
                    forced=forced,
                )
            )
            continue
        absent = deps.missing(feature.requires)
        if absent:
            outcomes.append(
                ApplyOutcome(
                    feature,
                    True,
                    False,
                    decision.reason,
                    deps.describe(absent),
                    forced=forced,
                )
            )
            continue
        context = Context(engine=engine, argv=(), env=env)
        try:
            result = feature.apply(context)
        except Exception as exc:  # noqa: BLE001 - the engine must survive us
            outcomes.append(
                ApplyOutcome(
                    feature,
                    True,
                    False,
                    decision.reason,
                    f"apply() raised {type(exc).__name__}: {exc}",
                )
            )
            continue
        if not isinstance(result, ApplyResult):
            result = ApplyResult(applied=False, note=f"apply() returned {result!r}")
        outcomes.append(
            ApplyOutcome(
                feature,
                True,
                result.applied,
                decision.reason,
                result.note,
                warnings=tuple(result.warnings),
            )
        )

    return ApplyReport(
        engine=engine,
        level=level,
        scenario=scenario.name if scenario is not None else None,
        scenario_warnings=tuple(scenario_warnings),
        wrapped=wrapped,
        outcomes=tuple(outcomes),
    )


def render(report: ApplyReport) -> str:
    lines = []
    if report.scenario_warnings:
        # An activation request that could not be honored — staying silent
        # would be a lie, the same exception class as a forced feature a
        # gate rejected.
        lines.extend(f"[inference-kit] {w}" for w in report.scenario_warnings)
    if not report.wrapped:
        # Unwrapped: everything is off for one reason, so one line — but
        # only when the user actually asked for something. An engine with
        # no IK_* switches must stay byte-identical. A scenario request
        # (resolved or not) is an activation request like IK_ALL>0.
        if (
            report.level > 0
            or report.scenario is not None
            or report.scenario_warnings
            or any(o.forced for o in report.outcomes)
        ):
            lines.append(
                "[inference-kit] disabled — launch via 'inferencekit <engine "
                "command...>' to enable features (IK_WRAPPED not set)"
            )
        return "".join(line + "\n" for line in lines)

    for outcome in report.outcomes:
        if not outcome.enabled and not outcome.forced:
            continue
        if outcome.applied:
            status, detail = "applied", outcome.note
        elif outcome.enabled:
            status, detail = "NOT applied", outcome.note
        else:
            status, detail = "skipped", outcome.reason
        if detail:
            lines.append(f"[inference-kit] {outcome.feature.name}: {status} — {detail}")
        else:
            lines.append(f"[inference-kit] {outcome.feature.name}: {status}")
        lines.extend(
            f"[inference-kit] {outcome.feature.name}: warning — {warning}"
            for warning in outcome.warnings
        )
    return "".join(line + "\n" for line in lines)
