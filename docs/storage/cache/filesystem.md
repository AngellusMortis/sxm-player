# Filesystem Cache

`FileSystemCacheBackend` (`sxm.api.storage.file`) stores cache entries as files under the cache root, with a `<key>.meta` sidecar JSON holding the expiry epoch. It is the default (`SXM_CACHE_BACKEND=filesystem` or unset) and needs no extra install.

Expiry is enforced on `get` from the sidecar; `set` with no TTL drops any stale sidecar so the entry never expires. `OSError`s on read/write/delete are logged at `DEBUG` and swallowed — an unwritable cache degrades to a miss.

## Configuration

| Setting             | Default                           |
| ------------------- | --------------------------------- |
| `SXM_CACHE_BACKEND` | `filesystem`                      |
| `SXM_CACHE_DIR`     | platformdirs user cache directory |

## Related

- [Redis / Valkey cache](redis.md)
- [Storage overview](../index.md)
