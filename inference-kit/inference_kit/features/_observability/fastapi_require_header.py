"""No FastAPI native telemetry for requests without a ``traceparent`` header.

Why it is needed: ``trace_require_header`` gates only SGLang's
``TraceReqContext*`` (the request span tree). FastAPI >= 0.142 ships native
telemetry (an HTTP span plus fastapi.dependencies/endpoint/serialization
operation spans) on a separate path: the POST root of a headerless request is
still exported in full by the root sampler and shows up in the backend as a
4-span orphan trace.

Mechanism: chain an exclude hook into the app's ``_telemetry["exclude"]``
(FastAPI's documented extension point: it receives the ASGI scope and
returning True skips all telemetry for that request). NativeTelemetry holds
the same dict and reads it per request (telemetry/_asgi.py), so the hook can
be injected after construction. Two apps get it: SGLang's module-level HTTP
app, which is already built when plugins load (``fastapi_app.engine_telemetry``),
and every app built later through a wrapped ``FastAPI.__init__``. Since
v0.5.22 SGLang constructs its app with every native signal off
(``fastapi_telemetry_disabled_kwargs()``); those flags are turned back on so
``header`` yields the same request spans on every engine version. A
user-provided exclude is kept as an OR chain. Headerless means: no
``traceparent`` key in headers, or a blank value; non-http/websocket scopes
(e.g. lifespan) pass through.

Known side effect: exclude skips the whole request telemetry — headerless
requests lose FastAPI's native HTTP metrics (http.server.request.duration)
and error logs too, and the span noise of probe endpoints (/health and other
headerless GETs) disappears with them. SGLang's own Prometheus /metrics are
unaffected. Requests with the header are unaffected; flags=00/01 stay with
the SDK sampler.
"""

from __future__ import annotations

import functools
import importlib
import inspect

from inference_kit.features._observability import fastapi_app
from inference_kit.registry import ApplyResult, Context

_APPLICATIONS_MODULE = "fastapi.applications"
_MARKER = "require_header"


def _headerless(scope) -> bool:
    if scope.get("type") not in ("http", "websocket"):
        return False
    for name, value in scope.get("headers") or ():
        if name.lower() == b"traceparent" and value.strip():
            return False
    return True


def _gate(telemetry) -> bool:
    """Chain the headerless exclude into one live telemetry config."""
    if not fastapi_app.chain_exclude(telemetry, _headerless, _MARKER):
        return False
    if fastapi_app.engine_disabled_everything(telemetry):
        # SGLang >= v0.5.22 turned every native signal off at construction;
        # FastAPI re-reads the flags per request, so header mode turns them
        # back on and relies on the exclude for headerless requests.
        fastapi_app.re_enable(telemetry)
    return True


def apply(ctx: Context) -> ApplyResult:
    try:
        applications = importlib.import_module(_APPLICATIONS_MODULE)
    except ImportError as exc:
        return ApplyResult(applied=False, note=f"fastapi unavailable ({exc})")

    cls = getattr(applications, "FastAPI", None)
    if cls is None:
        return ApplyResult(applied=False, note=f"{_APPLICATIONS_MODULE}.FastAPI not found")

    # Probe before promising: native telemetry is a 0.142+ constructor
    # parameter; an older FastAPI has nothing to gate and must report
    # not-applied rather than be patched blindly.
    if "telemetry" not in inspect.signature(cls.__init__).parameters:
        return ApplyResult(
            applied=False,
            note="FastAPI.__init__ has no telemetry parameter (native telemetry absent)",
        )

    notes = []
    built = fastapi_app.engine_telemetry()
    if built is not None and _gate(built):
        notes.append("sglang's running HTTP app gated in place")
    if not getattr(cls.__init__, "_ik_fastapi_require_header", False):
        original = cls.__init__

        @functools.wraps(original)
        def gated_init(self, *args, **kwargs):
            original(self, *args, **kwargs)
            telemetry = getattr(self, "_telemetry", None)
            if isinstance(telemetry, dict) and "exclude" in telemetry:
                _gate(telemetry)

        gated_init._ik_fastapi_require_header = True
        cls.__init__ = gated_init
        notes.append("exclude hook injected for apps built later")

    return ApplyResult(
        applied=True,
        note="; ".join(notes)
        or "FastAPI telemetry requires a traceparent header (already applied)",
        warnings=[
            "headerless requests lose FastAPI-native HTTP metrics and error logs too "
            "(exclude skips all per-request telemetry); probe endpoints go silent"
        ],
    )
