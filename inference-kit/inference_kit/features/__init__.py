"""Built-in features.

Importing this package registers everything in it. The CLI and the engine
plugins do that explicitly, so ``import inference_kit`` on its own stays
side-effect free.
"""

from inference_kit.features import (
    access_log_filter,
    numa_affinity,
    observability,
    python_pipe_size,
)

__all__ = [
    "access_log_filter",
    "numa_affinity",
    "observability",
    "python_pipe_size",
]
