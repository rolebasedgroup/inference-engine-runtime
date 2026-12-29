"""inferenceKit — non-intrusive, tiered optimization kit for LLM inference engines.

The launcher wraps an engine command, computes env/argv deltas from the enabled
features, prints a Feature Summary, and ``execvpe``s the engine. It never
imports the engine; the contract is argv and env only.

Features are opt-in: with ``IK_ALL`` unset no feature runs and the launcher
execs the wrapped command unchanged. Not published to PyPI — install from the
repository (``pip install .``) or copy the package into your image.
"""

from importlib import metadata

from inference_kit.registry import (
    ConfigError,
    Context,
    Feature,
    Injection,
    SkipFeature,
    register,
)

__version__ = metadata.version("inference-kit")

__all__ = [
    "ConfigError",
    "Context",
    "Feature",
    "Injection",
    "SkipFeature",
    "__version__",
    "register",
]
