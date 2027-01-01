# Storage Backends

Storage is split into three kinds, each behind an async interface in `sxm.api.storage` (`CacheBackend`, `SecretsBackend`, `StorageBackend`). Keys are logical `/`-separated strings and values are opaque bytes; backends map them to their native namespaces. Every method is `async def` and callers `await` each call.

| Kind    | Interface        | Lenient / strict                   | Used for                                |
| ------- | ---------------- | ---------------------------------- | --------------------------------------- |
| Cache   | `CacheBackend`   | Lenient — errors degrade to a miss | Channel lineup cache                    |
| Secrets | `SecretsBackend` | Strict — `set`/`delete` raise      | Credentials and tokens                  |
| Files   | `StorageBackend` | Strict                             | `archive`/`streams` and processed files |

Selection is env-only, in the factories in `sxm.api.storage` — nothing else imports a backend module directly, and a selected backend's package is imported lazily, so the base install stays lean.

## Cache Backends

- [Filesystem cache](cache/filesystem.md) — default, `SXM_CACHE_BACKEND=filesystem`
- [Redis / Valkey cache](cache/redis.md) — `SXM_CACHE_BACKEND=redis` or `valkey`, `SXM_CACHE_URL`

## Secrets Backends

- [Filesystem secrets](secrets/filesystem.md) — `SXM_SECRETS_BACKEND=filesystem`
- [System keyring secrets](secrets/keyring.md) — `SXM_SECRETS_BACKEND=keyring`, or the default when unset and supported
- [Kubernetes secrets](secrets/kubernetes.md) — `SXM_SECRETS_BACKEND=kubernetes`

When `SXM_SECRETS_BACKEND` is unset, the factory probes the system keyring (`is_keyring_supported`) and uses `KeyringSecretsBackend` when it can round-trip a sentinel entry, falling back to `FileSystemSecretsBackend` with an _insecure_ warning otherwise.

## File Storage Backends

- [Filesystem storage](files/filesystem.md) — always filesystem for `archive`/`streams`; `SXM_STORAGE_BACKEND` for processed files
