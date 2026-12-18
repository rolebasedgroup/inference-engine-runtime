# -*- coding: utf-8 -*-
"""Tests for the MindIE Motor Controller adoption client."""

import json
from importlib import reload
from unittest.mock import MagicMock, patch

import pytest
import requests

from patio import envs
from patio.api.node_manager_router import node_manager_status
from patio.topo.client.motor_controller_client import (
    MotorControllerTopoClient,
    format_address,
    get_agent_capabilities,
    get_agent_port,
    get_controller_base_url,
    get_controller_endpoint,
    get_controller_verify,
    get_enable_multi_endpoints,
    get_job_name,
    get_parallel_config,
    get_pcp_topology,
    get_role,
    get_worker_endpoints,
    normalize_endpoint,
    sort_endpoints,
    split_address,
)
from patio.topo.factory import create_topo_client
from patio.topo.status import (
    clear_fatal_error,
    clear_status_probe,
    get_status_probe,
    set_status_probe,
)

_ENV_KEYS = (
    "MOTOR_CONTROLLER_ENDPOINT",
    "MOTOR_CONTROLLER_SCHEME",
    "MOTOR_CONTROLLER_VERIFY",
    "MOTOR_CONTROLLER_ROLE_NAME",
    "MOTOR_CONTROLLER_PORT",
    "MOTOR_JOB_NAME",
    "MOTOR_MODEL_NAME",
    "MOTOR_ENGINE_TYPE",
    "MOTOR_AGENT_PORT",
    "MOTOR_AGENT_CAPABILITIES",
    "MOTOR_DISPATCH_CAPABILITIES",
    "MOTOR_PARALLEL_CONFIG",
    "MOTOR_DEVICE_NUM",
    "MOTOR_NNODES",
    "MOTOR_NODE_RANK",
    "MOTOR_ENABLE_MULTI_ENDPOINTS",
    "MOTOR_ENDPOINT_IDS",
    "MOTOR_INSTANCE_ID",
    "MOTOR_INSTANCE_ENDPOINTS",
    "MOTOR_BASE_PORT",
    "MOTOR_PORT_STEP",
    "MOTOR_ENDPOINT_NUM",
    "MOTOR_DERIVE_ENDPOINTS",
    "MOTOR_HEARTBEAT_INTERVAL",
    "MOTOR_STATUS_CACHE_TTL",
    "MOTOR_ADOPT_RETRY_TIMES",
    "MOTOR_ADOPT_RETRY_INTERVAL",
    "MOTOR_ADOPT_BACKOFF_MAX",
    "MOTOR_ABNORMAL_THRESHOLD",
    "MOTOR_AGENT_TLS_CERTFILE",
    "MOTOR_AGENT_TLS_KEYFILE",
    "TOPO_TYPE",
    "TOPO_CONNECT_TIMEOUT",
    "TOPO_REGISTER_TIMEOUT",
    "TOPO_HEALTH_CHECK_TIMEOUT",
)


@pytest.fixture(autouse=True)
def motor_env(monkeypatch, tmp_path):
    """Start every test from a clean, deterministic Motor configuration."""

    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("POD_IP", "10.0.0.8")
    monkeypatch.setenv("RBG_GROUP_NAME", "demo")
    monkeypatch.setenv("RBG_ROLE_NAME", "prefill")
    monkeypatch.setenv("RBG_ROLE_INDEX", "0")
    monkeypatch.setenv("MOTOR_STATE_FILE", str(tmp_path / "motor-state.json"))
    monkeypatch.setenv("MOTOR_ADOPT_RETRY_INTERVAL", "0")
    reload(envs)
    clear_status_probe()
    clear_fatal_error()
    yield
    clear_status_probe()
    clear_fatal_error()


def _response(status=200, payload=None, text=""):
    response = MagicMock()
    response.status_code = status
    response.text = text or json.dumps(payload or {})
    response.json.return_value = payload if payload is not None else {}
    return response


def _adopt_payload(instance_id=7, ids=(0,), ip="10.0.0.8", port="8000", state="active"):
    return {
        "result": 0,
        "job_name": "demo-prefill",
        "instance_id": instance_id,
        "state": state,
        "already_managed": False,
        "endpoints": [
            {"id": endpoint_id, "ip": ip, "business_port": port} for endpoint_id in ids
        ],
    }


def _client(monkeypatch, **worker_info):
    monkeypatch.setattr(
        MotorControllerTopoClient, "_ensure_worker", lambda self: None
    )
    info = {"type": "prefill", "model_name": "glm", "port": "8000"}
    info.update(worker_info)
    return MotorControllerTopoClient(info)


# ---------------------------------------------------------------------------
# configuration helpers
# ---------------------------------------------------------------------------


def test_controller_endpoint_prefers_explicit_value(monkeypatch):
    monkeypatch.setenv("MOTOR_CONTROLLER_ENDPOINT", "controller.svc:1026")
    reload(envs)

    assert get_controller_endpoint({}) == "controller.svc:1026"


def test_controller_endpoint_falls_back_to_rbg_dns(monkeypatch):
    monkeypatch.setenv("MOTOR_CONTROLLER_PORT", "1030")
    reload(envs)

    assert (
        get_controller_endpoint({})
        == "demo-controller-0.s-demo-controller:1030"
    )


def test_controller_endpoint_supports_https_and_ca(monkeypatch):
    monkeypatch.setenv("MOTOR_CONTROLLER_ENDPOINT", "https://ctrl.svc:1026")
    monkeypatch.setenv("MOTOR_CONTROLLER_VERIFY", "/etc/ssl/ca.crt")
    reload(envs)
    client = _client(monkeypatch)

    assert client.controller_base_url == "https://ctrl.svc:1026"
    assert client.controller_verify == "/etc/ssl/ca.crt"
    assert get_controller_base_url({}) == "https://ctrl.svc:1026"
    assert get_controller_verify() == "/etc/ssl/ca.crt"

    monkeypatch.setenv("MOTOR_CONTROLLER_VERIFY", "false")
    reload(envs)
    assert get_controller_verify() is False


def test_controller_endpoint_requires_group_without_explicit_value(monkeypatch):
    monkeypatch.delenv("RBG_GROUP_NAME")
    reload(envs)

    with pytest.raises(RuntimeError, match="MOTOR_CONTROLLER_ENDPOINT"):
        get_controller_endpoint({})


def test_job_name_template_and_default(monkeypatch):
    monkeypatch.setenv("MOTOR_JOB_NAME", "{group}-{role}-{index}")
    reload(envs)
    assert get_job_name({}) == "demo-prefill-0"

    monkeypatch.delenv("MOTOR_JOB_NAME")
    reload(envs)
    assert get_job_name({}) == "demo-prefill"


def test_job_name_rejects_unknown_placeholder(monkeypatch):
    monkeypatch.setenv("MOTOR_JOB_NAME", "{bogus}")
    reload(envs)

    with pytest.raises(ValueError, match="only \\{group\\}, \\{role\\} and \\{index\\}"):
        get_job_name({})


def test_role_accepts_union_and_rejects_unknown():
    assert get_role({"type": "union"}) == "union"
    with pytest.raises(ValueError, match="invalid worker type"):
        get_role({"type": "router"})


def test_agent_capabilities_only_status(monkeypatch):
    assert get_agent_capabilities() == ["status"]

    monkeypatch.setenv("MOTOR_AGENT_CAPABILITIES", "status,stop")
    reload(envs)
    with pytest.raises(ValueError, match="unsupported MOTOR_AGENT_CAPABILITIES"):
        get_agent_capabilities()


def test_agent_port_defaults_to_patio_port_and_validates(monkeypatch):
    assert get_agent_port({}) == "9091"

    monkeypatch.setenv("MOTOR_AGENT_PORT", "70000")
    reload(envs)
    with pytest.raises(ValueError, match="invalid agent_port"):
        get_agent_port({})


def test_enable_multi_endpoints_parses_strings(monkeypatch):
    assert get_enable_multi_endpoints({}) is True
    assert get_enable_multi_endpoints({"enable_multi_endpoints": "false"}) is False
    assert get_enable_multi_endpoints({"enable_multi_endpoints": True}) is True


def test_pcp_topology_validates_rank(monkeypatch):
    assert get_pcp_topology({}) == (1, 0)
    assert get_pcp_topology({"nnodes": 4, "node_rank": 3}) == (4, 3)

    with pytest.raises(ValueError, match="must be less than nnodes"):
        get_pcp_topology({"nnodes": 2, "node_rank": 2})


# ---------------------------------------------------------------------------
# address and endpoint-group helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address,expected",
    [
        ("10.0.0.8:8000", ("10.0.0.8", "8000")),
        ("engine-0.svc:9000", ("engine-0.svc", "9000")),
        ("[fd00::1]:8000", ("fd00::1", "8000")),
        ("engine-0.svc", ("engine-0.svc", "8000")),
        ("fd00::1", ("fd00::1", "8000")),
    ],
)
def test_split_address(address, expected):
    assert split_address(address) == expected


def test_format_address_brackets_ipv6():
    assert format_address("fd00::1", "8000") == "[fd00::1]:8000"
    assert format_address("10.0.0.8", "8000") == "10.0.0.8:8000"


def test_normalize_endpoint_accepts_mappings():
    assert normalize_endpoint("h:1") == "h:1"
    assert normalize_endpoint({"address": "h:2"}) == "h:2"
    assert normalize_endpoint({"ip": "h", "port": 3}) == "h:3"
    assert normalize_endpoint({"host": "h", "business_port": "4"}) == "h:4"
    with pytest.raises(ValueError, match="neither 'address' nor 'ip'/'host'"):
        normalize_endpoint({"port": 1})


def test_sort_endpoints_is_canonical_and_rejects_duplicates():
    assert sort_endpoints(["h:08000", "a:9000"]) == ["a:9000", "h:8000"]

    with pytest.raises(ValueError, match="duplicate endpoint address"):
        sort_endpoints(["h:8000", "h:08000"])

    with pytest.raises(ValueError, match="out of range"):
        sort_endpoints(["h:70000"])


def test_worker_endpoints_default_to_pod_ip():
    assert get_worker_endpoints({"port": "8009"}) == ["10.0.0.8:8009"]


def test_worker_endpoints_prefer_explicit_instance():
    assert get_worker_endpoints({"instance": "http://engine:8000/"}) == ["engine:8000"]


def test_worker_endpoints_explicit_group(monkeypatch):
    monkeypatch.setenv("MOTOR_INSTANCE_ENDPOINTS", "h:8002, h:8000")
    reload(envs)

    assert get_worker_endpoints({"port": "8000"}) == ["h:8000", "h:8002"]


def test_worker_endpoints_from_ports_and_count():
    assert get_worker_endpoints({"ports": [8002, 8000]}) == [
        "10.0.0.8:8000",
        "10.0.0.8:8002",
    ]
    assert get_worker_endpoints({"endpoint_num": 2, "base_port": 10000}) == [
        "10.0.0.8:10000",
        "10.0.0.8:10002",
    ]


def test_worker_endpoints_derive_from_parallel_config():
    endpoints = get_worker_endpoints(
        {
            "derive_endpoints": True,
            "parallel_config": {"dp_size": 2, "tp_size": 4},
            "device_num": 8,
        }
    )
    assert endpoints == ["10.0.0.8:10000", "10.0.0.8:10002"]


def test_worker_endpoints_reject_empty_group(monkeypatch):
    monkeypatch.setenv("MOTOR_INSTANCE_ENDPOINTS", "")
    reload(envs)

    assert get_worker_endpoints({"port": "8000"}) == ["10.0.0.8:8000"]

    with pytest.raises(ValueError, match="non-empty list"):
        get_worker_endpoints({"endpoints": []})


# ---------------------------------------------------------------------------
# parallel config
# ---------------------------------------------------------------------------


def test_parallel_config_defaults_dp_to_endpoint_count():
    assert get_parallel_config({}, 3) == {"dp_size": 3}


def test_parallel_config_derives_world_size_from_device_num():
    config = get_parallel_config(
        {"parallel_config": {"tp_size": 4}, "device_num": 8}, 2
    )

    assert config == {
        "dp_size": 2,
        "tp_size": 4,
        "world_size": 8,
        "local_world_size": 4,
    }


def test_parallel_config_rejects_device_mismatch():
    with pytest.raises(ValueError, match="devices per endpoint"):
        get_parallel_config({"device_num": 3, "parallel_config": {"tp_size": 2}}, 1)


def test_parallel_config_rejects_invalid_json(monkeypatch):
    monkeypatch.setenv("MOTOR_PARALLEL_CONFIG", "{not json")
    reload(envs)

    with pytest.raises(ValueError, match="not valid JSON"):
        get_parallel_config({}, 1)


def test_parallel_config_rejects_unknown_keys():
    with pytest.raises(ValueError, match="unsupported parallel_config keys"):
        get_parallel_config({"parallel_config": {"dp_sise": 2}}, 1)


def test_single_endpoint_mode_requires_id_zero_and_device_num(monkeypatch):
    client = _client(
        monkeypatch,
        enable_multi_endpoints=False,
        device_num=8,
        parallel_config={"tp_size": 8},
    )
    assert client.endpoint_ids == [0]

    with pytest.raises(ValueError, match="exactly one endpoint"):
        _client(
            monkeypatch,
            enable_multi_endpoints=False,
            endpoints=["h:8000", "h:8001"],
        )

    with pytest.raises(ValueError, match="device_num is required"):
        _client(monkeypatch, enable_multi_endpoints=False)


# ---------------------------------------------------------------------------
# factory and route
# ---------------------------------------------------------------------------


def test_factory_creates_motor_controller_client():
    client = create_topo_client(
        "motor-controller", {"type": "prefill", "model_name": "glm"}
    )

    assert isinstance(client, MotorControllerTopoClient)


def test_factory_accepts_underscore_alias():
    for spelling in ("MotorController", "motor_controller"):
        client = create_topo_client(
            spelling, {"type": "decode", "model_name": "glm"}
        )
        assert isinstance(client, MotorControllerTopoClient)


def test_is_motor_controller_detects_aliases(monkeypatch):
    from patio.app import _is_motor_controller

    monkeypatch.setenv("TOPO_TYPE", "MotorController")
    assert _is_motor_controller('{"data": {}}')

    assert _is_motor_controller('{"topo_type": "motor-controller", "data": {}}')
    assert _is_motor_controller('{"topo_type": "motor_controller", "data": {}}')
    assert _is_motor_controller('{"topo_type": "MotorController", "data": {}}')
    assert not _is_motor_controller('{"topo_type": "sglang", "data": {}}')


def test_events_config_rejects_every_motor_alias():
    from patio.application import PatioApplication

    for spelling in ("motor-controller", "motor_controller", "MotorController"):
        with pytest.raises(ValueError, match="without --events-config"):
            PatioApplication(
                worker_info={"type": "prefill"},
                topo_type=spelling,
                events_config="events.yaml",
            )


def test_status_route_reports_false_without_probe():
    response = node_manager_status(False)

    assert json.loads(response.body) == {"status": False}


def test_status_route_forwards_relaxed_flag():
    set_status_probe(lambda relaxed: relaxed)

    assert node_manager_status(False) == {"status": False}
    assert node_manager_status(True) == {"status": True}


# ---------------------------------------------------------------------------
# adopt
# ---------------------------------------------------------------------------


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_adopt_body_carries_no_lifecycle_fields(mock_post, mock_get, monkeypatch):
    mock_get.return_value = _response(200)
    mock_post.return_value = _response(200, _adopt_payload())

    client = _client(monkeypatch)
    assert client.register("", {}) is True

    body = mock_post.call_args.kwargs["json"]
    assert mock_post.call_args.args[0] == (
        "http://demo-controller-0.s-demo-controller:1026/controller/adopt_instance"
    )
    assert body["job_name"] == "demo-prefill"
    assert body["agent_type"] == "external"
    assert body["agent_capabilities"] == ["status"]
    assert body["pod_ip"] == "10.0.0.8"
    assert body["agent_port"] == "9091"
    assert body["endpoints"] == [{"business_port": "8000"}]
    assert "instance_id" not in body
    assert "start_cmd" not in body
    assert "device_infos" not in body["endpoints"][0]
    assert mock_post.call_args.kwargs["verify"] is True


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_adopt_sends_explicit_ip_for_host_network(mock_post, mock_get, monkeypatch):
    mock_get.return_value = _response(200)
    mock_post.return_value = _response(
        200, _adopt_payload(ip="192.168.1.9", port="8000")
    )

    client = _client(monkeypatch, instance="192.168.1.9:8000")
    assert client.register("", {}) is True

    assert mock_post.call_args.kwargs["json"]["endpoints"] == [
        {"business_port": "8000", "ip": "192.168.1.9"}
    ]


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_adopt_persists_identity_and_reuses_it(mock_post, mock_get, monkeypatch, tmp_path):
    mock_get.return_value = _response(200)
    mock_post.return_value = _response(200, _adopt_payload(instance_id=11, ids=[4]))

    client = _client(monkeypatch)
    assert client.register("", {}) is True
    assert (client.instance_id, client.endpoint_ids) == (11, [4])

    state = json.loads((tmp_path / "motor-state.json").read_text())
    assert state["instance_id"] == 11
    assert state["endpoint_ids"] == [4]

    # A container restart re-reads the same identity and sends it back.
    restarted = _client(monkeypatch)
    assert (restarted.instance_id, restarted.endpoint_ids) == (11, [4])


def test_persisted_identity_is_ignored_for_a_different_job(
    monkeypatch, tmp_path, caplog
):
    (tmp_path / "motor-state.json").write_text(
        json.dumps(
            {
                "job_name": "other-prefill",
                "pod_ip": "10.0.0.8",
                "instance_id": 11,
                "endpoint_ids": [4],
            }
        )
    )

    with caplog.at_level("WARNING"):
        client = _client(monkeypatch)
    assert (client.instance_id, client.endpoint_ids) == (None, None)
    assert "ignoring persisted Motor identity" in caplog.text


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_replaced_pod_reuses_endpoint_ids_but_not_instance_id(
    mock_post, mock_get, monkeypatch, tmp_path, caplog
):
    monkeypatch.setenv("POD_IP", "10.0.0.9")
    reload(envs)
    (tmp_path / "motor-state.json").write_text(
        json.dumps(
            {
                "job_name": "demo-prefill",
                "pod_ip": "10.0.0.8",
                "instance_id": 11,
                "endpoint_ids": [4],
            }
        )
    )

    with caplog.at_level("WARNING"):
        client = _client(monkeypatch)
    # The replaced Pod must not reuse the old instance id, but it does reuse
    # the explicit overlapping endpoint id so the Controller can drop the old
    # Pod record via _stale_adopted_pod_ips.
    assert (client.instance_id, client.endpoint_ids) == (None, [4])
    assert "reusing persisted endpoint_ids=[4]" in caplog.text

    mock_get.return_value = _response(200)
    mock_post.return_value = _response(
        200, _adopt_payload(ip="10.0.0.9", instance_id=12, ids=[4])
    )
    assert client.register("", {}) is True
    body = mock_post.call_args.kwargs["json"]
    assert "instance_id" not in body
    assert body["endpoints"] == [{"business_port": "8000", "id": 4}]
    assert (client.instance_id, client.endpoint_ids) == (12, [4])


def test_state_file_records_topology_fingerprint(monkeypatch, tmp_path, caplog):
    with caplog.at_level("WARNING"):
        client = _client(
            monkeypatch, parallel_config={"tp_size": 8}, device_num=8
        )
        client.instance_id = 5
        client.endpoint_ids = [0]
        client._persist_state()

    state = json.loads((tmp_path / "motor-state.json").read_text())
    assert state["device_num"] == 8
    assert state["parallel_config"] == {
        "dp_size": 1,
        "tp_size": 8,
        "world_size": 8,
        "local_world_size": 8,
    }

    # A restarted Pod with a different device_num warns about the 409 it will
    # hit instead of failing with an unrelated-looking topology_mismatch.
    with caplog.at_level("WARNING"):
        _client(monkeypatch, parallel_config={"tp_size": 4}, device_num=4)
    assert "topology_mismatch" in caplog.text


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_engine_not_ready_skips_adoption(mock_post, mock_get, monkeypatch):
    mock_get.return_value = _response(503)

    client = _client(monkeypatch)
    assert client.register("", {}) is False
    assert client.instance_id is None
    mock_post.assert_not_called()


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_missing_model_name_skips_adoption(mock_post, mock_get, monkeypatch):
    mock_get.side_effect = lambda url, **kwargs: (
        _response(200)
        if url.endswith("/health")
        else _response(200, {"data": [{"id": "a"}, {"id": "b"}]})
    )

    client = _client(monkeypatch, model_name=None)
    assert client.register("", {}) is False
    mock_post.assert_not_called()


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_adopt_400_is_fatal_and_not_retried(mock_post, mock_get, monkeypatch):
    mock_get.return_value = _response(200)
    mock_post.return_value = _response(400, text='{"detail": "invalid_topology"}')

    client = _client(monkeypatch)
    assert client.register("", {}) is False
    assert client._fatal_error is not None
    mock_post.assert_called_once()

    assert client.register("", {}) is False
    mock_post.assert_called_once()


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_adopt_409_retries_without_stale_identity(mock_post, mock_get, monkeypatch):
    monkeypatch.setenv("MOTOR_INSTANCE_ID", "3")
    reload(envs)
    mock_get.return_value = _response(200)
    mock_post.side_effect = [
        _response(409, text='{"detail": "instance_id_conflict"}'),
        _response(200, _adopt_payload(instance_id=8, ids=[0])),
    ]

    client = _client(monkeypatch)
    assert client.register("", {}) is True

    first, second = mock_post.call_args_list
    assert first.kwargs["json"]["instance_id"] == 3
    assert "instance_id" not in second.kwargs["json"]
    assert client.instance_id == 8


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_adopt_maps_ids_by_position_when_address_changes(
    mock_post, mock_get, monkeypatch
):
    mock_get.return_value = _response(200)
    # Proxy rewrites the business IP, so the address does not round-trip.
    mock_post.return_value = _response(
        200, _adopt_payload(instance_id=5, ids=[9], ip="10.255.0.1")
    )

    client = _client(monkeypatch)
    assert client.register("", {}) is True
    assert client.endpoint_ids == [9]


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_malformed_adopt_response_is_fatal(mock_post, mock_get, monkeypatch):
    mock_get.return_value = _response(200)
    mock_post.return_value = _response(200, {"job_name": "demo-prefill"})

    client = _client(monkeypatch)
    assert client.register("", {}) is False
    assert "no usable instance_id" in client._fatal_error


# ---------------------------------------------------------------------------
# heartbeat
# ---------------------------------------------------------------------------


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_heartbeat_reports_one_status_per_endpoint_id(mock_post, mock_get, monkeypatch):
    mock_get.return_value = _response(200)
    mock_post.return_value = _response(200, _adopt_payload(instance_id=7, ids=[3]))

    client = _client(monkeypatch)
    assert client.register("", {}) is True

    mock_post.reset_mock()
    mock_post.return_value = _response(200)
    assert client.register("", {}) is True

    assert mock_post.call_args.args[0] == (
        "http://demo-controller-0.s-demo-controller:1026/controller/heartbeat"
    )
    body = mock_post.call_args.kwargs["json"]
    assert body == {
        "job_name": "demo-prefill",
        "ins_id": 7,
        "ip": "10.0.0.8",
        "status": {"3": "normal"},
    }


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_heartbeat_marks_unreachable_endpoint_abnormal(
    mock_post, mock_get, monkeypatch
):
    mock_get.return_value = _response(200)
    mock_post.return_value = _response(200, _adopt_payload(instance_id=7, ids=[3]))

    client = _client(monkeypatch)
    assert client.register("", {}) is True

    mock_get.return_value = _response(503)
    mock_post.reset_mock()
    mock_post.return_value = _response(200)
    # First non-2xx after a normal baseline is debounced as a transient blip.
    assert client.register("", {}) is True
    assert mock_post.call_args.kwargs["json"]["status"] == {"3": "normal"}
    # A second consecutive non-2xx is reported abnormal.
    assert client.register("", {}) is True
    assert mock_post.call_args.kwargs["json"]["status"] == {"3": "abnormal"}


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_heartbeat_503_re_adopts(mock_post, mock_get, monkeypatch):
    mock_get.return_value = _response(200)
    mock_post.side_effect = [
        _response(200, _adopt_payload(instance_id=7, ids=[0])),
        _response(503),
        _response(200, _adopt_payload(instance_id=7, ids=[0])),
    ]

    client = _client(monkeypatch)
    assert client.register("", {}) is True
    assert client.register("", {}) is True
    assert mock_post.call_count == 3


def test_unregister_is_bounded_and_clears_probe(monkeypatch):
    client = _client(monkeypatch)
    assert get_status_probe() is client._status_probe

    assert client.unregister() is True
    assert get_status_probe() is None
    assert client._adopted is False


# ---------------------------------------------------------------------------
# status probe
# ---------------------------------------------------------------------------


@patch("patio.topo.client.motor_controller_client.requests.get")
def test_status_probe_strict_vs_relaxed(mock_get, monkeypatch):
    client = _client(monkeypatch, endpoints=["h:8000", "h:8001"])

    mock_get.side_effect = [requests.ConnectionError("refused"), _response(200)]
    assert client.status_probe(relaxed=False) is False
    # The cached result must not hide a different relaxed answer.
    client._status_cache = None
    mock_get.side_effect = [requests.ConnectionError("refused"), _response(200)]
    assert client.status_probe(relaxed=True) is True

    client._status_cache = None
    mock_get.side_effect = [_response(503), _response(200)]
    assert client.status_probe(relaxed=True) is False


@patch("patio.topo.client.motor_controller_client.requests.get")
def test_status_probe_caches_within_ttl(mock_get, monkeypatch):
    monkeypatch.setenv("MOTOR_STATUS_CACHE_TTL", "60")
    reload(envs)
    mock_get.return_value = _response(200)
    client = _client(monkeypatch)

    assert client.status_probe(relaxed=False) is True
    assert client.status_probe(relaxed=False) is True
    mock_get.assert_called_once()


# ---------------------------------------------------------------------------
# review fixes: env parsing, naming, agent port, TLS, lifespan
# ---------------------------------------------------------------------------


def test_malformed_motor_numeric_env_does_not_break_import(monkeypatch):
    monkeypatch.setenv("MOTOR_HEARTBEAT_INTERVAL", "not-a-number")
    # Import must survive for other topo types (they import patio.envs):
    # the value falls back to the numeric default with a warning.
    reload(envs)
    assert envs.MOTOR_HEARTBEAT_INTERVAL == 3.0
    # ...but Motor client construction fails loudly, naming the variable,
    # even though TOPO_TYPE does not name the Motor path here.
    with pytest.raises(ValueError, match="MOTOR_HEARTBEAT_INTERVAL"):
        _client(monkeypatch)


def test_malformed_motor_numeric_env_fails_import_on_motor_path(monkeypatch):
    monkeypatch.setenv("TOPO_TYPE", "motor-controller")
    monkeypatch.setenv("MOTOR_HEARTBEAT_INTERVAL", "not-a-number")
    with pytest.raises(ValueError, match="MOTOR_HEARTBEAT_INTERVAL"):
        reload(envs)


def test_topo_type_protocol_accepts_documented_spelling():
    from patio.api.protocol import TopoInfoRequest

    # Aliases canonicalize to MotorController instead of being rejected
    # on /topo/* (the documented TOPO_TYPE spelling is motor-controller).
    assert TopoInfoRequest(topo_type="motor-controller").topo_type == "MotorController"
    assert TopoInfoRequest(topo_type="MotorController").topo_type == "MotorController"
    assert TopoInfoRequest(topo_type="motor_controller").topo_type == "MotorController"
    assert TopoInfoRequest(topo_type="sglang").topo_type == "SGLang"
    with pytest.raises(Exception, match="Invalid topo_type"):
        TopoInfoRequest(topo_type="motor")


def test_agent_port_is_wired_to_listen_port(monkeypatch):
    from patio.app import _prepare_motor_worker_info

    prepared = _prepare_motor_worker_info({"type": "prefill"}, 18091)
    assert prepared["agent_port"] == "18091"

    with pytest.raises(ValueError, match="does not match --port"):
        _prepare_motor_worker_info({"agent_port": "9091"}, 18091)

    monkeypatch.setenv("MOTOR_AGENT_PORT", "9091")
    reload(envs)
    with pytest.raises(ValueError, match="does not match --port"):
        _prepare_motor_worker_info({"type": "prefill"}, 18091)
    assert _prepare_motor_worker_info({"type": "prefill"}, 9091)["agent_port"] == "9091"


def test_configure_motor_client_is_eager_and_advertises_listen_port(monkeypatch):
    import patio.app as app_module
    from patio.logger import init_logger

    original_lifespan = app_module.app.router.lifespan_context
    try:
        app_module._configure_motor_topo_client(
            '{"topo_type": "motor-controller", "data": '
            '{"type": "prefill", "model_name": "glm", "port": "8000"}}',
            "0.0.0.0",
            18091,
            init_logger(__name__),
        )
        assert app_module.topo_client.agent_port == "18091"
        assert get_status_probe() is app_module.topo_client._status_probe
    finally:
        if app_module.topo_client is not None:
            app_module.topo_client.unregister()
        app_module.topo_client = None
        app_module.app.router.lifespan_context = original_lifespan


def test_configure_motor_client_config_error_is_startup_failure(monkeypatch):
    import patio.app as app_module
    from patio.logger import init_logger

    # device_num/parallel_config mismatch (item 15) and an under-specified
    # derive-endpoints config (item 19) must raise at configure time, before
    # uvicorn serves, not be swallowed inside the lifespan.
    with pytest.raises(ValueError, match="devices per endpoint"):
        app_module._configure_motor_topo_client(
            '{"topo_type": "motor-controller", "data": {"type": "prefill",'
            ' "model_name": "glm", "device_num": 3,'
            ' "parallel_config": {"tp_size": 2}}}',
            "0.0.0.0",
            9091,
            init_logger(__name__),
        )
    with pytest.raises(ValueError, match="derive_endpoints requires"):
        app_module._configure_motor_topo_client(
            '{"topo_type": "motor-controller", "data": {"type": "prefill",'
            ' "model_name": "glm", "derive_endpoints": true}}',
            "0.0.0.0",
            9091,
            init_logger(__name__),
        )
    with pytest.raises(ValueError, match="does not match --port"):
        app_module._configure_motor_topo_client(
            '{"topo_type": "motor-controller", "data": {"type": "prefill",'
            ' "model_name": "glm", "agent_port": "9091"}}',
            "0.0.0.0",
            18091,
            init_logger(__name__),
        )


def test_ssl_kwargs_require_a_pair_of_existing_files(tmp_path):
    from patio.app import _resolve_ssl_kwargs

    assert _resolve_ssl_kwargs("", "") == {}
    with pytest.raises(
        ValueError, match="MOTOR_AGENT_TLS_CERTFILE / MOTOR_AGENT_TLS_KEYFILE"
    ):
        _resolve_ssl_kwargs("cert.pem", "")
    with pytest.raises(ValueError, match="not found"):
        _resolve_ssl_kwargs(str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("cert")
    key.write_text("key")
    assert _resolve_ssl_kwargs(str(cert), str(key)) == {
        "ssl_certfile": str(cert),
        "ssl_keyfile": str(key),
    }


class _FakeMotorClient:
    def __init__(self):
        self.calls = []
        self.exit_event_at_unregister = None

    def wait_engine_ready(self, worker_info):
        self.calls.append("wait_engine_ready")
        return True

    def register(self, url, worker_info):
        self.calls.append("register")
        return True

    def unregister(self):
        from patio.config import EXIT_EVENT

        self.calls.append("unregister")
        self.exit_event_at_unregister = EXIT_EVENT.is_set()
        return True


@pytest.mark.asyncio
async def test_lifespan_defers_adopt_until_port_listens_and_unregisters_last(
    monkeypatch,
):
    import asyncio
    import threading

    import patio.app as app_module
    from patio.config import EXIT_EVENT
    from patio.logger import init_logger

    port_gate = threading.Event()
    monkeypatch.setattr(
        app_module,
        "_wait_for_local_port",
        lambda host, port: port_gate.wait(timeout=5),
    )
    monkeypatch.setattr(app_module, "_start_app_heartbeat", lambda *a: None)
    client = _FakeMotorClient()
    EXIT_EVENT.clear()
    try:
        async with app_module._motor_lifespan(
            client, {"type": "prefill"}, "0.0.0.0", 9091, init_logger(__name__)
        ):
            await asyncio.sleep(0.1)
            assert client.calls == []  # adopt deferred: port not listening yet
            port_gate.set()
            for _ in range(100):
                if "register" in client.calls:
                    break
                await asyncio.sleep(0.01)
            assert client.calls == ["wait_engine_ready", "register"]
        assert client.calls[-1] == "unregister"
        assert client.exit_event_at_unregister is True
    finally:
        port_gate.set()
        EXIT_EVENT.clear()


@pytest.mark.asyncio
async def test_lifespan_port_never_opens_records_fatal_error(monkeypatch):
    import asyncio

    import patio.app as app_module
    from patio.config import EXIT_EVENT
    from patio.logger import init_logger
    from patio.topo.status import get_fatal_error

    monkeypatch.setattr(app_module, "_wait_for_local_port", lambda host, port: False)
    client = _FakeMotorClient()
    EXIT_EVENT.clear()
    try:
        async with app_module._motor_lifespan(
            client, {"type": "prefill"}, "0.0.0.0", 9091, init_logger(__name__)
        ):
            await asyncio.sleep(0.1)
            assert "register" not in client.calls
            assert "did not open" in get_fatal_error()
    finally:
        EXIT_EVENT.clear()


# ---------------------------------------------------------------------------
# review fixes: adopt error handling
# ---------------------------------------------------------------------------


@patch("patio.topo.client.motor_controller_client.time.sleep")
@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_adopt_503_retries_with_exponential_backoff(
    mock_post, mock_get, mock_sleep, monkeypatch
):
    monkeypatch.setenv("MOTOR_ADOPT_RETRY_INTERVAL", "2")
    monkeypatch.setenv("MOTOR_ADOPT_RETRY_TIMES", "4")
    reload(envs)
    mock_get.return_value = _response(200)
    mock_post.side_effect = [
        _response(503),
        _response(503),
        _response(503),
        _response(200, _adopt_payload()),
    ]

    client = _client(monkeypatch)
    assert client.register("", {}) is True
    assert [call.args[0] for call in mock_sleep.call_args_list] == [2, 4, 8]


@patch("patio.topo.client.motor_controller_client.time.sleep")
@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_adopt_backoff_is_capped_by_env(mock_post, mock_get, mock_sleep, monkeypatch):
    monkeypatch.setenv("MOTOR_ADOPT_RETRY_INTERVAL", "2")
    monkeypatch.setenv("MOTOR_ADOPT_RETRY_TIMES", "4")
    monkeypatch.setenv("MOTOR_ADOPT_BACKOFF_MAX", "3")
    reload(envs)
    mock_get.return_value = _response(200)
    mock_post.side_effect = [
        _response(503),
        _response(503),
        _response(503),
        _response(200, _adopt_payload()),
    ]

    client = _client(monkeypatch)
    assert client.register("", {}) is True
    assert [call.args[0] for call in mock_sleep.call_args_list] == [2, 3, 3]


@pytest.mark.parametrize("status", [404, 405])
@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_adopt_old_controller_404_405_is_terminal(
    mock_post, mock_get, monkeypatch, status
):
    mock_get.return_value = _response(200)
    mock_post.return_value = _response(status, text="not found")

    client = _client(monkeypatch)
    assert client.register("", {}) is False
    assert client._fatal_error is not None
    assert client.register("", {}) is False
    mock_post.assert_called_once()


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_adopt_409_without_identity_is_terminal(mock_post, mock_get, monkeypatch):
    mock_get.return_value = _response(200)
    mock_post.return_value = _response(409, text='{"detail": "topology_mismatch"}')

    client = _client(monkeypatch)
    assert (client.instance_id, client.endpoint_ids) == (None, None)
    assert client.register("", {}) is False
    assert "no persisted identity" in client._fatal_error
    # The app heartbeat loop must not re-send the same adopt forever.
    assert client.register("", {}) is False
    mock_post.assert_called_once()


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_adopt_409_single_endpoint_retry_keeps_id_zero(
    mock_post, mock_get, monkeypatch
):
    mock_get.return_value = _response(200)
    mock_post.side_effect = [
        _response(409, text='{"detail": "instance_id_conflict"}'),
        _response(200, _adopt_payload(instance_id=8, ids=[0])),
    ]

    client = _client(
        monkeypatch,
        enable_multi_endpoints=False,
        device_num=8,
        parallel_config={"tp_size": 8},
    )
    assert client.register("", {}) is True
    second = mock_post.call_args_list[1].kwargs["json"]
    assert second["endpoints"] == [{"business_port": "8000", "id": 0}]
    assert "instance_id" not in second


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_adopt_409_retry_reapplies_pinned_endpoint_ids(
    mock_post, mock_get, monkeypatch
):
    monkeypatch.setenv("MOTOR_INSTANCE_ID", "3")
    monkeypatch.setenv("MOTOR_ENDPOINT_IDS", "5")
    reload(envs)
    mock_get.return_value = _response(200)
    mock_post.side_effect = [
        _response(409, text='{"detail": "instance_id_conflict"}'),
        _response(200, _adopt_payload(instance_id=8, ids=[5])),
    ]

    client = _client(monkeypatch)
    assert client.register("", {}) is True
    second = mock_post.call_args_list[1].kwargs["json"]
    assert second["endpoints"] == [{"business_port": "8000", "id": 5}]
    assert "instance_id" not in second


# ---------------------------------------------------------------------------
# review fixes: heartbeat status, derive-from-env, warnings, fatal signal
# ---------------------------------------------------------------------------


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_heartbeat_forwards_initial_for_unreachable_engine(
    mock_post, mock_get, monkeypatch
):
    mock_get.return_value = _response(200)
    mock_post.return_value = _response(200, _adopt_payload(instance_id=7, ids=[3]))
    client = _client(monkeypatch)
    assert client.register("", {}) is True

    mock_get.side_effect = requests.ConnectionError("refused")
    mock_post.reset_mock()
    mock_post.return_value = _response(200)
    assert client.register("", {}) is True
    assert mock_post.call_args.kwargs["json"]["status"] == {"3": "initial"}


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_abnormal_debounce_threshold_comes_from_env(
    mock_post, mock_get, monkeypatch
):
    monkeypatch.setenv("MOTOR_ABNORMAL_THRESHOLD", "3")
    reload(envs)
    mock_get.return_value = _response(200)
    mock_post.return_value = _response(200, _adopt_payload(instance_id=7, ids=[3]))
    client = _client(monkeypatch)
    assert client.register("", {}) is True

    mock_get.return_value = _response(503)
    mock_post.reset_mock()
    mock_post.return_value = _response(200)
    for _ in range(2):
        assert client.register("", {}) is True
        assert mock_post.call_args.kwargs["json"]["status"] == {"3": "normal"}
    assert client.register("", {}) is True
    assert mock_post.call_args.kwargs["json"]["status"] == {"3": "abnormal"}


def test_derive_endpoints_from_env_only(monkeypatch):
    monkeypatch.setenv("MOTOR_DERIVE_ENDPOINTS", "true")
    monkeypatch.setenv("MOTOR_PARALLEL_CONFIG", '{"dp_size": 4, "tp_size": 4}')
    monkeypatch.setenv("MOTOR_DEVICE_NUM", "8")
    reload(envs)

    assert get_worker_endpoints({}) == ["10.0.0.8:10000", "10.0.0.8:10002"]

    client = _client(monkeypatch)
    assert client.endpoints == ["10.0.0.8:10000", "10.0.0.8:10002"]
    assert client.parallel_config["dp_size"] == 4
    assert client.device_num == 8


def test_ephemeral_state_file_and_missing_endpoint_ids_warn(monkeypatch, caplog):
    monkeypatch.setenv("MOTOR_STATE_FILE", "/tmp/patio/motor-controller-state.json")
    reload(envs)
    with caplog.at_level("WARNING"):
        _client(monkeypatch)
    assert "emptyDir" in caplog.text
    assert "MOTOR_ENDPOINT_IDS" in caplog.text


def test_explicit_endpoint_ids_silence_replacement_warning(monkeypatch, caplog):
    monkeypatch.setenv("MOTOR_ENDPOINT_IDS", "0")
    reload(envs)
    with caplog.at_level("WARNING"):
        _client(monkeypatch)
    assert "MOTOR_ENDPOINT_IDS unset" not in caplog.text


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_fatal_adopt_fails_health_ready_and_probe(
    mock_post, mock_get, monkeypatch
):
    import asyncio

    from patio.api.server_router import health, ready
    from patio.topo.status import get_fatal_error

    mock_get.return_value = _response(200)
    mock_post.return_value = _response(400, text='{"detail": "invalid_topology"}')
    client = _client(monkeypatch)
    assert client.register("", {}) is False

    assert get_fatal_error() is not None
    assert client.status_probe(relaxed=True) is False
    # /health 503 is the primary fatal signal; /ready is its alias.
    assert asyncio.run(health()).status_code == 503
    assert asyncio.run(ready()).status_code == 503


@patch("patio.topo.client.motor_controller_client.requests.get")
@patch("patio.topo.client.motor_controller_client.requests.post")
def test_successful_adopt_clears_fatal_error(mock_post, mock_get, monkeypatch):
    import asyncio

    from patio.api.server_router import health, ready
    from patio.topo.status import get_fatal_error, set_fatal_error

    set_fatal_error("previous failure")
    mock_get.return_value = _response(200)
    mock_post.return_value = _response(200, _adopt_payload())
    client = _client(monkeypatch)
    # A fresh client instance clears the previous fatal...
    assert get_fatal_error() is None
    # ...and a successful adopt clears one recorded after construction.
    set_fatal_error("previous failure")
    assert client.register("", {}) is True
    assert get_fatal_error() is None
    assert asyncio.run(health()).status_code == 200
    assert asyncio.run(ready()).status_code == 200
