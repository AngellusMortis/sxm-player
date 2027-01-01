# Filesystem Secrets

`FileSystemSecretsBackend` (`sxm.api.storage.file`) stores secrets as plaintext files under the secrets root, with `0700` directories and `0600` files. It is strict: reads return `None` only for a missing file, and `set`/`delete` raise on I/O errors.

It is used only when `SXM_SECRETS_BACKEND=filesystem` explicitly, or as the fallback when the env var is unset and the keyring probe fails. In both cases the factory logs a warning that it is insecure and the user should configure `SXM_SECRETS_BACKEND` or resolve the keyring issues.

## Configuration

| Setting               | Default                                           |
| --------------------- | ------------------------------------------------- |
| `SXM_SECRETS_BACKEND` | `filesystem` (explicit) or keyring-probe fallback |
| `SXM_DATA_DIR`        | platformdirs user data directory                  |

## Related

- [System keyring secrets](keyring.md)
- [Kubernetes secrets](kubernetes.md)
- [Storage overview](../index.md)
