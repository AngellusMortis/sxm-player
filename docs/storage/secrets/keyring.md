# System Keyring Secrets

`KeyringSecretsBackend` (`sxm.api.storage.keyring`) stores secrets in the OS keyring — macOS Keychain, GNOME Keyring, KWallet, or Windows Credential Manager — under service `sxm-player`, username = key. Values are base64-encoded inside the backend, so the interface still sees opaque bytes. Sync `keyring` calls run via `asyncio.to_thread`; `set`/`delete` raise on backend errors, and deleting a missing entry is a no-op.

## Default Selection

When `SXM_SECRETS_BACKEND` is unset, the factory probes support with `is_keyring_supported()`: it writes and reads back a sentinel entry and confirms the active backend is not the `fail` backend. A successful round-trip selects this backend; anything else falls back to [filesystem secrets](filesystem.md) with an _insecure_ warning.

Set `SXM_SECRETS_BACKEND=keyring` to force it (and fail loudly if unsupported at use time), or `SXM_SECRETS_BACKEND=filesystem` to skip the probe.

`keyring` is a core dependency, installed by default.

## Related

- [Filesystem secrets](filesystem.md)
- [Kubernetes secrets](kubernetes.md)
- [Storage overview](../index.md)
