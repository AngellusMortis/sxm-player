"""Kubernetes Secret secrets backend."""

from __future__ import annotations

import base64
from typing import Protocol, cast, override

from kubernetes_asyncio.client import ApiClient, CoreV1Api, V1Secret

from sxm.api.storage.base import SecretsBackend

_HTTP_NOT_FOUND = 404


class _SecretClient(Protocol):
    async def read_namespaced_secret(self, name: str, namespace: str) -> V1Secret: ...

    async def patch_namespaced_secret(
        self, name: str, namespace: str, body: V1Secret, **kwargs: object
    ) -> V1Secret: ...


class KubernetesSecretsBackend(SecretsBackend):
    """Secrets in one Kubernetes Secret's `data` entries."""

    def __init__(
        self,
        *,
        namespace: str,
        name: str = "sxm-player",
        api: _SecretClient | None = None,
    ) -> None:
        self.namespace = namespace
        self.name = name
        self._api = api

    @property
    def api(self) -> _SecretClient:
        """Return the injected (or default) CoreV1 API client."""
        if self._api is None:
            self._api = cast("_SecretClient", CoreV1Api(ApiClient()))
        return self._api

    @override
    async def get(self, key: str) -> bytes | None:
        try:
            secret = await self.api.read_namespaced_secret(self.name, self.namespace)
        except Exception as exc:
            if getattr(exc, "status", None) == _HTTP_NOT_FOUND:
                return None
            raise
        entry = (secret.data or {}).get(key)
        return None if entry is None else base64.b64decode(entry)

    @override
    async def set(self, key: str, value: bytes) -> None:
        body = V1Secret(data={key: base64.b64encode(value).decode("ascii")})
        await self.api.patch_namespaced_secret(self.name, self.namespace, body=body)

    @override
    async def delete(self, key: str) -> None:
        try:
            secret = await self.api.read_namespaced_secret(self.name, self.namespace)
        except Exception as exc:
            if getattr(exc, "status", None) == _HTTP_NOT_FOUND:
                return
            raise
        data = dict(secret.data or {})
        if key not in data:
            return
        del data[key]
        await self.api.patch_namespaced_secret(
            self.name,
            self.namespace,
            body=V1Secret(data=data),
        )
