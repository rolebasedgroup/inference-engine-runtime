"""Enlarge the pipes ``multiprocessing`` spawn uses to hand a child its
pickled process object — the fix for the per-worker stall documented in
reference/pytorch-pipe.md.

Why a patch and not a setting: the capacity is a kernel default
(``PIPE_DEF_BUFFERS``). Some vendor kernels ship it small — Alibaba Cloud
Linux 8's 5.10 build defaults to 8 KB, a fraction of a typical SGLang
``Process`` pickle — and the parent's ``Popen._launch`` then blocks
mid-write until the child finishes re-importing the engine (a spawn child
reads only after ``prepare()``, which re-imports the main module).
Scheduler processes are started one by one, so the block serializes them:
4 x ~4.7 s before ``init_process_group`` even begins.

The fix: wrap ``Popen._launch`` and enlarge the write end of any pipe
created inside it via ``fcntl(F_SETPIPE_SZ)``. 64 KB is the upstream Linux
default — the point is not to be exotic but to erase vendor kernels that
shipped below it.

The swap reaches ``_launch`` only because it rebinds the attribute on the
``os`` module while ``_launch`` resolves ``os.pipe`` at call time. A module
that early-binds it (``from os import pipe``) holds its own reference, so
every launch would keep creating un-enlarged pipes with no error — the
premise is pinned by ``tests/test_python_pipe_size.py``.

``_enlarge`` / ``_capacity`` are module seams so the logic stays testable
on non-Linux dev machines; ``F_SETPIPE_SZ`` is Linux-only.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Mapping
from typing import Callable

from inference_kit import registry
from inference_kit.engines import SGLANG
from inference_kit.registry import ApplyResult, Context

NAME = "python_pipe_size"

#: Config var for an explicit size; the ``IK_PYTHON_PIPE_SIZE`` switch stays
#: a pure 0/1 gate and never carries a value — that separation is the rule
#: every feature follows (``IK_<NAME>`` = switch, ``IK_<NAME>_<PARAM>`` = value).
SIZE_VAR = "IK_PYTHON_PIPE_SIZE_BYTES"

#: Target capacity in bytes: the upstream Linux default (16 pages). Kernels
#: that already default here make this a no-op; vendors shipping 8 KB pipes
#: are why the feature exists. Also the fallback when SIZE_VAR is invalid.
PIPE_SIZE = 65536

_SUFFIXES = {"k": 1024, "m": 1024**2}


def _parse_size(raw: str) -> int | None:
    """Parse ``"131072"``, ``"64k"`` or ``"1m"`` into bytes.

    Returns None for anything that is not a positive integer with an
    optional k/m suffix — the caller falls back to PIPE_SIZE with a warning.
    """
    text = raw.strip().lower()
    multiplier = 1
    if text.endswith(tuple(_SUFFIXES)):
        multiplier = _SUFFIXES[text[-1]]
        text = text[:-1]
    if not text.isdigit():
        return None
    size = int(text) * multiplier
    if size <= 0:
        return None
    return size


def _requested_size(env: Mapping[str, str]) -> tuple[int, tuple[str, ...]]:
    """The size to use and any warning about a malformed SIZE_VAR value."""
    raw = env.get(SIZE_VAR)
    if raw is None:
        return PIPE_SIZE, ()
    size = _parse_size(raw)
    if size is None:
        return PIPE_SIZE, (f"invalid {SIZE_VAR}={raw!r}, using default {PIPE_SIZE} bytes",)
    return size, ()


def _enlarge(fd: int, size: int) -> None:
    import fcntl

    fcntl.fcntl(fd, fcntl.F_SETPIPE_SZ, size)


def _capacity(fd: int) -> int:
    import fcntl

    return fcntl.fcntl(fd, fcntl.F_GETPIPE_SZ)


def _probe(size: int) -> tuple[int | None, str | None]:
    """Prove the enlargement works here *before* promising it.

    Returns ``(capacity, None)`` on success, ``(None, reason)`` otherwise.
    ``F_SETPIPE_SZ`` is Linux-only and unprivileged only up to
    ``/proc/sys/fs/pipe-max-size``, so the claim must be tested, not assumed.
    """
    try:
        read_fd, write_fd = os.pipe()
    except OSError as exc:
        return None, f"cannot create a probe pipe ({exc})"
    try:
        _enlarge(write_fd, size)
        capacity = _capacity(read_fd)
    except (AttributeError, OSError) as exc:
        return None, f"cannot set pipe capacity to {size} bytes ({exc})"
    finally:
        # Nested so a failing read-end close cannot leak the write end.
        try:
            os.close(read_fd)
        finally:
            os.close(write_fd)
    return capacity, None


#: Guards the os.pipe swap below: the depth counts launches currently
#: between the swap-in and the swap-out, so an overlapping launch can
#: never observe the module-global restored beneath it.
_swap_lock = threading.Lock()
_swap_depth = 0

#: ``os.pipe`` as the first install found it — the only legitimate restore
#: target. Memoized so a reinstall landing inside an open launch window
#: captures the true original rather than the enlarged_pipe currently
#: swapped in.
_original_pipe: Callable[[], tuple[int, int]] | None = None

_fork_hook_registered = False


def _reset_swap_state_in_child() -> None:
    """``os.register_at_fork(after_in_child=...)`` body.

    A bare-fork child (e.g. a DataLoader worker) inherits no in-flight
    launches, but may inherit a lock held by a parent thread that no longer
    exists. Reset to the at-rest invariant: depth 0, os.pipe back to the
    pre-install original.
    """
    global _swap_lock, _swap_depth
    _swap_lock = threading.Lock()
    _swap_depth = 0
    os.pipe = _original_pipe


def _install(size: int) -> None:
    from multiprocessing import popen_spawn_posix

    global _original_pipe, _fork_hook_registered
    if _original_pipe is None:
        _original_pipe = os.pipe
    if not _fork_hook_registered:
        os.register_at_fork(after_in_child=_reset_swap_state_in_child)
        _fork_hook_registered = True

    target = popen_spawn_posix.Popen._launch
    if getattr(target, "_ik_pipe_size", None) is not None:
        # A previous wrapper with a different size: strip it, or the new
        # wrapper would nest around the old one and the old size would win.
        target = target._ik_original_launch  # type: ignore[attr-defined]
    original_launch = target
    base_pipe = _original_pipe

    def enlarged_pipe():
        read_fd, write_fd = base_pipe()
        try:
            _enlarge(write_fd, size)
        except (AttributeError, OSError):
            # Probed as working once. If it starts failing mid-flight (say
            # the per-user pipe page soft limit is exhausted), spawn must
            # still work — the kernel default is exactly the state this
            # feature degrades back to.
            pass
        return read_fd, write_fd

    def launch(self, process_obj):
        # The pipes are created inside _launch, so the only window to
        # enlarge them is during it. The swap is reference-counted under a
        # lock so an overlapping launch never sees os.pipe restored
        # beneath it — that would silently hand it an un-enlarged pipe.
        # First entrant swaps, last one out restores.
        global _swap_depth
        with _swap_lock:
            if _swap_depth == 0:
                # Attribute on the os module, not a local rebind: _launch
                # must resolve os.pipe at call time (see module docstring).
                os.pipe = enlarged_pipe
            _swap_depth += 1
        try:
            return original_launch(self, process_obj)
        finally:
            with _swap_lock:
                _swap_depth -= 1
                if _swap_depth == 0:
                    os.pipe = base_pipe

    launch._ik_pipe_size = size  # type: ignore[attr-defined]
    launch._ik_original_launch = original_launch  # type: ignore[attr-defined]
    popen_spawn_posix.Popen._launch = launch


def apply(ctx: Context) -> ApplyResult:
    try:
        from multiprocessing import popen_spawn_posix
    except ImportError:  # pragma: no cover - non-POSIX (e.g. Windows)
        return ApplyResult(applied=False, note="no spawn-based multiprocessing on this platform")

    requested, warnings = _requested_size(ctx.env)

    current = getattr(popen_spawn_posix.Popen._launch, "_ik_pipe_size", None)
    if current == requested:
        # apply_all runs in every engine process; only the one that spawns
        # workers actually uses the patch, but every one must stay idempotent.
        return ApplyResult(
            applied=True,
            note=f"already applied (spawn pipes at {requested} bytes)",
            warnings=warnings,
        )

    capacity, reason = _probe(requested)
    if reason is not None:
        return ApplyResult(applied=False, note=reason, warnings=warnings)

    _install(requested)
    return ApplyResult(
        applied=True,
        note=f"multiprocessing spawn pipes enlarged to {capacity} bytes",
        warnings=warnings,
    )


FEATURE = registry.register(
    NAME,
    level=1,  # O1: equivalent-capacity default, no behavior change
    engines=(SGLANG,),  # the only activation channel today is the sglang plugin
    apply=apply,
    params={"size-bytes": SIZE_VAR},
)
