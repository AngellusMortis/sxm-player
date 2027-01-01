# System Keyring Secrets

`KeyringSecretsBackend` (`sxm.api.storage.keyring`) stores secrets in the OS keyring — macOS Keychain, GNOME Keyring, or KWallet — under service `sxm-player`, username = key. Values are base64-encoded inside the backend, so the interface still sees opaque bytes. Sync `keyring` calls run via `asyncio.to_thread`; `set`/`delete` raise on backend errors, and deleting a missing entry is a no-op.

## How the Keyring Works

The `keyring` library picks a backend for the OS at first use: on macOS it talks to the login Keychain through the Security framework, and on Linux it tries the Secret Service (GNOME Keyring via D-Bus) first, then KWallet, then a `fail` backend that stores nothing. The backend is chosen by probing, not by configuration, so a machine with no keyring daemon running falls back to `fail` and every write silently vanishes. The factory detects that: `is_keyring_supported()` writes and reads back a sentinel entry (`__sxm-player-probe__` under service `sxm-player`) and rejects the `fail` backend, so a broken keyring degrades to the filesystem backend with an _insecure_ warning rather than losing secrets.

Secrets are therefore only as durable as the daemon: the entry lives in the OS keyring database, unlocked when the user logs in, and is gone if the daemon or the database is gone. On macOS the entry is tied to the login keychain; on Linux it is tied to the Secret Service collection, which is usually unlocked by the desktop session (GNOME/KDE) or by `dbus-daemon` + `gnome-keyring-daemon`.

## Default Selection

When `SXM_SECRETS_BACKEND` is unset, the factory probes support with `is_keyring_supported()`: it writes and reads back a sentinel entry and confirms the active backend is not the `fail` backend. A successful round-trip selects this backend; anything else falls back to [filesystem secrets](filesystem.md) with an _insecure_ warning.

Set `SXM_SECRETS_BACKEND=keyring` to force it (and fail loudly if unsupported at use time), or `SXM_SECRETS_BACKEND=filesystem` to skip the probe.

`keyring` is a core dependency, installed by default.

## Troubleshooting

The probe fails (and the factory falls back to filesystem) when the keyring daemon is not running, the collection is locked, or the backend is `fail`. Check which backend is active with `python -c "import keyring; print(keyring.get_keyring())"` and work through the likely cause for the OS. The `keyring` package's own README has more setup detail: [headless Linux](https://github.com/jaraco/keyring/#using-keyring-on-headless-linux-systems), [headless Linux in a Docker container](https://github.com/jaraco/keyring/#using-keyring-on-headless-linux-systems-in-a-docker-container), and [macOS compatibility](https://github.com/jaraco/keyring/#compatibility---macos).

### Linux: Secret Service / GNOME Keyring

- **No daemon running (most common):** the `fail` backend is selected because D-Bus has no Secret Service. Start it: `dbus-launch` (or `systemctl --user start dbus`) then `gnome-keyring-daemon --start --components=secrets`. On a systemd desktop, `systemctl --user enable --now gnome-keyring-daemon` and log out/in.
- **Headless / no desktop session:** `gnome-keyring-daemon` needs a session bus. Run `eval "$(dbus-launch --sh-syntax)"` first, or use `secret-tool`/`keyctl` after starting the daemon; without a bus the probe always fails.
- **Locked collection:** the daemon runs but the default collection is locked (no unlock prompt in a terminal). Unlock it: `echo "$PASSWORD" | gnome-keyring-daemon --unlock` (or `secret-tool lock`/`unlock` via `busctl`), then retry.
- **KWallet instead of GNOME:** if `keyring` selects KWallet, make sure `kwalletd`/`kwalletd6` is running and unlocked (`systemctl --user start plasma-kwallet`) and that `kwallet-query` can read it; otherwise install `gnome-keyring` so the Secret Service backend wins.

### macOS: Keychain

- **Login keychain locked:** unlock it with `security unlock-keychain ~/Library/Keychains/login.keychain-db` (prompt for the login password) and retry; the probe writes to the login keychain.
- **Keychain access prompt blocked:** if the Security Agent cannot prompt (SSH session, no GUI), the write blocks or fails. Run `sxm` from a GUI session, or pre-authorize with `security add-generic-password -s sxm-player -a credentials.json -w <value>` once.
- **Backend is `fail`:** `security show-keychain-info` should list the login keychain; if it does not, the keychain is missing — create it with `security create-keychain -P` and set it as default with `security default-keychain`.

If the probe still fails, set `SXM_SECRETS_BACKEND=filesystem` explicitly (the warning tells you so) or use the [Kubernetes secrets](kubernetes.md) backend.

## Related

- [Filesystem secrets](filesystem.md)
- [Kubernetes secrets](kubernetes.md)
- [Storage overview](../index.md)
- [`keyring` README](https://github.com/jaraco/keyring/)
