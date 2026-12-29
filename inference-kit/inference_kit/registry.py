"""Feature registry — the whole framework.

A feature declares four things:

* ``name``    — matches the ``IK_<NAME>`` env switch
* ``level``   — risk axis 0-3; enabled when ``level <= IK_ALL``
* ``engines`` — which engines it knows how to inject into
* ``plan``    — a function returning this launch's env/argv delta

``plan`` is the exec-time half. It gets a read-only :class:`Context` and
returns an :class:`Injection`, or raises :class:`SkipFeature` / :class:`ConfigError`.
The in-process half, ``apply``, returns an :class:`ApplyResult` instead.

Two invariants shape everything here:

**Nothing is silent.** Every gate that rejects a feature records *why*, so the
Feature Summary can explain itself. Silent skips are this project's worst
failure mode — they look identical to "the optimization just didn't help".

**The user's explicit value wins.** Merging never overwrites an env var the
user already set; the attempt is recorded as a warning instead. Levels are a
preset, not a fence.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Callable

from inference_kit import deps

#: Risk axis bounds for ``IK_ALL`` / ``Feature.level``.
LEVEL_MIN = 0
LEVEL_MAX = 3

#: Feature names whose ``IK_<NAME>`` switch is the framework's own
#: configuration (``IK_ALL`` / ``IK_WRAPPED`` / ``IK_DRY_RUN`` /
#: ``IK_FEATURE_DIR``). Registering one would let a feature shadow a
#: launcher switch, so the name is refused — for built-in and external
#: features alike.
_RESERVED_NAMES = frozenset({"all", "wrapped", "dry_run", "feature_dir"})

#: ``IK_ALL`` when unset. 0 means fully inert: no feature runs unless opted in.
#: Deliberate for the MVP: no built-in feature may switch itself on. Worth
#: revisiting once level-1 equivalent-optimization features exist.
DEFAULT_LEVEL = 0


class SkipFeature(Exception):
    """``plan`` bailing out: this feature does not apply to this launch.

    Soft — recorded in the Summary with the message as its reason, then
    skipped. Use for version mismatches, absent dependencies, or a user who
    already specified the thing this feature would inject.
    """


class ConfigError(Exception):
    """``plan`` refusing to continue: the configuration is self-contradictory.

    Hard — aborts before exec. This is the one case where inferenceKit blocks
    startup, and it is justified only when proceeding would silently take the
    wrong path (e.g. a client pointed at a decentralized backend while the
    deployment is central). ``IK_ALL=0`` remains the escape hatch: no features
    run, so no plan runs, so this can never fire.
    """


@dataclass(frozen=True)
class Context:
    """Read-only view of the launch a ``plan`` function is deciding about."""

    engine: str
    argv: Sequence[str]
    """The engine command as the user wrote it, verbatim.

    Populated on the exec path (``plan``) only. The in-process path
    (``apply`` via ``runtime.apply_all``) passes an empty argv: the plugin
    runs in every engine process, and a spawn child's ``sys.argv`` is
    multiprocessing bootstrap noise, not the engine command. In-process
    features must gate on ``env`` alone; forwarding the launch argv to
    them would need a dedicated channel (e.g. an env var stamped by the
    launcher), not ``sys.argv``.
    """
    env: Mapping[str, str]

    def argv_has_flag(self, flag: str) -> bool:
        """Whether the user already passed ``flag`` (as ``--x v`` or ``--x=v``).

        Features use this to honour "the user's explicit value wins" for argv;
        env is handled for them by :func:`plan`. Exec path only — always
        False in-process, where ``Context.argv`` is empty. Args a feature
        injects via ``Injection.argv`` land *after* the user's tokens and are
        not part of this view either.
        """
        prefix = flag + "="
        return any(a == flag or a.startswith(prefix) for a in self.argv)


@dataclass(frozen=True)
class Injection:
    """What a feature wants added to the launch."""

    env: Mapping[str, str] = field(default_factory=dict)
    argv: Sequence[str] = field(default_factory=tuple)
    """Appended after the user's argv, never inserted or reordered."""
    note: str = ""
    """Optional one-liner for the Summary, e.g. the resolved configuration."""
    warnings: Sequence[str] = field(default_factory=tuple)
    """Things the user should see but that do not stop the feature.

    For conditions worth flagging while still proceeding — a correctness risk
    the launcher cannot fix on the user's behalf, or a known limitation of the
    configuration they chose. To stop instead, raise :class:`SkipFeature` or
    :class:`ConfigError`.
    """


@dataclass(frozen=True)
class ApplyResult:
    """What an in-process ``apply`` reports back.

    ``applied`` is False when the patch could not be installed; ``note`` then
    carries the reason and otherwise a one-line account of what was done.
    In-process features never raise to say "not for me" — that is what the
    False + note is for. (``runtime.apply_all`` additionally guards against
    genuine crashes: the engine must never die because of us.)
    """

    applied: bool
    note: str = ""
    warnings: Sequence[str] = field(default_factory=tuple)


@dataclass(frozen=True)
class Feature:
    name: str
    level: int
    engines: frozenset
    plan: Callable[[Context], Injection] | None = None
    """Exec-time half: returns this launch's env/argv delta (or raises)."""
    apply: Callable[[Context], ApplyResult] | None = None
    """In-process half: installs a runtime patch inside the engine process.

    Invoked by the engine's plugin loader via ``inference_kit.runtime``,
    not by the exec wrapper."""
    cost: str = "none"
    """Metadata only, not part of any decision: ``none`` | ``startup`` | ``runtime``.

    Recorded because the risk axis (``level``) and the startup-vs-performance
    trade-off axis are orthogonal — a low-risk feature can still cost runtime
    performance. The MVP has no costly features, so one knob suffices; this
    field is what a second knob would read.
    """
    requires: Mapping[str, str] = field(default_factory=dict)
    """Packages the engine must be able to import for this feature to work:
    import name -> pip install spec that provides it, e.g. ``{"zmq": "pyzmq"}``.

    Probed in the running interpreter before the feature runs — by :func:`plan`
    in the launcher and by ``runtime.apply_all`` in the engine, which share
    the environment. A missing package skips the feature with an install hint
    instead of letting the engine die on an import it cannot satisfy."""

    def __post_init__(self) -> None:
        if self.name.lower() in _RESERVED_NAMES:
            raise ValueError(
                f"feature {self.name!r}: name is reserved "
                f"({self.switch} is inference-kit's own switch)"
            )
        if not LEVEL_MIN <= self.level <= LEVEL_MAX:
            raise ValueError(
                f"feature {self.name!r}: level {self.level} outside {LEVEL_MIN}..{LEVEL_MAX}"
            )
        if not self.engines:
            raise ValueError(f"feature {self.name!r}: engines must not be empty")
        if (self.plan is None) == (self.apply is None):
            raise ValueError(f"feature {self.name!r}: declare exactly one of plan / apply")
        for import_name, spec in self.requires.items():
            if not import_name.strip() or not spec.strip():
                raise ValueError(
                    f"feature {self.name!r}: requires must map a non-blank import "
                    f"name to a non-blank install spec, got {import_name!r} -> {spec!r}"
                )
        object.__setattr__(self, "requires", MappingProxyType(dict(self.requires)))

    def __hash__(self) -> int:
        # The generated hash would choke on the mapping; equal declarations
        # must still hash equal whatever their key order.
        return hash((self.name, self.level, self.engines, frozenset(self.requires.items())))

    @property
    def switch(self) -> str:
        """The env var that force-enables or force-disables this feature."""
        return "IK_" + self.name.upper()


@dataclass(frozen=True)
class Decision:
    feature: Feature
    enabled: bool
    reason: str
    injection: Injection | None = None


@dataclass(frozen=True)
class Plan:
    """The merged outcome: what to inject, and an account of every feature."""

    engine: str | None
    level: int
    decisions: Sequence[Decision] = field(default_factory=tuple)
    env: Mapping[str, str] = field(default_factory=dict)
    argv_extra: Sequence[str] = field(default_factory=tuple)
    warnings: Sequence[str] = field(default_factory=tuple)

    @property
    def is_noop(self) -> bool:
        # An enabled in-process feature injects nothing here but is still
        # happening — the launcher must keep explaining itself.
        if any(d.enabled for d in self.decisions):
            return False
        return not self.env and not self.argv_extra


# --------------------------------------------------------------------------
# Registration. The module-level registry exists only so feature modules can
# self-register on import; every function below takes features explicitly, so
# tests never touch global state.
# --------------------------------------------------------------------------

_REGISTRY: dict[str, Feature] = {}


def register(
    name: str,
    *,
    level: int,
    engines: Iterable[str],
    plan: Callable[[Context], Injection] | None = None,
    apply: Callable[[Context], ApplyResult] | None = None,
    cost: str = "none",
    requires: Mapping[str, str] | None = None,
) -> Feature:
    """Declare a feature. Registration order is preserved and is injection order."""
    if name in _REGISTRY:
        raise ValueError(f"feature {name!r} already registered")
    feature = Feature(
        name=name,
        level=level,
        engines=frozenset(engines),
        plan=plan,
        apply=apply,
        cost=cost,
        requires=requires if requires is not None else {},
    )
    _REGISTRY[name] = feature
    return feature


def registered() -> tuple[Feature, ...]:
    return tuple(_REGISTRY.values())


# --------------------------------------------------------------------------
# Enablement
# --------------------------------------------------------------------------

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})

#: Marker the ``inferencekit`` launcher stamps into the exec'd environment
#: when it recognized the engine command. Runtime state, not user config:
#: in-process features refuse to apply without it, so activation always
#: traces back to an explicit wrapper invocation. Forged by hand it still
#: works — it is a debuggability gate, not a security boundary.
WRAPPED = "IK_WRAPPED"


def is_wrapped(env: Mapping[str, str]) -> bool:
    """Whether this process chain was launched by the ``inferencekit`` CLI."""
    return env.get(WRAPPED, "").strip().lower() in _TRUE


def _switch_value(feature: Feature, env: Mapping[str, str]) -> bool | None:
    """The user's explicit ``IK_<NAME>``, or None if unset/unparseable."""
    raw = env.get(feature.switch)
    if raw is None:
        return None
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return None


def is_forced(feature: Feature, env: Mapping[str, str]) -> bool:
    """Whether the user explicitly force-enabled ``feature`` (``IK_<NAME>=1``).

    The public face of the switch for callers outside this module — e.g.
    ``runtime`` tags gate-rejected outcomes as forced so the renderer can
    break the silence for them.
    """
    return _switch_value(feature, env) is True


def resolve_level(env: Mapping[str, str]) -> int:
    """``IK_ALL``, clamped into range. Unparseable values fall back to the default."""
    raw = env.get("IK_ALL")
    if raw is None:
        return DEFAULT_LEVEL
    try:
        level = int(raw.strip())
    except ValueError:
        return DEFAULT_LEVEL
    return max(LEVEL_MIN, min(LEVEL_MAX, level))


def decide(feature: Feature, engine: str, level: int, env: Mapping[str, str]) -> Decision:
    """Run the gate chain. Ordered so the recorded reason is the most specific one.

    An explicit ``IK_<NAME>=1`` bypasses the level check but *not* engine
    support (forcing on a feature that cannot inject into this engine is
    meaningless) and *not* ``plan``'s own prechecks.
    """
    switch = _switch_value(feature, env)

    if switch is False:
        return Decision(feature, False, f"disabled by {feature.switch}=0")

    if engine not in feature.engines:
        supported = ", ".join(sorted(feature.engines))
        return Decision(feature, False, f"engine {engine!r} unsupported (supports: {supported})")

    if switch is True:
        return Decision(feature, True, f"forced by {feature.switch}=1")

    if feature.level <= level:
        return Decision(feature, True, f"level {feature.level} <= IK_ALL={level}")

    return Decision(feature, False, f"level {feature.level} > IK_ALL={level}")


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------


def plan(
    features: Iterable[Feature],
    engine: str | None,
    argv: Sequence[str],
    env: Mapping[str, str],
) -> Plan:
    """Decide, run each enabled feature's ``plan``, and merge the deltas.

    ``engine is None`` (unrecognized command) yields an inert plan: rule 2 says
    pass such commands through untouched rather than guess.

    Raises :class:`ConfigError` if a feature refuses the configuration.
    """
    level = resolve_level(env)
    if engine is None:
        return Plan(engine=None, level=level)

    context = Context(engine=engine, argv=tuple(argv), env=env)
    decisions: list[Decision] = []
    merged_env: dict[str, str] = {}
    merged_argv: list[str] = []
    warnings: list[str] = []
    origin: dict[str, str] = {}  # env key -> feature that injected it

    for feature in features:
        decision = decide(feature, engine, level, env)
        if not decision.enabled:
            decisions.append(decision)
            continue

        absent = deps.missing(feature.requires)
        if absent:
            reason = deps.describe(absent)
            # Warned as well as recorded: when this is the only enabled
            # feature the plan is a no-op, and a no-op plan prints no Summary.
            warnings.append(f"{feature.name}: skipped — {reason}")
            decisions.append(Decision(feature, False, reason))
            continue

        if feature.plan is None:
            # In-process feature: it runs inside the engine through the
            # plugin entry point, so exec time has nothing to inject — but
            # the Summary must still account for it, or its absence would
            # be unexplained.
            decisions.append(
                Decision(
                    feature,
                    True,
                    decision.reason,
                    Injection(
                        note=(
                            "applied in-process by the engine plugin "
                            "(requires inference-kit installed in the "
                            "engine's environment)"
                        )
                    ),
                )
            )
            continue

        try:
            injection = feature.plan(context)
        except SkipFeature as exc:
            reason = str(exc) or "skipped by feature"
            # Warned as well as recorded: an enabled feature that declines
            # leaves the plan a no-op, and a no-op plan prints no Summary.
            warnings.append(f"{feature.name}: skipped — {reason}")
            decisions.append(Decision(feature, False, reason))
            continue

        accepted: dict[str, str] = {}
        for key, value in injection.env.items():
            if key in env and env[key] != value:
                warnings.append(
                    f"{feature.name}: kept user's {key}={env[key]!r} instead of injecting {value!r}"
                )
                continue
            if key in merged_env and merged_env[key] != value:
                warnings.append(
                    f"conflict on {key}: {origin[key]} set {merged_env[key]!r}, "
                    f"{feature.name} wanted {value!r} — kept the former"
                )
                continue
            accepted[key] = value
            merged_env[key] = value
            origin.setdefault(key, feature.name)

        merged_argv.extend(injection.argv)
        warnings.extend(f"{feature.name}: {w}" for w in injection.warnings)
        decisions.append(
            Decision(
                feature,
                True,
                decision.reason,
                Injection(
                    env=accepted,
                    argv=tuple(injection.argv),
                    note=injection.note,
                    warnings=tuple(injection.warnings),
                ),
            )
        )

    return Plan(
        engine=engine,
        level=level,
        decisions=tuple(decisions),
        env=merged_env,
        argv_extra=tuple(merged_argv),
        warnings=tuple(warnings),
    )
