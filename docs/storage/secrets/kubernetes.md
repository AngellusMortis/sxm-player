# Kubernetes Secrets

`KubernetesSecretsBackend` (`sxm.api.storage.kubernetes`) stores secrets in a single Kubernetes `Secret` named `sxm-player` in the configured namespace; each key is one `data` entry. The API transport handles base64, so the interface still sees bytes. `set`/`delete` patch one entry (concurrent writers are last-writer-wins); `get` returns `None` only for a missing entry or Secret.

The client is injected; the factory builds a `CoreV1Api` client (in-cluster or kubeconfig).

## Configuration

| Setting                 | Default            |
| ----------------------- | ------------------ |
| `SXM_SECRETS_BACKEND`   | `kubernetes`       |
| `SXM_SECRETS_NAMESPACE` | `default`          |
| `KUBECONFIG`            | kubeconfig default |

Install: `pip install 'sxm[kubernetes]'`.

## Related

- [System keyring secrets](keyring.md)
- [Filesystem secrets](filesystem.md)
- [Storage overview](../index.md)
