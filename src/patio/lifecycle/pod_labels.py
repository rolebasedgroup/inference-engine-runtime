"""Read and patch serving-gate labels on this Patio's own Pod."""

from __future__ import annotations

import os
import ssl
from pathlib import Path
from typing import Any

import aiohttp

from patio.lifecycle.signal_label import _default_api_server, _read_file


class KubernetesPodLabelClient:
    """Get/patch labels on one Pod (under RBG the RI name equals the Pod name).

    Construction is lenient so callback registration also works outside a
    cluster; missing configuration raises on the first request instead.
    """

    def __init__(
        self,
        name: str | None = None,
        namespace: str | None = None,
        api_server: str | None = None,
        token_path: str | None = None,
        ca_path: str | None = None,
        request_timeout: float | None = None,
    ):
        self.name = name or os.getenv("LIFECYCLE_RI_NAME")
        self.namespace = (
            namespace
            or os.getenv("LIFECYCLE_RI_NAMESPACE")
            or _read_file("/var/run/secrets/kubernetes.io/serviceaccount/namespace")
        )
        self.api_server = api_server or _default_api_server()
        self.token_path = token_path or "/var/run/secrets/kubernetes.io/serviceaccount/token"
        self.ca_path = ca_path or "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
        self.request_timeout = aiohttp.ClientTimeout(
            total=(request_timeout if request_timeout is not None else float(os.getenv("LIFECYCLE_API_TIMEOUT", "10")))
        )

    def _require_config(self) -> None:
        if not self.name or not self.namespace or not self.api_server:
            raise RuntimeError("Pod name, namespace, and Kubernetes API server are required")

    def _url(self) -> str:
        return f"{self.api_server}/api/v1/namespaces/{self.namespace}/pods/{self.name}"

    def _headers(self) -> dict[str, str]:
        token = _read_file(self.token_path)
        if not token:
            raise RuntimeError(f"Kubernetes ServiceAccount token not found: {self.token_path}")
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def _ssl_context(self) -> ssl.SSLContext | bool:
        if not Path(self.ca_path).exists():
            return False
        return ssl.create_default_context(cafile=self.ca_path)

    async def get_labels(self) -> dict[str, str]:
        self._require_config()
        async with aiohttp.ClientSession() as session:
            async with session.get(
                self._url(),
                headers=self._headers(),
                ssl=self._ssl_context(),
                timeout=self.request_timeout,
            ) as response:
                response.raise_for_status()
                payload: dict[str, Any] = await response.json()
        labels = payload.get("metadata", {}).get("labels", {})
        if not isinstance(labels, dict):
            raise RuntimeError("Pod metadata.labels is not an object")
        return dict(labels)

    async def patch_labels(self, patch: dict[str, str | None]) -> None:
        """JSON Merge Patch on metadata.labels; a None value removes the key."""
        self._require_config()
        headers = self._headers()
        headers["Content-Type"] = "application/merge-patch+json"
        async with aiohttp.ClientSession() as session:
            async with session.patch(
                self._url(),
                headers=headers,
                json={"metadata": {"labels": patch}},
                ssl=self._ssl_context(),
                timeout=self.request_timeout,
            ) as response:
                response.raise_for_status()
