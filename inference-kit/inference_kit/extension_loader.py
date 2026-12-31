"""External extensions — the registry's second import source.

``IK_EXTENSION_DIR`` (``os.pathsep``-separated absolute paths) points at
directories whose top-level modules contribute to the registry exactly the
way built-in ones do: ``inference_kit.registry.register(...)`` and/or
``define_scenario(...)`` at import time (a presets-only module registers
scenarios alone). Both activation paths call :func:`load` — the launcher
after engine detection, the engine plugin (``plugins/sglang.py``) after the
wrapper gate — so an extension's ``plan`` and ``apply`` halves see the same
registry in every process of the launch.

Nothing here decides anything: loading is discovery plus bookkeeping, and
the shared gate chain (switch → engine → level) treats external and
built-in features identically.

Failure discipline mirrors the framework's: one bad module never stops
the next, every failure is recorded with its reason for the Summary, and
a module that registers neither features nor scenarios is itself a
failure — a top-level entry must be an extension, not a helper, because
a silently no-op file is indistinguishable from a lost optimization.

Trust model: extension code runs in the launcher and in every engine
process. ``IK_EXTENSION_DIR`` is deployment configuration on par with
``pip install`` — not a security boundary.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import count

from inference_kit import registry

#: Directories to scan for external extensions; ``os.pathsep``-separated
#: absolute paths. Unset or blank means zero discovery: inference-kit
#: behaves exactly as if the mechanism did not exist.
EXTENSION_DIR_VAR = "IK_EXTENSION_DIR"


@dataclass(frozen=True)
class LoadedExtension:
    path: str
    features: tuple
    """Names this module registered (registry snapshot diff)."""


@dataclass(frozen=True)
class ExtensionFailure:
    path: str
    error: str
    """One-line reason; multi-line exception text is collapsed."""


@dataclass(frozen=True)
class ExtensionReport:
    dirs: tuple
    """Normalized directories from the var, in order — the user's config."""

    loaded: tuple
    failures: tuple

    @property
    def provenance(self) -> dict:
        """Feature name → extension file path, for Summary annotation."""
        return {name: p.path for p in self.loaded for name in p.features}


#: Process-lifetime cache. ``IK_EXTENSION_DIR`` is inherited unchanged through
#: the whole process tree, so the first load is the only one that matters;
#: the engine calls its plugin entry point more than once per process
#: (launch_server and _launch_subprocesses both do), and re-importing
#: would double-register.
_cache = None

_name_seq = count()


def _reset() -> None:
    """Test seam only: forget the cached report (see tests/test_extension_loader.py)."""
    global _cache
    _cache = None


def load(env: Mapping[str, str]) -> ExtensionReport:
    """Import every extension under ``IK_EXTENSION_DIR``; idempotent per process."""
    global _cache
    if _cache is None:
        _cache = _load(env)
    return _cache


def _parse_dirs(raw: str) -> tuple[str, ...]:
    """Split the var, strip blanks, normalize, drop duplicates, preserve order.

    Normalizing here — not at report time — keeps ``ExtensionReport.dirs`` in
    lockstep with the discovery paths, so the Summary's per-directory
    accounting can match extensions back to their directory.
    """
    dirs = []
    for entry in raw.split(os.pathsep):
        entry = entry.strip()
        if not entry:
            continue
        entry = os.path.normpath(entry)
        if entry not in dirs:
            dirs.append(entry)
    return tuple(dirs)


def _discover(directory: str) -> tuple[str, ...]:
    """Extension entries in ``directory``: top-level ``*.py`` files and packages.

    Sorted by name for deterministic registration (and injection) order.
    ``_``/``.``-prefixed entries are skipped — that is where helpers and
    data files live; directories without ``__init__.py`` are not packages
    and are ignored.
    """
    entries = []
    for name in sorted(os.listdir(directory)):
        if name.startswith(("_", ".")):
            continue
        path = os.path.join(directory, name)
        if (
            name.endswith(".py")
            and os.path.isfile(path)
            or os.path.isdir(path)
            and os.path.isfile(os.path.join(path, "__init__.py"))
        ):
            entries.append(path)
    return tuple(entries)


def _import_entry(path: str) -> None:
    """Import one extension entry under a synthetic name.

    The extension directory is deliberately never added to ``sys.path`` — an
    extension file named ``sglang.py`` must not be able to shadow the real
    package. The synthetic module name keeps every import isolated while
    packages still work (``submodule_search_locations`` feeds relative
    imports, and the name is registered in ``sys.modules`` so lazy
    ``from . import x`` keeps working after load).
    """
    stem = os.path.splitext(os.path.basename(path))[0]
    name = f"_ik_plugin_{next(_name_seq)}_{stem}"
    if os.path.isdir(path):
        spec = importlib.util.spec_from_file_location(
            name,
            os.path.join(path, "__init__.py"),
            submodule_search_locations=[path],
        )
    else:
        spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:  # pragma: no cover - unreadable entry
        raise ImportError(f"cannot build an import spec for {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]  # a half-initialized module must not linger
        raise


def _one_line(exc: BaseException) -> str:
    text = " ".join(str(exc).split()) or type(exc).__name__
    return f"{type(exc).__name__}: {text}"


def _load(env: Mapping[str, str]) -> ExtensionReport:
    raw = env.get(EXTENSION_DIR_VAR, "")
    dirs = _parse_dirs(raw) if raw.strip() else ()
    loaded: list[LoadedExtension] = []
    failures: list[ExtensionFailure] = []

    for directory in dirs:
        if not os.path.isabs(directory):
            failures.append(ExtensionFailure(directory, "not an absolute path"))
            continue
        if not os.path.isdir(directory):
            failures.append(ExtensionFailure(directory, "not a directory"))
            continue
        try:
            entries = _discover(directory)
        except OSError as exc:
            # isdir can pass while listing still fails (permissions on a
            # shared cluster, a race with a volume mount). Discovery sits
            # inside the failure net for the same reason imports do: the
            # launcher must never die on a bad extension directory.
            failures.append(ExtensionFailure(directory, _one_line(exc)))
            continue
        for entry in entries:
            before = {f.name for f in registry.registered()}
            before_scenarios = {s.name for s in registry.scenarios()}
            try:
                _import_entry(entry)
            except Exception as exc:  # noqa: BLE001 - one extension never stops the next
                # Atomicity: the module may have registered features and/or
                # scenarios before raising. Key-level rollback is exact —
                # register()/define_scenario() refuse duplicates, so every
                # new key was introduced by this import (spec §3.1).
                for f in registry.registered():
                    if f.name not in before:
                        registry.unregister(f.name)
                for s in registry.scenarios():
                    if s.name not in before_scenarios:
                        registry.undefine_scenario(s.name)
                failures.append(ExtensionFailure(entry, _one_line(exc)))
                continue
            new = tuple(f.name for f in registry.registered() if f.name not in before)
            new_scenarios = tuple(
                s.name for s in registry.scenarios() if s.name not in before_scenarios
            )
            if not new and not new_scenarios:
                failures.append(
                    ExtensionFailure(
                        entry,
                        "registered no features or scenarios (top-level "
                        "entries must be extensions, not helpers)",
                    )
                )
                continue
            loaded.append(LoadedExtension(path=entry, features=new))

    return ExtensionReport(
        dirs=dirs,
        loaded=tuple(loaded),
        failures=tuple(failures),
    )
