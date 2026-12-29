"""Engine detection from the wrapped command.

Deliberately narrow: it recognizes the documented launch forms and returns
``None`` for anything else. ``None`` means "pass the command through
untouched", so a wrapper script, a shell ``-c``, or an engine we have not
taught it about all degrade to a plain exec rather than a wrong injection.
"""

from __future__ import annotations

import os
from collections.abc import Sequence

SGLANG = "sglang"
VLLM = "vllm"

#: Console-script name -> engine.
_PROGRAMS = {"sglang": SGLANG, "vllm": VLLM}

#: Top-level module name (from ``python -m <module>``) -> engine.
_MODULE_ROOTS = {"sglang": SGLANG, "vllm": VLLM}


def _module_after_dash_m(argv: Sequence[str]) -> str | None:
    for index, arg in enumerate(argv):
        if arg == "-m":
            following = argv[index + 1 :]
            return following[0] if following else None
        if arg.startswith("-m") and len(arg) > 2:  # python -msglang.launch_server
            return arg[2:]
    return None


def detect(argv: Sequence[str]) -> str | None:
    """Identify the engine, or ``None`` when the command is unrecognized.

    Recognized forms::

        sglang serve ...                              -> "sglang"
        vllm serve ...                                -> "vllm"
        python -m sglang.launch_server ...            -> "sglang"
        python3 -m vllm.entrypoints.openai.api_server -> "vllm"
    """
    if not argv:
        return None

    program = os.path.basename(argv[0])
    engine = _PROGRAMS.get(program)
    if engine is not None:
        return engine

    # Only trust ``-m`` when the program really is an interpreter; other tools
    # use ``-m`` for unrelated meanings.
    if program.startswith(("python", "pypy")):
        module = _module_after_dash_m(argv)
        if module:
            return _MODULE_ROOTS.get(module.split(".", 1)[0])

    return None


def installed_version(engine: str) -> str | None:
    """The installed engine's version, without importing it.

    ``None`` when the engine is absent from this environment or its metadata
    cannot be read — callers treat that as "unknown", never as a failure.
    """
    from importlib.metadata import version

    # Broken dist-info can raise anything at all, and this runs inside the
    # launcher where a failed version probe must never abort engine startup
    # (spec'd by test_broken_metadata_is_none_not_an_error).
    try:
        return version(engine)
    except Exception:  # noqa: BLE001
        return None
