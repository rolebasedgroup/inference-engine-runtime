# SPDX-FileCopyrightText: Copyright (c) 2025 SGLang Team
# SPDX-License-Identifier: Apache-2.0

"""KV cache event batch schema (vendored decode-only mirror).

Vendored from SGLang v0.5.21 ``sglang.srt.disaggregation.kv_events``
(EventBatch / BlockStored / BlockRemoved / AllBlocksCleared), verified
against the live engine image 2026-11-25. This is the schema AUTHORITY
for the Patio KV observation plane: Patio's copy under
``src/patio/metrics/kv_events_schema.py`` must be synced verbatim from
here (see VENDOR.md for the upgrade flow).

Wire format (ZMQ PUB, three frames)::

    (topic bytes [default b""], seq int64 big-endian 8B, msgpack(EventBatch))

EventBatch is a positional array ``[ts, events, attn_dp_rank]``. Each
event is a tagged msgpack map (``type`` = class name, optional fields
left at None are omitted) — the same encoding convention vLLM uses, so
one consumer code path decodes both engines.

Unlike ForwardPassMetrics there is NO version field: an unknown event
type fails tagged-union decoding, which decode() reports as None so the
caller counts it (never silently drops, never crashes). The raw bytes
are relayed untouched regardless of decode outcome.
"""

from __future__ import annotations

import logging
from typing import Optional, Union

import msgspec

logger = logging.getLogger(__name__)


class BlockStored(
    msgspec.Struct,
    omit_defaults=True,  # type: ignore[call-arg]
    gc=False,
    tag=True,
):
    block_hashes: list[int]
    parent_block_hash: Optional[int]
    token_ids: list[int]
    block_size: int
    lora_id: Optional[int]
    medium: Optional[str] = None
    cache_salt: Optional[str] = None
    session_id: Optional[str] = None


class BlockRemoved(
    msgspec.Struct,
    omit_defaults=True,  # type: ignore[call-arg]
    gc=False,
    tag=True,
):
    block_hashes: list[int]
    medium: Optional[str] = None


class AllBlocksCleared(
    msgspec.Struct,
    omit_defaults=True,  # type: ignore[call-arg]
    gc=False,
    tag=True,
):
    pass


KVCacheEvent = Union[BlockStored, BlockRemoved, AllBlocksCleared]


class EventBatch(
    msgspec.Struct,
    array_like=True,  # type: ignore[call-arg]
    gc=False,
):
    ts: float
    events: list[KVCacheEvent]
    attn_dp_rank: Optional[int] = None


_encoder = msgspec.msgpack.Encoder()
_decoder = msgspec.msgpack.Decoder(EventBatch)


def encode(batch: EventBatch) -> bytes:
    return _encoder.encode(batch)


def decode(data: bytes) -> EventBatch | None:
    """Decode an EventBatch payload, returning None on any failure.

    Returns None (and logs a warning) for undecodable payloads or event
    types this schema does not know, so callers count and skip without
    crashing. There is no version field to check (see module docstring).
    """
    try:
        return _decoder.decode(data)
    except Exception:
        logger.warning("Failed to decode KV EventBatch payload, skipping")
        return None
