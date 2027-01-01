# Filesystem Storage

`FileSystemStorageBackend` (`sxm.api.storage.file`) is the `StorageBackend` implementation: whole-file reads/writes, `ls`/`stat`/`copy`/`move`/`delete`, and an `open` context manager yielding an `aiofiles` handle. It is strict — reads return `None` only for a missing key, writes raise on I/O errors.

`archive`/`streams` always use it, rooted at `SXM_DATA_DIR/files` (default `platformdirs.user_data_dir("sxm-player")/files`). Processed files go through `get_processed_storage_backend()`, which reads `SXM_STORAGE_BACKEND` (only `filesystem` today); a future `StorageBackend` implementation would be added there.

## Configuration

| Setting               | Default                          |
| --------------------- | -------------------------------- |
| `SXM_STORAGE_BACKEND` | `filesystem`                     |
| `SXM_DATA_DIR`        | platformdirs user data directory |

## Related

- [Storage overview](../index.md)
