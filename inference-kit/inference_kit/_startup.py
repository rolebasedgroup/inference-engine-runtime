"""Process-start bootstrap: carries the thread-span name strip into spawned children.

Why it is needed: with ``SGLANG_TRACE_ASYNC=1`` SGLang captures thread child
spans (Tokenizer/Scheduler) in the workers and replays them in a
``multiprocessing.Process`` (spawn — ``engine.py`` forces
``set_start_method("spawn")``) called the trace exporter. The exporter calls
``process_tracing_init`` to build its provider but never ``load_plugins()``,
so the in-process half of ``observability`` does not run there and the
``TracerProvider.__init__`` wrap (the seam trace_sampler and the strip
processor share) never reaches it; thread span names keep their
``(host:… | pid:…)`` suffix. Root span renames are unaffected (root spans are
created in the main process).

Delivery: the wheel root carries a ``sitecustomize.py`` that lands on
``PYTHONPATH=/opt/inference-kit``, so Python's ``site.py`` imports it at the
start of *every* process (spawn children inherit the env and the PYTHONPATH).
It runs before any sglang import or provider construction, so a
``TracerProvider.__init__`` wrap made here is in place for the exporter's
later provider construction.

Rules:

* **Strict gate**: act only when the process chain was launched by the wrapper
  (``IK_WRAPPED`` + the ``IK_ENGINE`` name it stamped) and the ``observability``
  feature is enabled with its trace signal on (``registry.decide`` — honouring
  IK_<NAME> / IK_ALL / IK_SCENARIO and the config file, the same inputs the
  engine plugin path uses); an engine that ignores inference-kit stays
  byte-identical.
* **Never raise**: a startup hook failure would take every python process down.
* **Chain, never shadow**: ``sitecustomize`` is a global name and this file
  hides the distribution's own hook (e.g. Ubuntu apport), so the next
  ``sitecustomize`` on sys.path is loaded in every case to keep its behaviour.
* Idempotent: the same wrap marker as the in-process half
  (``_ik_span_semconv_strip``) means repeated calls add one processor.
"""

from __future__ import annotations

import importlib
import os
from collections.abc import Mapping

FEATURE = "observability"
TRACE_SIGNAL = "trace"


def maybe_register_strip(env: Mapping[str, str], engine: str | None = None) -> bool:
    """Install the host|pid strip processor when the gate passes; whether it did.

    Never raises."""
    try:
        from inference_kit import registry

        # Gate before importing features: an engine that ignores inference-kit
        # must not even pay the feature-registration side effect at startup.
        if not registry.is_wrapped(env):
            return False

        from inference_kit import (
            config_file,
            features,  # noqa: F401  (registers features)
        )
        from inference_kit.features import observability

        target_engine = engine if engine is not None else env.get(registry.ENGINE_VAR)
        if not target_engine:
            return False
        # Same inputs as runtime.apply_all: file config merged over the
        # process env, then the effective dial so a scenario's verified
        # level counts here too.
        env = config_file.merged(env, quiet=True)
        feature = registry._REGISTRY.get(FEATURE)
        if feature is None or not observability.signal_on(env, TRACE_SIGNAL):
            return False
        resolution = registry.resolve_scenario(env, target_engine)
        decision = registry.decide(
            feature,
            target_engine,
            registry.effective_level(env, resolution.scenario),
            env,
            resolution.scenario,
        )
        if not decision.enabled:
            return False

        from inference_kit.features._observability import span_semconv

        span_semconv._register_strip_processor()
        sdk = importlib.import_module("opentelemetry.sdk.trace")
        return bool(getattr(sdk.TracerProvider.__init__, "_ik_span_semconv_strip", False))
    except Exception:  # noqa: BLE001 - a startup hook must never break the process
        return False


def chain_next_sitecustomize(this_file: str) -> None:
    """Load the next ``sitecustomize.py`` on sys.path (skipping this file) so we
    do not suppress the distro's own startup hook. Never raises."""
    try:
        import importlib.util
        import sys

        this = os.path.abspath(this_file)
        for entry in sys.path:
            candidate = os.path.join(entry, "sitecustomize.py")
            if not os.path.isfile(candidate):
                continue
            if os.path.abspath(candidate) == this:
                continue
            spec = importlib.util.spec_from_file_location("_ik_sitecustomize_next", candidate)
            if spec is None or spec.loader is None:
                return
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return
    except Exception:  # noqa: BLE001 - chaining must never break startup
        pass


def run(this_file: str) -> None:
    """Entry point called by the wheel-root sitecustomize.py."""
    maybe_register_strip(os.environ)
    chain_next_sitecustomize(this_file)
