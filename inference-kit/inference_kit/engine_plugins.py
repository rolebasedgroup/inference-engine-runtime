"""Engine plugin observation and gating — the allowlist seam.

vLLM and SGLang discover community plugins through setuptools entry-points,
and both consult an allowlist environment variable (``VLLM_PLUGINS`` /
``SGLANG_PLUGINS``) *before* ``ep.load()`` ever runs plugin code. The
launcher sits upstream of that filter: it enumerates installed plugins via
``importlib.metadata`` — pure metadata reads, plugin code never executes —
and, when asked to block, rewrites the allowlist so the engine's own filter
drops the name. Blocking therefore happens before import, in every process
of the tree, with zero engine-side cooperation.

The mechanism owns the two allowlist keys outright: features express plugin
policy through ``Feature.conflicts_plugins``, never by injecting the keys
themselves. A user who already set the engine's allowlist wins entirely —
inference-kit steps aside and says so.

Engine facts encoded here:

* which entry-point groups load via the allowlist filter (blockable) and
  which the engine loads regardless — or only by explicit selection — and
  are therefore observed but never blocked;
* SGLang treats an empty allowlist as unset and loads everything, so an
  empty SGLang result must inject a placeholder name, never ``""``; vLLM
  parses ``""`` as a list matching nothing (blocks everything) — exactly
  what an empty result means there;
* inference-kit is itself an ``sglang.srt.plugins`` entry point named
  ``inference_kit`` (pyproject.toml), so the SGLang allowlist always keeps
  that name: blocking it would cut the in-process channel the launcher just
  promised to set up.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from importlib import metadata
from typing import Any

from inference_kit.engines import SGLANG

#: Framework-level env var: comma-separated engine plugin names to block.
BLOCK_VAR = "IK_ENGINE_PLUGINS_BLOCK"

#: inference-kit's own entry-point name in the ``sglang.srt.plugins`` group.
SELF_EXEMPT = "inference_kit"

#: SGLang parses an empty allowlist as "unset" (loads everything), so an
#: empty SGLang result injects this placeholder instead of ``""``.
PLACEHOLDER = "-"

#: The engine allowlist keys. Owned by this mechanism alone; a feature
#: trying to inject one is overruled and named.
MANAGED_KEYS = frozenset({"SGLANG_PLUGINS", "VLLM_PLUGINS"})

#: entry-point groups per engine: (group, blockable). Order is the order
#: entries appear in the Summary. ``blockable`` mirrors the engine's loader:
#: groups discovered via its allowlist-filtered loader can be blocked;
#: groups the engine enumerates directly (or loads only by explicit
#: selection) cannot.
_GROUP_SPECS = {
    "sglang": (
        ("sglang.srt.plugins", True),
        ("sglang.srt.platforms", True),
        ("sglang.serve_backends", False),
    ),
    "vllm": (
        ("vllm.general_plugins", True),
        ("vllm.platform_plugins", True),
        ("vllm.io_processor_plugins", True),
        ("vllm.stat_logger_plugins", True),
        ("vllm.endpoint_plugins", False),
        ("vllm.logits_processors", False),
    ),
}


@dataclass(frozen=True)
class PluginEntry:
    """One installed engine plugin, discovered without executing it."""

    name: str
    group: str
    dist: str
    blockable: bool


@dataclass(frozen=True)
class BlockRequest:
    """A request to block one plugin, with its attribution for the Summary."""

    name: str
    source: str


@dataclass(frozen=True)
class GateReport:
    """The mechanism's outcome for one launch."""

    entries: tuple[PluginEntry, ...] = ()
    blocked: tuple[BlockRequest, ...] = ()
    """Honored requests — these names are absent from the injected allowlist."""
    refused: tuple[BlockRequest, ...] = ()
    """Requests to block ``inference_kit`` itself — contradictory, dropped."""
    unblockable: tuple[BlockRequest, ...] = ()
    """Requests naming a plugin in a group the engine loads without filtering."""
    unknown: tuple[BlockRequest, ...] = ()
    """Requests naming nothing installed for this engine."""
    unreachable: tuple[tuple[BlockRequest, str], ...] = ()
    """Honored block requests the allowlist cannot actually reach: a name
    the user also selected via SGLANG_PLATFORM, or one that still loads
    through a group the engine loads without the allowlist."""
    inject: Mapping[str, str] = field(default_factory=dict)
    """The env delta for the engine's allowlist. Empty when nothing is
    requested or the user's own allowlist takes over."""
    warnings: tuple[str, ...] = ()

    @property
    def is_quiet(self) -> bool:
        return not (self.entries or self.inject or self.warnings or self.unreachable)


def _entry_points(group: str) -> tuple[Any, ...]:
    """Discover one group's entry points. Indirection so tests can fake the
    installed-plugin world without patching importlib.metadata globally."""
    eps = metadata.entry_points()
    if hasattr(eps, "select"):  # Python >= 3.10: EntryPoints sequence
        return tuple(eps.select(group=group))
    return tuple(eps.get(group, ()))  # Python 3.9: plain dict


def enumerate_plugins(engine: str | None) -> tuple[PluginEntry, ...]:
    """Installed engine plugins, zero execution: metadata reads only.

    Never calls ``ep.load()`` — discovering a plugin must not run its code.
    Unknown engines yield nothing: the mechanism knows the two engines whose
    allowlist semantics it has verified.
    """
    specs = _GROUP_SPECS.get(engine)  # type: ignore[arg-type]
    if not specs:
        return ()
    entries = []
    for group, blockable in specs:
        for ep in sorted(_entry_points(group), key=lambda e: e.name):
            dist = getattr(ep, "dist", None)
            entries.append(
                PluginEntry(
                    name=ep.name,
                    group=group,
                    dist=getattr(dist, "name", "") or "",
                    blockable=blockable,
                )
            )
    return tuple(entries)


def _managed_key(engine: str) -> str:
    return "SGLANG_PLUGINS" if engine == SGLANG else "VLLM_PLUGINS"


def _allowlist_value(engine: str, allow: set[str]) -> str:
    """The injected allowlist string for ``allow``.

    No spaces: SGLang strips allowlist items, vLLM does not — a value both
    engines parse identically must not rely on either behavior (spec §2.4).
    SGLang must never receive ``""``: it treats an empty allowlist as unset
    and loads everything. vLLM parses ``""`` as a list matching nothing —
    exactly the "block all" an empty result means there.
    """
    if engine == SGLANG:
        return ",".join(sorted(allow)) or PLACEHOLDER
    return ",".join(sorted(allow))


def _parse_block_var(env: Mapping[str, str]) -> list[str]:
    raw = env.get(BLOCK_VAR, "")
    return [name.strip() for name in raw.split(",") if name.strip()]


def gate(
    engine: str | None,
    env: Mapping[str, str],
    enabled_features: Iterable[Any] = (),
    feature_env: Mapping[str, str] = (),
) -> GateReport:
    """Decide the engine-allowlist delta for this launch.

    ``enabled_features`` are the features whose own gate chain passed — their
    ``conflicts_plugins`` declarations apply, and nothing else's. ``feature_env``
    is the merged feature env delta, watched only so a feature trying to set
    an allowlist key can be overruled and named (the mechanism owns those
    keys). Never reads ``IK_ALL``: an explicit ``IK_ENGINE_PLUGINS_BLOCK``
    gesture stays effective at level 0 (spec §4.6).

    Never raises: a failed metadata scan degrades to an inert report with a
    warning — the launch must survive the mechanism.
    """
    if engine is None or engine not in _GROUP_SPECS:
        return GateReport()

    try:
        entries = enumerate_plugins(engine)
    except Exception as exc:  # noqa: BLE001 - the launch must survive us
        # e.g. an unreadable dist-info under importlib.metadata. Gating is
        # an optional layer: no allowlist can be computed without knowing
        # what is installed, so it goes inert and says so — and an explicit
        # block request that had no effect is named, not swallowed.
        pending = [
            *_parse_block_var(env),
            *(
                name
                for feature in enabled_features
                for name in getattr(feature, "conflicts_plugins", ())
            ),
        ]
        warning = (
            f"engine-plugin enumeration failed ({type(exc).__name__}: {exc})"
            f" — engine-plugin gating is inert for this launch"
        )
        if pending:
            warning += f"; block request(s) not evaluated: {', '.join(dict.fromkeys(pending))}"
        return GateReport(warnings=(warning,))
    # A name can be installed in several groups at once. When one of them
    # is blockable, the request must classify as blockable: removing the
    # name from the allowlist stops the filtered load, and the unfiltered
    # groups never consult the allowlist for it. Dict order in _GROUP_SPECS
    # would otherwise decide — last group wins — which is arbitrary.
    by_name: dict[str, PluginEntry] = {}
    for entry in entries:
        existing = by_name.get(entry.name)
        if existing is None or (entry.blockable and not existing.blockable):
            by_name[entry.name] = entry
    managed = _managed_key(engine)
    warnings: list[str] = []

    if managed in env:
        # The user's explicit value wins — for the whole mechanism, not just
        # one key. Their list may not even name inference-kit; that is their
        # choice, and it only gets named, never "fixed".
        warnings.append(
            f"{managed} is set by the user; inference-kit engine-plugin "
            f"gating is inert for this launch"
        )
        if engine == SGLANG and SELF_EXEMPT not in env[managed]:
            warnings.append(
                f"user's {managed} does not name {SELF_EXEMPT!r}: "
                f"inference-kit's in-process engine plugin would not load"
            )
        return GateReport(entries=entries, warnings=tuple(warnings))

    requests: list[BlockRequest] = []
    for name in _parse_block_var(env):
        requests.append(BlockRequest(name, f"{BLOCK_VAR} (user)"))
    for feature in enabled_features:
        for name in getattr(feature, "conflicts_plugins", ()):
            requests.append(BlockRequest(name, f"feature: {feature.name}"))

    blocked: list[BlockRequest] = []
    refused: list[BlockRequest] = []
    unblockable: list[BlockRequest] = []
    unknown: list[BlockRequest] = []
    seen: set[str] = set()

    for request in requests:
        if request.name in seen:
            continue
        seen.add(request.name)
        if request.name == SELF_EXEMPT:
            refused.append(request)
            warnings.append(
                f"refused to block {SELF_EXEMPT!r} ({request.source}): the "
                f"launcher itself is that engine plugin"
            )
            continue
        entry = by_name.get(request.name)
        if entry is None:
            unknown.append(request)
            warnings.append(
                f"{request.source} asked to block {request.name!r}, which is "
                f"not installed for engine {engine!r} — ignored"
            )
            continue
        if not entry.blockable:
            unblockable.append(request)
            if entry.group == "vllm.endpoint_plugins":
                warnings.append(
                    f"endpoint plugin {request.name!r} loads only when named "
                    f"in the allowlist; leaving it unnamed is the engine's "
                    f"default — nothing to block"
                )
            elif entry.group == "sglang.serve_backends":
                warnings.append(
                    f"serve backend {request.name!r} loads only when selected "
                    f"via --model-type; leaving it unselected is the engine's "
                    f"default — nothing to block"
                )
            else:
                warnings.append(
                    f"cannot block {request.name!r}: engine loads group "
                    f"{entry.group} without the allowlist — observed only"
                )
            continue
        blocked.append(request)

    inject: dict[str, str] = {}
    unreachable: list[tuple[BlockRequest, str]] = []
    if blocked:
        blocked_names = {r.name for r in blocked}
        allow = {e.name for e in entries if e.blockable} - blocked_names
        if engine == SGLANG:
            # Self-exemption, unconditional: the wrapped launch has already
            # promised the in-process channel, and the entry point may be
            # missing from enumeration in dev installs.
            allow |= {SELF_EXEMPT}
        inject = {_managed_key(engine): _allowlist_value(engine, allow)}
        if engine != SGLANG:
            # VLLM_PLUGINS is one flat list shared with the endpoint group,
            # whose plugins load only when *named*. An endpoint plugin
            # sharing a name with an allowlisted plugin therefore becomes
            # loadable — one env var cannot say "yes for general, no for
            # endpoint", so the truth gets a warning instead.
            endpoint_names = {e.name for e in entries if e.group == "vllm.endpoint_plugins"}
            for name in sorted(allow & endpoint_names):
                warnings.append(
                    f"endpoint plugin {name!r} shares its name with an "
                    f"allowlisted plugin; the injected VLLM_PLUGINS would "
                    f"make it loadable"
                )
        # A blocked name the allowlist cannot actually reach is unreachable,
        # and the truth gets a line instead of staying silent.
        selected_platform = env.get("SGLANG_PLATFORM", "").strip() if engine == SGLANG else ""
        for request in blocked:
            reasons: list[str] = []
            if selected_platform and request.name == selected_platform:
                # SGLang's explicit platform selection front-loads the named
                # plugin and ignores the allowlist for it; the block still
                # filters auto-discovery, but the truth gets a line (spec §3.5).
                reasons.append(
                    "also selected via SGLANG_PLATFORM; the allowlist "
                    "cannot reach an explicitly selected platform"
                )
            unfiltered = sorted(
                e.group
                for e in entries
                if e.name == request.name and not e.blockable and e.group != "vllm.endpoint_plugins"
            )
            if unfiltered:
                # One env var cannot reach a group the engine loads without
                # the allowlist — the truth gets a line instead of silence.
                # The endpoint group is absent on purpose: its plugins load
                # only when named, and the name was removed — nothing loads.
                reasons.append(
                    f"still loads via {', '.join(unfiltered)}; the engine "
                    f"loads that group without the allowlist"
                )
            if reasons:
                unreachable.append((request, " — ".join(reasons)))

    for key in sorted(set(feature_env) & MANAGED_KEYS):
        warnings.append(
            f"a feature tried to inject {key}; the engine-plugin gating "
            f"mechanism owns that key — overridden"
        )

    return GateReport(
        entries=entries,
        blocked=tuple(blocked),
        refused=tuple(refused),
        unblockable=tuple(unblockable),
        unknown=tuple(unknown),
        unreachable=tuple(unreachable),
        inject=inject,
        warnings=tuple(warnings),
    )
