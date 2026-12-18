# -*- coding: utf-8 -*-
# @Author: zibai.gj
from patio.config import MotorController, SGLang, canonical_topo_type, vLLM
from patio.topo.client.base_topo_client import GroupTopoClient
from patio.topo.client.sgl_topo_client import SGLangGroupTopoClient
from patio.topo.client.vllm_topo_client import VLLMProxyTopoClient
from patio.topo.client.motor_controller_client import MotorControllerTopoClient
from patio.topo.server.base_topo_server import GroupTopoServer
from patio.topo.server.sgl_topo_server import SGLangGroupTopoServer


def create_topo_client(topo_type: str, worker_info: dict) -> GroupTopoClient:
    canonical = canonical_topo_type(topo_type)
    if canonical == SGLang:
        return SGLangGroupTopoClient(worker_info)
    elif canonical == vLLM:
        return VLLMProxyTopoClient(worker_info)
    elif canonical == MotorController:
        return MotorControllerTopoClient(worker_info)
    else:
        raise ValueError(f"Invalid topo type: {topo_type}")


def create_topo_server(topo_type: str) -> GroupTopoServer:
    if topo_type.lower() == "sglang":
        return SGLangGroupTopoServer()
    else:
        raise ValueError(f"Invalid topo type: {topo_type}")
