"""``sglang.srt.plugins`` entry point — loads inference-kit inside SGLang.

SGLang discovers this through setuptools entry points once the wheel is
installed and calls ``register()`` in every process it starts — the
launcher process early enough to precede ``prepare_server_args`` and every
``proc.start()``, and each scheduler subprocess before ``Scheduler`` is
constructed. In-process features get exactly one chance per process.

If ``IK_ALL`` and every ``IK_<NAME>`` switch is unset, this prints nothing
and patches nothing: an engine that ignores inference-kit must stay
byte-identical to one where it was never installed. An unknown
``IK_SCENARIO`` name likewise prints exactly one fallback line.

External extensions (``IK_EXTENSION_DIR``) are imported here as well —
after the wrapper gate, before ``apply_all`` — so an extension's
``apply`` half runs in every engine process exactly like a built-in's. The
same directories the launcher loaded, imported again in this process.

Users can scope us out with ``SGLANG_PLUGINS`` (SGLang's own whitelist)
without touching inference-kit configuration.
"""

from __future__ import annotations

import os
import sys

from inference_kit import config_file, extension_loader, registry, runtime
from inference_kit import features as _features  # noqa: F401  (registers features)
from inference_kit.engines import SGLANG


def register() -> None:
    env = config_file.merged(os.environ, quiet=registry.is_wrapped(os.environ))
    if registry.is_wrapped(env):
        # Load failures stay silent here: the launcher's Feature Summary
        # already reported them (same stderr), and a scheduler x N process
        # tree must not repeat one line per process.
        extension_loader.load(env)
    report = runtime.apply_all(SGLANG, env=env)
    text = runtime.render(report)
    if text:
        sys.stderr.write(text)
        sys.stderr.flush()
