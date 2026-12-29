"""``sglang.srt.plugins`` entry point — loads inference-kit inside SGLang.

SGLang discovers this through setuptools entry points once the wheel is
installed and calls ``register()`` in every process it starts — the
launcher process early enough to precede ``prepare_server_args`` and every
``proc.start()``, and each scheduler subprocess before ``Scheduler`` is
constructed. In-process features get exactly one chance per process.

If ``IK_ALL`` and every ``IK_<NAME>`` switch is unset, this prints nothing
and patches nothing: an engine that ignores inference-kit must stay
byte-identical to one where it was never installed.

External feature plugins (``IK_FEATURE_DIR``) are imported here as well —
after the wrapper gate, before ``apply_all`` — so an external feature's
``apply`` half runs in every engine process exactly like a built-in's. The
same directories the launcher loaded, imported again in this process.

Users can scope us out with ``SGLANG_PLUGINS`` (SGLang's own whitelist)
without touching inference-kit configuration.
"""

from __future__ import annotations

import os
import sys

from inference_kit import feature_loader, registry, runtime
from inference_kit import features as _features  # noqa: F401  (registers features)
from inference_kit.engines import SGLANG


def register() -> None:
    env = os.environ
    if registry.is_wrapped(env):
        # Load failures stay silent here: the launcher's Feature Summary
        # already reported them (same stderr), and a scheduler x N process
        # tree must not repeat one line per process.
        feature_loader.load(env)
    report = runtime.apply_all(SGLANG)
    text = runtime.render(report)
    if text:
        sys.stderr.write(text)
        sys.stderr.flush()
