# -*- coding: utf-8 -*-
# @Author: dunjin

"""Engine status provider shared with the Controller agent callback.

MindIE Motor's Controller probes every adopted agent before assembling an
instance (``GET /node-manager/status``). Patio serves that route in
``api/node_manager_router.py``, but the probe result belongs to the active
topo client: only it knows which endpoints this Pod registered.

This module keeps the hand-off tiny and import-safe: the client installs a
callable at construction, the HTTP route calls it. A single module-level slot
is enough because a Patio process has exactly one topo client.
"""

from typing import Callable, Optional

# ``(relaxed) -> bool``: True when the engine is serving.
StatusProbe = Callable[[bool], bool]

_status_probe: Optional[StatusProbe] = None


def set_status_probe(probe: StatusProbe) -> None:
    """Install the engine status probe used by ``/node-manager/status``."""
    global _status_probe
    _status_probe = probe


def get_status_probe() -> Optional[StatusProbe]:
    """Return the installed probe, or None when no topo client is configured."""
    return _status_probe


def clear_status_probe(probe: Optional[StatusProbe] = None) -> None:
    """Remove the probe.

    ``probe`` is optional and acts as a compare-and-clear guard so a shutdown
    path cannot clear a probe installed by a newer client instance.
    """
    global _status_probe
    if probe is None or _status_probe is probe:
        _status_probe = None
