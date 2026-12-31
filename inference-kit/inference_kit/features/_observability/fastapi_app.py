"""The HTTP app SGLang has already built by the time plugins load.

``sglang.srt.entrypoints.http_server`` creates its module-level ``app`` at
import time, and ``load_plugins()`` runs later (inside ``Engine.__init__``),
so a ``FastAPI.__init__`` wrapper installed by a plugin never sees that app.
FastAPI's NativeTelemetry keeps a reference to the app's ``_telemetry`` dict
and re-reads it on every request (``enabled()`` and ``exclude``), so patching
the dict in place takes effect without rebuilding the app.

Since v0.5.22 SGLang passes ``fastapi_telemetry_disabled_kwargs()`` at
construction (all three signals False); older versions pass nothing and get
FastAPI's defaults (all True). The two shapes are told apart by
:func:`engine_disabled_everything`.
"""

from __future__ import annotations

import sys

HTTP_SERVER_MODULE = "sglang.srt.entrypoints.http_server"
FLAGS = ("tracing", "metrics", "logs")


def engine_telemetry():
    """``app._telemetry`` of an already-imported SGLang http_server, else None.

    Only an imported module is looked at: importing http_server from a
    scheduler subprocess would build a second HTTP app there.
    """
    http_server = sys.modules.get(HTTP_SERVER_MODULE)
    app = getattr(http_server, "app", None)
    telemetry = getattr(app, "_telemetry", None)
    return telemetry if isinstance(telemetry, dict) else None


def engine_disabled_everything(telemetry) -> bool:
    """True for the config SGLang >= v0.5.22 builds (every native signal off).

    A config that lacks one of the flags is not that shape: nothing is
    assumed about the missing signal.
    """
    return all(flag in telemetry and not telemetry[flag] for flag in FLAGS)


def re_enable(telemetry) -> None:
    """Turn the three native signals back on (FastAPI's own defaults)."""
    telemetry.update({flag: True for flag in FLAGS})


def chain_exclude(telemetry, skip, marker: str):
    """Make ``skip`` part of the live ``exclude`` chain, tagged with ``marker``.

    Returns False when the marker is already in the chain (nothing to do).
    A user exclude is kept ahead of ours; markers of earlier IK links are
    inherited so the other IK mode can recognise its own link.
    """
    previous = telemetry.get("exclude")
    markers = frozenset(getattr(previous, "_ik_markers", ()))
    if marker in markers:
        return False

    def exclude(scope):
        if previous is not None and previous(scope):
            return True
        return skip(scope)

    exclude._ik_markers = markers | {marker}
    telemetry["exclude"] = exclude
    return True
