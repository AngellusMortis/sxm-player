# Kubernetes Secrets

`KubernetesSecretsBackend` (`sxm.api.storage.kubernetes`) stores secrets in a single Kubernetes `Secret` named `sxm-player` in the configured namespace; each key is one `data` entry. The API transport handles base64, so the interface still sees bytes. `set`/`delete` patch one entry (concurrent writers are last-writer-wins); `get` returns `None` only for a missing entry or Secret.

The client is injected; the factory builds a `CoreV1Api` client (in-cluster or kubeconfig).

## Configuration

| Setting                 | Default            |
| ----------------------- | ------------------ |
| `SXM_SECRETS_BACKEND`   | `kubernetes`       |
| `SXM_SECRETS_NAMESPACE` | `default`          |
| `KUBECONFIG`            | kubeconfig default |

Install: `pip install 'sxm-player[kubernetes]'`.

## Importing from `sxm export`

`sxm auth export` writes a `Credentials` JSON file and deletes it from the local store. To run with it in Kubernetes, put that file into the Secret as one `data` entry:

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: sxm-player
  namespace: default
type: Opaque
data:
  credentials.json: <base64 of the exported credentials.json>
```

Generate the base64 value with `base64 -w0 credentials.json`. The entry key must be `credentials.json` (the logical key `Credentials` uses) and the value must be the whole exported JSON document, not individual fields. Set `SXM_SECRETS_BACKEND=kubernetes` and `SXM_SECRETS_NAMESPACE` to the Secret's namespace.

## Related

- [System keyring secrets](keyring.md)
- [Filesystem secrets](filesystem.md)
- [Storage overview](../index.md)
