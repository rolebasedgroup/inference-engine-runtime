# -*- coding: utf-8 -*-
# @Author: zibai.gj
# @Time  : 2025-03-07
import threading
from tarfile import SUPPORTED_TYPES

EXIT_EVENT = threading.Event()

DEFAULT_METRIC_COLLECTOR_TIMEOUT = 1

EXCLUDE_ENDPOINTS = ["/metrics"]

DEFAULT_PATIO_HOST = "0.0.0.0"

DEFAULT_PATIO_PORT = 9091

# Group Topo
SGLang = "SGLang"
vLLM = "vLLM"
MotorController = "MotorController"

SUPPORTED_TOPO_TYPES = [SGLang, vLLM, MotorController]


def normalize_topo_type(topo_type: str) -> str:
    """Return the comparison form used for aliases (``MotorController`` ==
    ``motor-controller`` == ``motor_controller``)."""
    normalized = str(topo_type).strip().lower().replace("_", "-")
    if normalized == "motorcontroller":
        normalized = "motor-controller"
    return normalized


_TOPO_TYPE_BY_NORMALIZED = {
    normalize_topo_type(item): item for item in SUPPORTED_TOPO_TYPES
}


def canonical_topo_type(topo_type) -> str | None:
    """Return the canonical spelling for ``topo_type``, or None if unknown.

    The canonical spellings are ``SGLang`` / ``vLLM`` / ``MotorController``;
    aliases such as ``motor-controller`` and ``motor_controller`` (the
    documented TOPO_TYPE value) map onto them so every entry point --
    factory dispatch, the events-config exclusion, the /topo/* API --
    accepts the same spellings.
    """
    if topo_type is None:
        return None
    return _TOPO_TYPE_BY_NORMALIZED.get(normalize_topo_type(topo_type))
