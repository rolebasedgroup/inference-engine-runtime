"""Dependency probe — does this environment have what a feature needs?

A feature declares the packages its engine must be able to import
(``Feature.requires``: import name -> pip install spec); this module answers
whether the current interpreter can find them. The launcher consults it
before a feature injects anything, so an image missing a package yields a
skip with an install hint instead of an engine that dies on startup.

Presence only, and nothing is imported — not even the parent packages of a
dotted name. ``find_spec("a.b")`` imports ``a`` to read its ``__path__``,
which would run engine code inside the launcher (``inference_kit/__init__``:
it never imports the engine) and report a broken parent as a missing
package. :func:`locate` walks the package tree instead. The probe never
raises, and a name is reported missing whenever lookup cannot find it —
including names that only exist once a parent's ``__init__`` has run (a
dynamically built ``__path__``, or a ``sys.modules`` alias such as
``os.path``). The launcher must stay free of those imports, so skipping
the feature is the accepted cost of that blind spot.
"""

from __future__ import annotations

import shlex
import sys
from collections.abc import Mapping, Sequence
from importlib.machinery import ModuleSpec
from importlib.util import find_spec


def locate(name: str) -> ModuleSpec | None:
    """The spec for ``name``, or None if this interpreter cannot find it.

    Each parent package is only located; its ``submodule_search_locations``
    (the ``__path__`` a real import would read) is handed to the next
    lookup, so no ``__init__`` ever runs.
    """
    parts = name.split(".")
    spec = find_spec(parts[0])
    for depth in range(1, len(parts)):
        if spec is None or spec.submodule_search_locations is None:
            return None
        spec = _find_under(".".join(parts[: depth + 1]), list(spec.submodule_search_locations))
    return spec


def _find_under(name: str, locations: Sequence[str]) -> ModuleSpec | None:
    """``PathFinder.find_spec(name, locations)``, minus one dependency.

    PathFinder answers a namespace-package child with a ``_NamespacePath``,
    whose construction reads the parent's ``__path__`` from ``sys.modules`` —
    the parent import this module must avoid. So the entries are searched
    here, and a namespace package's portions are collected across all of them.
    """
    portions: list[str] = []
    for entry in locations:
        if not isinstance(entry, str):
            continue
        finder = None
        for hook in sys.path_hooks:
            try:
                finder = hook(entry)
            except ImportError:
                continue
            if finder is not None:
                break
        if finder is None:
            continue
        spec = finder.find_spec(name)
        if spec is None:
            continue
        if spec.loader is not None:
            return spec
        portions.extend(spec.submodule_search_locations or ())
    if not portions:
        return None
    spec = ModuleSpec(name, None, is_package=True)
    spec.submodule_search_locations = portions
    return spec


def missing(requires: Mapping[str, str]) -> dict[str, str]:
    """The entries of ``requires`` this environment cannot import."""
    absent: dict[str, str] = {}
    for name, spec in requires.items():
        try:
            found = locate(name) is not None
        except Exception:  # noqa: BLE001 - a failed probe means "not importable"
            found = False
        if not found:
            absent[name] = spec
    return absent


def describe(absent: Mapping[str, str]) -> str:
    """One line naming what is missing and how to install it; ``""`` if nothing is."""
    if not absent:
        return ""
    modules: dict[str, list[str]] = {}
    for name, spec in absent.items():
        modules.setdefault(spec, []).append(name)
    found = "; ".join(
        f"{spec} not installed ({', '.join(names)})" for spec, names in modules.items()
    )
    return found + "; pip install " + " ".join(shlex.quote(s) for s in modules)
