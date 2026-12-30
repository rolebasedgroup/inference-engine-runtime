"""Tests for the Pod label client used by discovery callbacks."""

import pytest

from patio.lifecycle.pod_labels import KubernetesPodLabelClient


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    calls: list = []
    payload: dict = {"metadata": {"labels": {"patio.com/serving": "true"}}}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        _FakeSession.calls.append(("GET", url, kwargs))
        return _FakeResponse(_FakeSession.payload)

    def patch(self, url, **kwargs):
        _FakeSession.calls.append(("PATCH", url, kwargs))
        return _FakeResponse({})


@pytest.fixture
def fake_api(monkeypatch):
    _FakeSession.calls = []
    monkeypatch.setattr("patio.lifecycle.pod_labels.aiohttp.ClientSession", _FakeSession)
    monkeypatch.setattr(
        "patio.lifecycle.pod_labels._read_file",
        lambda path: "ns-test" if path.endswith("namespace") else "token-test",
    )
    return _FakeSession


def _client():
    return KubernetesPodLabelClient(
        name="pod-0",
        namespace="ns-test",
        api_server="https://kubernetes.default",
        ca_path="/nonexistent-ca",
    )


def test_constructor_reads_env(monkeypatch):
    monkeypatch.setenv("LIFECYCLE_RI_NAME", "ri-0")
    monkeypatch.setenv("LIFECYCLE_RI_NAMESPACE", "vc-ob")
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "kubernetes.default")
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "443")
    client = KubernetesPodLabelClient()
    assert client.name == "ri-0"
    assert client.namespace == "vc-ob"
    assert client.api_server == "https://kubernetes.default:443"


def test_constructor_lenient_without_config(monkeypatch):
    monkeypatch.delenv("LIFECYCLE_RI_NAME", raising=False)
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    client = KubernetesPodLabelClient(namespace="ns")
    assert client.name is None  # 构造不炸，注册可用


@pytest.mark.asyncio
async def test_missing_config_raises_on_request(monkeypatch):
    monkeypatch.delenv("LIFECYCLE_RI_NAME", raising=False)
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    client = KubernetesPodLabelClient(namespace="ns")
    with pytest.raises(RuntimeError, match="required"):
        await client.get_labels()


@pytest.mark.asyncio
async def test_get_labels_returns_dict(fake_api):
    labels = await _client().get_labels()
    assert labels == {"patio.com/serving": "true"}
    method, url, kwargs = fake_api.calls[0]
    assert method == "GET"
    assert url == "https://kubernetes.default/api/v1/namespaces/ns-test/pods/pod-0"
    assert kwargs["headers"]["Authorization"] == "Bearer token-test"


@pytest.mark.asyncio
async def test_patch_labels_sends_merge_patch(fake_api):
    await _client().patch_labels({"patio.com/serving": None})
    method, url, kwargs = fake_api.calls[0]
    assert method == "PATCH"
    assert kwargs["headers"]["Content-Type"] == "application/merge-patch+json"
    assert kwargs["json"] == {"metadata": {"labels": {"patio.com/serving": None}}}
