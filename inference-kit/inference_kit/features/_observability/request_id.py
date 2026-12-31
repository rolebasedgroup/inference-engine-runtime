"""Write the client ``x-request-id`` header onto the engine's request root span.

The canonical attribute is ``io.rolebasedgroup.inference.request_id``. The
gateway's own root span gets ``x-request-id`` written by the gateway itself;
the engine's root span must read the header on its side, and this module is
that half.

Why a patch: SGLang v0.5.21's ``extract_trace_headers`` (observability/
trace.py) only extracts ``TRACE_HEADERS = ["traceparent", "tracestate"]``;
``x-request-id`` never reaches ``external_trace_header``, so the root span
cannot see the client request id. The ``x_request_id`` in the request_end log
is the engine's own rid, not the client header — the two must not be mixed.

Two AFTER hooks:

* **capture** runs after ``extract_trace_headers`` returns, reads
  ``x-request-id`` (case-insensitive) from the full request headers (the
  original mapping passed by the caller) and puts it into the returned dict,
  riding ``external_trace_header`` into ``TraceReqContext``.
* **write** runs after ``trace_req_start`` (sync and async), gated on
  ``module_name == "request"``, reads ``x-request-id`` from
  ``trace_ctx.external_trace_header`` and sets the root span attribute
  ``io.rolebasedgroup.inference.request_id``.

Why this is safe:

* ``trace_require_header`` gates on the ``traceparent`` key only
  (``_has_traceparent``); adding ``x-request-id`` to
  ``external_trace_header`` does not turn tracing on for headerless requests.
* The W3C ``TraceContextTextMapPropagator.extract`` reads only
  traceparent/tracestate and ignores ``x-request-id``; the remote trace
  context is unaffected.
* Request spans only: mooncake Sender / hicache / thread spans
  (module_name != "request") are untouched. Sync class reads
  ``self.module_name``, async class reads ``self._init_args["module_name"]``.
* The hook body swallows every exception: a failed attribute write must never
  take the engine down. Returning None keeps the original result (AFTER rule).
* Version probe: a missing target method / ``extract_trace_headers`` /
  HookRegistry reports not-applied with a reason instead of raising. A missing
  async class (older builds) is best-effort: only the sync class is hooked.
* Idempotent: a second apply finds its own marked hook.

Covers aggregated and PD-disaggregated serving alike: sgl-router forwards
``x-request-id`` (header_utils.rs ``should_forward_request_header``) and the
PD legs go through ``build_post_with_headers`` with the same allowlist, so
prefill and decode engines both see the client header.
"""

from __future__ import annotations

import importlib

from inference_kit.registry import ApplyResult, Context

_TRACE_MODULE = "sglang.srt.observability.trace"
CAPTURE_TARGET = "sglang.srt.observability.trace.extract_trace_headers"
TARGET = "sglang.srt.observability.trace.TraceReqContext.trace_req_start"
ASYNC_TARGET = "sglang.srt.observability.trace_async.TraceReqContextAsync.trace_req_start"

HEADER = "x-request-id"
ATTR = "io.rolebasedgroup.inference.request_id"


def _lookup_header(headers, key: str):
    """Case-insensitive lookup over a header mapping; None when absent/empty."""
    if not headers:
        return None
    try:
        for name, value in headers.items():
            if isinstance(name, str) and name.lower() == key:
                return value
    except Exception:  # noqa: BLE001 - a broken mapping must not kill the engine
        return None
    return None


def _module_name(trace_ctx):
    """Sync class exposes ``self.module_name``; the async class keeps it in
    ``self._init_args`` and has no direct attribute (v0.5.21)."""
    name = getattr(trace_ctx, "module_name", None)
    if name is None:
        init_args = getattr(trace_ctx, "_init_args", None)
        if isinstance(init_args, dict):
            name = init_args.get("module_name")
    return name


def _external_trace_header(trace_ctx):
    """Sync class exposes ``self.external_trace_header`` (trace.py:390); the async
    class keeps it only in ``self._init_args["external_trace_header"]`` with no
    direct attribute (trace_async.py:566). Async mode builds the request root span
    in the main process, so the write hook must read the async storage too."""
    header = getattr(trace_ctx, "external_trace_header", None)
    if header is None:
        init_args = getattr(trace_ctx, "_init_args", None)
        if isinstance(init_args, dict):
            header = init_args.get("external_trace_header")
    return header


def _make_capture_hook():
    """AFTER ``extract_trace_headers``: ride the client x-request-id along in the
    returned dict (→ external_trace_header). ``headers`` is the full request
    headers the call site passed in."""

    def capture_hook(result, headers):
        try:
            if isinstance(result, dict):
                value = _lookup_header(headers, HEADER)
                if value:
                    result[HEADER] = value
        except Exception:  # noqa: BLE001 - capture must never kill the engine
            pass
        return None

    capture_hook._ik_request_id_capture = True  # type: ignore[attr-defined]
    return capture_hook


def _make_write_hook():
    """AFTER ``trace_req_start`` (sync + async): write the canonical request_id
    attribute on the request root span."""

    def write_hook(result, trace_ctx, ts=None):
        try:
            if not getattr(trace_ctx, "tracing_enable", False):
                return None
            if _module_name(trace_ctx) != "request":
                return None
            span = getattr(trace_ctx, "root_span", None)
            if span is None:
                return None
            value = _lookup_header(_external_trace_header(trace_ctx), HEADER)
            if value:
                span.set_attribute(ATTR, value)
        except Exception:  # noqa: BLE001 - a broken span must not kill the engine
            pass
        return None

    write_hook._ik_request_id = True  # type: ignore[attr-defined]
    return write_hook


def _already_registered(hook_registry) -> bool:
    entries = getattr(hook_registry, "_hooks", {}).get(TARGET, ())
    return any(getattr(hook, "_ik_request_id", False) for _, hook, _ in entries)


def apply(ctx: Context) -> ApplyResult:
    try:
        trace_mod = importlib.import_module(_TRACE_MODULE)
        from sglang.srt.plugins.hook_registry import HookRegistry, HookType
    except ImportError as exc:
        return ApplyResult(applied=False, note=f"sglang not importable ({exc})")

    trace_cls = getattr(trace_mod, "TraceReqContext", None)
    if trace_cls is None or not callable(getattr(trace_cls, "trace_req_start", None)):
        return ApplyResult(
            applied=False,
            note="sglang version lacks TraceReqContext.trace_req_start",
        )
    if not callable(getattr(trace_mod, "extract_trace_headers", None)):
        return ApplyResult(applied=False, note="sglang version lacks extract_trace_headers")
    if not callable(getattr(HookRegistry, "register", None)) or not hasattr(HookRegistry, "_hooks"):
        return ApplyResult(applied=False, note="sglang version lacks HookRegistry")

    if _already_registered(HookRegistry):
        return ApplyResult(applied=True, note=f"already applied (AFTER hook on {TARGET})")

    HookRegistry.register(CAPTURE_TARGET, _make_capture_hook(), HookType.AFTER)
    write_hook = _make_write_hook()
    HookRegistry.register(TARGET, write_hook, HookType.AFTER)
    targets = [TARGET]

    # In async mode the root span is created in the main process by
    # TraceReqContextAsync, so it needs its own hook; without the
    # trace_async module (older builds) this is a best-effort skip and the
    # sync path still applies.
    try:
        from sglang.srt.observability.trace_async import TraceReqContextAsync
    except ImportError:
        TraceReqContextAsync = None
    if TraceReqContextAsync is not None and callable(
        getattr(TraceReqContextAsync, "trace_req_start", None)
    ):
        HookRegistry.register(ASYNC_TARGET, write_hook, HookType.AFTER)
        targets.append(ASYNC_TARGET)

    return ApplyResult(
        applied=True,
        note=(
            f"AFTER hook on {CAPTURE_TARGET} + {' + '.join(targets)} "
            f"(client x-request-id → root span {ATTR})"
        ),
        warnings=[
            "x-request-id rides external_trace_header; trace_require_header gates "
            "on traceparent only and the W3C propagator ignores it, so headerless "
            "requests stay gated and remote trace context is unchanged",
            "writes only module_name='request' root spans; mooncake/hicache/thread "
            "spans untouched; covers sync and async exporter",
        ],
    )
