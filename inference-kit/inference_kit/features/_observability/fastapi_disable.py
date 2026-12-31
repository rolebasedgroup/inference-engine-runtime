"""Turn FastAPI >= 0.142 native telemetry off entirely — zero HTTP-layer spans.

Why it is needed: bare SGLang accepts requests over a FastAPI HTTP entry
point, and FastAPI 0.142+ produces native telemetry per request: one SERVER
span (``POST /v1/chat/completions``) plus three INTERNAL operation spans
(``fastapi.dependencies/endpoint/serialization``). These are HTTP-framework
noise: the engine's own ``sglang server`` span tree (the ``chat {model}``
root + Tokenizer/Scheduler/prefill/decode) uses a separate tracer whose root
span attaches to the client traceparent directly via
``extract_trace_headers(request.headers)`` (tokenizer_manager.py) and has no
parent/child relation with the FastAPI telemetry. A worker that receives
requests over a TCP request plane instead of FastAPI HTTP has no such layer.
This module removes the FastAPI framework layer so the request span tree
matches that worker's: engine-semantic spans only.

Mechanism: chain an exclude hook into the app's ``_telemetry["exclude"]``
(FastAPI's documented extension point: it receives the ASGI scope and
returning True skips all telemetry for that request). Same mechanism as
fastapi_require_header; the difference is the predicate: this one returns
True for every http/websocket scope regardless of traceparent, and lets
non-http/websocket scopes (e.g. lifespan) through. Two apps get it: SGLang's
module-level HTTP app, which is already built when plugins load
(``fastapi_app.engine_telemetry``), and every app built later through a
wrapped ``FastAPI.__init__``. Since v0.5.22 SGLang constructs its app with
every native signal already off; the running app needs no hook and is reported as
such. A user exclude is kept as an OR chain; when both modules are applied
the chain still skips all http scopes.

Known side effect: exclude skips the whole request telemetry — FastAPI's
native HTTP metrics (http.server.request.duration) and error logs go too.
SGLang's own Prometheus /metrics (sglang:*) are unaffected; gateway-side
metrics are derived by the collector's spanmetrics from engine spans and do
not depend on FastAPI HTTP metrics. The engine span tree, the single trace
and trace_id propagation are unaffected (separate tracer + header extraction).
"""

from __future__ import annotations

import functools
import importlib
import inspect

from inference_kit.features._observability import fastapi_app
from inference_kit.registry import ApplyResult, Context

_APPLICATIONS_MODULE = "fastapi.applications"
_MARKER = "disable"


def _is_request(scope) -> bool:
    return scope.get("type") in ("http", "websocket")


def _gate(telemetry) -> bool:
    """Chain the all-requests exclude into one live telemetry config."""
    return fastapi_app.chain_exclude(telemetry, _is_request, _MARKER)


def apply(ctx: Context) -> ApplyResult:
    try:
        applications = importlib.import_module(_APPLICATIONS_MODULE)
    except ImportError as exc:
        return ApplyResult(applied=False, note=f"fastapi unavailable ({exc})")

    cls = getattr(applications, "FastAPI", None)
    if cls is None:
        return ApplyResult(applied=False, note=f"{_APPLICATIONS_MODULE}.FastAPI not found")

    # Probe before promising: native telemetry is a 0.142+ constructor
    # parameter; an older FastAPI has nothing to turn off and must report
    # not-applied rather than be patched blindly.
    if "telemetry" not in inspect.signature(cls.__init__).parameters:
        return ApplyResult(
            applied=False,
            note="FastAPI.__init__ has no telemetry parameter (native telemetry absent)",
        )

    notes = []
    built = fastapi_app.engine_telemetry()
    if built is not None:
        if fastapi_app.engine_disabled_everything(built):
            notes.append("sglang already disables telemetry on its running HTTP app")
        elif _gate(built):
            notes.append("sglang's running HTTP app gated in place")
    if not getattr(cls.__init__, "_ik_fastapi_disable", False):
        original = cls.__init__

        @functools.wraps(original)
        def gated_init(self, *args, **kwargs):
            original(self, *args, **kwargs)
            telemetry = getattr(self, "_telemetry", None)
            if isinstance(telemetry, dict) and "exclude" in telemetry:
                _gate(telemetry)

        gated_init._ik_fastapi_disable = True
        cls.__init__ = gated_init
        notes.append("exclude hook injected for apps built later")

    return ApplyResult(
        applied=True,
        note="; ".join(notes)
        or "FastAPI native telemetry disabled for all requests (already applied)",
        warnings=[
            "all requests lose FastAPI-native HTTP metrics and error logs too "
            "(exclude skips all per-request telemetry); engine sglang span tree "
            "and SGLang Prometheus /metrics are unaffected"
        ],
    )
