"""Building blocks of the ``observability`` feature, not features themselves.

Each module owns one hook family (``apply(ctx) -> ApplyResult``) or one launch
flag group (``signals``); ``inference_kit.features.observability`` decides which
ones run for the enabled signals and merges their reports. Nothing here
registers with the registry on import.
"""
