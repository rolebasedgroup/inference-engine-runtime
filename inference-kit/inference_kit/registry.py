"""Feature registry — the whole framework.

A feature declares four things:

* ``name``    — matches the ``IK_<NAME>`` env switch
* ``level``   — risk axis 0-3; enabled when ``level <= IK_ALL``
* ``engines`` — which engines it knows how to inject into
* ``plan``    — a function returning this launch's env/argv delta

``plan`` is the exec-time half. It gets a read-only :class:`Context` and
returns an :class:`Injection`, or raises :class:`SkipFeature` / :class:`ConfigError`.
The in-process half, ``apply``, returns an :class:`ApplyResult` instead. A
feature declares at least one of the two; one that needs both launch flags
and a runtime patch declares both.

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
#: configuration (``IK_CONFIG_FILE`` / ``IK_ALL`` / ``IK_SCENARIO`` /
#: ``IK_WRAPPED`` / ``IK_DRY_RUN`` / ``IK_ENGINE_PLUGINS_BLOCK`` /
#: ``IK_EXTENSION_DIR``). Registering one would let a feature shadow a
#: launcher variable, so the name is refused — for built-in and external
#: features alike.
_RESERVED_NAMES = frozenset(
    {
        "config_file",
        "all",
        "scenario",
        "wrapped",
        "dry_run",
        "engine_plugins_block",
        "extension_dir",
    }
)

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
    deployment is central). ``IK_ALL=0`` remains the escape hatch by default:
    with no explicit gesture alongside it (no ``IK_<NAME>=1``, no
    ``IK_SCENARIO``) no feature runs, so no plan runs, so this can never fire.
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
    not by the exec wrapper. A feature may declare both halves — one that
    both injects launch flags and patches the engine — in which case each
    path runs its own half and reports it separately."""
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
    params: Mapping[str, str] = field(default_factory=dict)
    """Config-file keys this feature accepts (kebab-case), mapped to the
    ``IK_*`` env vars they configure. The config-file layer reads this to
    map ``[features.<name>]`` sections; env-only users never touch it."""
    conflicts_plugins: frozenset = frozenset()
    """Engine entry-point plugins this feature conflicts with — names in the
    engine's plugin groups (e.g. ``vllm.general_plugins``). The engine-plugin
    gating mechanism turns them into allowlist removals; blocking happens
    before import for the allowlist-filtered groups, so plugin code never
    runs through them (a name also installed in an unfiltered group still
    loads there, with a warning)."""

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
        if self.plan is None and self.apply is None:
            raise ValueError(f"feature {self.name!r}: declare at least one of plan / apply")
        for var in self.params.values():
            if not var.startswith("IK_"):
                raise ValueError(
                    f"feature {self.name!r}: params target {var!r} must be an "
                    f"IK_* variable (config files may only set IK_* vars)"
                )
        for import_name, spec in self.requires.items():
            if not import_name.strip() or not spec.strip():
                raise ValueError(
                    f"feature {self.name!r}: requires must map a non-blank import "
                    f"name to a non-blank install spec, got {import_name!r} -> {spec!r}"
                )
        object.__setattr__(self, "params", MappingProxyType(dict(self.params)))
        object.__setattr__(self, "requires", MappingProxyType(dict(self.requires)))

    def __hash__(self) -> int:
        # The generated hash would choke on the mappings; equal declarations
        # must still hash equal whatever their key order.
        return hash(
            (
                self.name,
                self.level,
                self.engines,
                frozenset(self.params.items()),
                frozenset(self.requires.items()),
                self.conflicts_plugins,
            )
        )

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
class Scenario:
    """A named feature pool plus the level it was verified at.

    Not a feature: it carries no behavior (no plan/apply). Activating one
    via ``IK_SCENARIO`` turns membership into a hard boundary (non-members
    stay off whatever ``IK_ALL`` says) and its ``level`` into the default
    dial — the effective level when the user has not set ``IK_ALL``.
    Members above the dial are headroom, not errors.
    """

    name: str
    features: frozenset
    level: int


@dataclass(frozen=True)
class Plan:
    """The merged outcome: what to inject, and an account of every feature."""

    engine: str | None
    level: int
    scenario: str | None = None
    """Active scenario name (rendering only); None when IK_SCENARIO did not
    resolve to a defined scenario."""
    level_source: str = ""
    """Where the effective level came from: 'ik_all' (explicit env/file),
    'scenario' (verified dial, IK_ALL unset), or '' (pure default)."""
    scenario_dial: int | None = None
    """The active scenario's verified level — the default the dial fell
    back to. Set only alongside a resolved scenario."""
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
    params: Mapping[str, str] | None = None,
    requires: Mapping[str, str] | None = None,
    conflicts_plugins: Iterable[str] = (),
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
        params=dict(params or {}),
        requires=requires if requires is not None else {},
        conflicts_plugins=frozenset(conflicts_plugins),
    )
    _REGISTRY[name] = feature
    return feature


def registered() -> tuple[Feature, ...]:
    return tuple(_REGISTRY.values())


def scenarios() -> tuple[Scenario, ...]:
    """Defined scenario presets, registration order."""
    return tuple(_SCENARIOS.values())


_SCENARIOS: dict[str, Scenario] = {}


def define_scenario(name: str, features: Iterable[str], *, level: int) -> Scenario:
    """Declare a scenario preset. Same trust model and distribution channel
    as :func:`register` — scenario definitions live in extension modules,
    which both halves import, so both see the same set.

    ``level`` is the verified dial, checked here (a pure numeric bound —
    no registration dependency, so no reason to defer). Membership is not
    validated here: a scenario may be defined before the features it names
    are registered (resolve-time check, see :func:`resolve_scenario`).
    """
    normalized = name.strip()
    if not normalized:
        raise ValueError("scenario name must not be blank")
    if normalized in _SCENARIOS:
        raise ValueError(f"scenario {normalized!r} already defined")
    if not LEVEL_MIN <= level <= LEVEL_MAX:
        raise ValueError(f"scenario {normalized!r}: level {level} outside {LEVEL_MIN}..{LEVEL_MAX}")
    scenario = Scenario(name=normalized, features=frozenset(features), level=level)
    _SCENARIOS[normalized] = scenario
    return scenario


def unregister(name: str) -> Feature | None:
    """Remove one feature registration. Loader rollback only: a half-
    imported extension must leave no residue (spec 2026-10-28 §3.1)."""
    return _REGISTRY.pop(name, None)


def undefine_scenario(name: str) -> Scenario | None:
    """Remove one scenario definition — loader rollback, see unregister."""
    return _SCENARIOS.pop(name, None)


# --------------------------------------------------------------------------
# Enablement
# --------------------------------------------------------------------------

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})

#: The env var activating a named scenario preset. Its value is a scenario
#: name, matched exactly (after stripping) and case-sensitively — a scenario
#: name is a value, not a 0/1 switch.
SCENARIO = "IK_SCENARIO"

#: Marker the ``inferencekit`` launcher stamps into the exec'd environment
#: when it recognized the engine command. Runtime state, not user config:
#: in-process features refuse to apply without it, so activation always
#: traces back to an explicit wrapper invocation. Forged by hand it still
#: works — it is a debuggability gate, not a security boundary.
WRAPPED = "IK_WRAPPED"

#: The recognized engine name, stamped next to ``IK_WRAPPED`` so a hook that
#: runs before the engine is imported (the wheel-root ``sitecustomize``) can
#: evaluate engine support the same way the engine plugin path does.
ENGINE_VAR = "IK_ENGINE"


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


def effective_level(env: Mapping[str, str], scenario: Scenario | None = None) -> int:
    """The dial the scenario slot compares against.

    An explicit ``IK_ALL`` in ``env`` wins — the config file merges into env
    before any caller gets here, so "explicit" means any source. Without it,
    an active scenario falls back to its verified level: the default state
    reproduces the verification site. (Spec 2026-10-28 §2.2.)
    """
    if scenario is not None and "IK_ALL" not in env:
        return scenario.level
    return resolve_level(env)


@dataclass(frozen=True)
class ScenarioResolution:
    """What ``IK_SCENARIO`` resolved to, split by consequence.

    ``warnings`` are soft (unknown name: warn, fall back to the level axis).
    ``broken`` is the static-integrity transaction: the launcher refuses to
    start (ConfigError), the in-process half degrades to a warning and the
    level axis — never raises (spec 2026-10-28 §2.4).
    """

    scenario: Scenario | None
    warnings: tuple[str, ...] = ()
    broken: tuple[str, ...] = ()


def resolve_scenario(
    env: Mapping[str, str],
    engine: str | None = None,
) -> ScenarioResolution:
    """The scenario ``IK_SCENARIO`` names, split by consequence.

    Unknown names stay soft: a typo must never block a launch, so they warn
    and fall back to the level axis. Missing members and (when ``engine`` is
    given) engine-incompatible members are hard: the scenario is broken and
    the caller decides the consequence — refuse (launcher) or degrade to a
    warning plus the level axis (in-process).
    """
    raw = env.get(SCENARIO)
    if raw is None or not raw.strip():
        return ScenarioResolution(None)
    name = raw.strip()
    scenario = _SCENARIOS.get(name)
    if scenario is None:
        return ScenarioResolution(
            None,
            warnings=(f"unknown scenario {name!r} — falling back to IK_ALL level axis",),
        )
    missing = sorted(scenario.features - _REGISTRY.keys())
    if missing:
        return ScenarioResolution(
            None,
            broken=(f"scenario {name!r} is broken: unregistered feature(s) " + ", ".join(missing),),
        )
    if engine is not None:
        incompatible = sorted(
            member
            for member in scenario.features
            if member in _REGISTRY and engine not in _REGISTRY[member].engines
        )
        if incompatible:
            return ScenarioResolution(
                None,
                broken=(
                    f"scenario {name!r} is broken: feature(s) "
                    + ", ".join(incompatible)
                    + f" do not support engine {engine!r}",
                ),
            )
    return ScenarioResolution(scenario)


def decide(
    feature: Feature,
    engine: str,
    level: int,
    env: Mapping[str, str],
    scenario: Scenario | None = None,
) -> Decision:
    """Run the gate chain. Ordered so the recorded reason is the most specific one.

    An explicit ``IK_<NAME>=1`` bypasses the level check but *not* engine
    support (forcing on a feature that cannot inject into this engine is
    meaningless) and *not* ``plan``'s own prechecks. An active scenario
    turns membership into a hard boundary — ``IK_ALL`` cannot lift a name the
    scenario leaves out — while the level check inside the pool compares
    against the *effective* dial: an explicit ``IK_ALL`` if the user set one,
    else the scenario's verified level. Members above the dial are headroom,
    unlocked only by an explicit dial raise.
    """
    switch = _switch_value(feature, env)

    if switch is False:
        return Decision(feature, False, f"disabled by {feature.switch}=0")

    if engine not in feature.engines:
        supported = ", ".join(sorted(feature.engines))
        return Decision(feature, False, f"engine {engine!r} unsupported (supports: {supported})")

    if switch is True:
        return Decision(feature, True, f"forced by {feature.switch}=1")

    if scenario is not None:
        if feature.name not in scenario.features:
            return Decision(feature, False, f"not named by scenario: {scenario.name}")
        if feature.level <= level:
            return Decision(feature, True, f"enabled by scenario: {scenario.name}")
        return Decision(feature, False, f"level {feature.level} above the active level {level}")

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
    *,
    external: Iterable[str] = (),
) -> Plan:
    """Decide, run each enabled feature's ``plan``, and merge the deltas.

    ``engine is None`` (unrecognized command) yields an inert plan: rule 2 says
    pass such commands through untouched rather than guess. ``level`` is the
    *effective* dial (see :func:`effective_level`). ``external`` names the
    features registered by extension modules — used only to label each side
    of an injection-conflict warning with its source class.

    Never raises on a misbehaving ``plan``: one that crashes or returns a
    non-Injection costs its feature alone (a skipped Decision plus a warning),
    so the launch survives — the same guarantee ``runtime.apply_all`` gives
    the in-process half. :class:`ConfigError` is the exception, a deliberate
    refusal the launcher is meant to stop on.

    Raises :class:`ConfigError` if a feature refuses the configuration.
    """
    if engine is None:
        return Plan(engine=None, level=resolve_level(env))

    external_names = frozenset(external)

    def _source_class(feature_name: str) -> str:
        return "extension" if feature_name in external_names else "in-tree feature"

    # Resolved only for recognized commands: like engine-plugin gating, the
    # mechanism takes no part in a pass-through launch.
    resolution = resolve_scenario(env, engine)
    if resolution.broken:
        # Static integrity is a transaction: a scenario wearing a verified
        # name with missing members is silent drift onto the wrong path.
        raise ConfigError("; ".join(resolution.broken))
    scenario = resolution.scenario
    level = effective_level(env, scenario)
    level_source = "ik_all" if "IK_ALL" in env else ("scenario" if scenario is not None else "")
    context = Context(engine=engine, argv=tuple(argv), env=env)
    decisions: list[Decision] = []
    merged_env: dict[str, str] = {}
    merged_argv: list[str] = []
    warnings: list[str] = list(resolution.warnings)
    origin: dict[str, str] = {}  # env key -> feature that injected it

    for feature in features:
        decision = decide(feature, engine, level, env, scenario)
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
            # In-process-only feature: it runs inside the engine through
            # the plugin entry point, so exec time has nothing to inject —
            # but the Summary must still account for it, or its absence
            # would be unexplained.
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
        except ConfigError:
            raise
        except Exception as exc:  # noqa: BLE001 - the launch must survive us
            reason = f"plan() raised {type(exc).__name__}: {exc}"
            decisions.append(Decision(feature, False, reason))
            # The warning, not just the Decision: is_noop would otherwise
            # suppress the summary, and a forced feature that silently did
            # nothing is indistinguishable from one that helped.
            warnings.append(f"{feature.name}: {reason}")
            continue

        if not isinstance(injection, Injection):
            # Same contract violation without the exception: the merge below
            # would AttributeError on it, outside the guard above.
            reason = f"plan() returned {injection!r}"
            decisions.append(Decision(feature, False, reason))
            warnings.append(f"{feature.name}: {reason}")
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
                    f"conflict on {key}: {_source_class(origin[key])} "
                    f"{origin[key]!r} set {merged_env[key]!r}; "
                    f"{_source_class(feature.name)} {feature.name!r} "
                    f"wanted {value!r} — kept the former"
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
        scenario=scenario.name if scenario is not None else None,
        level_source=level_source,
        scenario_dial=scenario.level if scenario is not None else None,
        decisions=tuple(decisions),
        env=merged_env,
        argv_extra=tuple(merged_argv),
        warnings=tuple(warnings),
    )
