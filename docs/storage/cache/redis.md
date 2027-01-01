# Redis / Valkey Cache

`RedisCacheBackend` (`sxm.api.storage.redis`) stores cache entries in Redis or Valkey, keyed `sxm-player:<key>` (so `channels/cli.json` becomes `sxm-player:channels/cli.json`). TTL is native: `SET … EX ttl`, rounding fractional TTLs _up_ so a 0.5s TTL lives ~1s; `ttl=None` (and no `default_ttl`) means no expiry. Connection/IO errors are logged at `DEBUG` and swallowed, matching the filesystem backend.

The client is injected; the factory builds it from `SXM_CACHE_URL`.

## Configuration

| Setting             | Default                    |
| ------------------- | -------------------------- |
| `SXM_CACHE_BACKEND` | `redis` or `valkey`        |
| `SXM_CACHE_URL`     | `redis://localhost:6379/0` |

Install: `pip install 'sxm-player[redis]'`.

## Related

- [Filesystem cache](filesystem.md)
- [Storage overview](../index.md)
