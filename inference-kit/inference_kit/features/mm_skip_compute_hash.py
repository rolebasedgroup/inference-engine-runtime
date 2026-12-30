"""Pin the sglang Envs *default* for ``SGLANG_MM_SKIP_COMPUTE_HASH`` to True.

Why this exists: computing a content hash over a multimodal feature (large
image/video tensors) is a per-item CPU cost paid on the tokenizer's event
loop; skipping it trades that cost away for giving up multimodal cache
reuse — every item gets a fresh identity, so processor/radix caches cannot
match across requests. A one-shot or embedded workload (Ray, batch scoring)
rarely reuses items and pays the hash for nothing; a serving workload with
repeated inputs should leave this off. That is a real trade-off, hence O2.

Why the default slot and not ``os.environ``: sglang's ``EnvField.get()``
reads the environment first and consults ``field.default`` only when the
variable is unset (``sglang/srt/environ.py``), so pinning the default gives
a user-set ``SGLANG_MM_SKIP_COMPUTE_HASH`` structural priority — the feature
cannot lose that race, no guard to get right — and leaves ``ps``/env dumps
honest (``is_set()`` stays False). This is the seam for embedding SGLang
without the launcher (Ray engines): the in-process plugin channel is the
only channel there, and this variable qualifies because both of its
consumers read it at request time, well after plugin registration
(``multimodal/processors/hash_executor.py``, ``multimodal/cache/identity.py``).
Each engine process (spawned schedulers included) re-registers and re-pins.

Verified against upstream ``main``: the field is ``EnvBool(False)`` in the
Envs registry with a plain (non-callable) default. The ``getattr`` guard
covers a future rename/move — a missing field degrades to not-applied, never
to a crash inside the engine.
"""

from __future__ import annotations

from inference_kit import registry
from inference_kit.engines import SGLANG
from inference_kit.registry import ApplyResult, Context

NAME = "mm_skip_compute_hash"

#: The sglang Envs field this feature pins. Never written to os.environ.
FIELD = "SGLANG_MM_SKIP_COMPUTE_HASH"


def apply(ctx: Context) -> ApplyResult:
    try:
        from sglang.srt.environ import envs
    except ImportError:
        return ApplyResult(applied=False, note="sglang.srt.environ is not importable")

    field = getattr(envs, FIELD, None)
    if field is None:
        return ApplyResult(
            applied=False,
            note=f"{FIELD} is absent from this sglang's Envs registry",
        )

    if field.is_set():
        return ApplyResult(
            applied=False,
            note=f"user set {FIELD}; left untouched",
        )

    field.default = True
    return ApplyResult(
        applied=True,
        note=f"{FIELD} default pinned to True (env unset; os.environ untouched)",
    )


FEATURE = registry.register(
    NAME,
    level=2,  # O2: saves per-item hash CPU but gives up multimodal cache reuse
    engines=(SGLANG,),
    apply=apply,
)
