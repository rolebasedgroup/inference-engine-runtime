# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Wheel-root startup shim, importable because the deployment puts the wheel
root on ``PYTHONPATH`` (``/opt/inference-kit``). Python's ``site.py`` imports
``sitecustomize`` in every process at startup — including SGLang's spawned
async trace exporter, which never calls ``load_plugins()``. This is how the
thread-span name strip processor reaches that subprocess. See
``inference_kit/_startup.py`` for the gate, the never-raise rule, and the
chain that preserves the distribution's own hook.

Thin on purpose: all logic lives in the tested ``_startup`` module. If the
import fails we still chain the next sitecustomize so an unrelated engine is
never disturbed.
"""

try:
    from inference_kit._startup import run as _ik_run
except Exception:  # noqa: BLE001 - startup must never break
    _ik_run = None

if _ik_run is not None:
    _ik_run(__file__)
else:
    try:
        from inference_kit._startup import chain_next_sitecustomize

        chain_next_sitecustomize(__file__)
    except Exception:  # noqa: BLE001
        pass
