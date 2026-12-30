"""
Filesystem implementations of the storage backends.

`FileSystemClient` maps a logical key to a file under a root and does
safe atomic I/O. `FileSystemCacheBackend` adds TTL expiry and a lenient
contract; `FileSystemSecretsBackend` adds strict errors and restrictive
permissions. Both compose the client.

Every method is `async` and no blocking I/O runs on the event loop:
reads and writes go through `aiofiles`, and the remaining `pathlib`
metadata calls (`is_file`, `mkdir`, `chmod`, `unlink`, `stat`) run in a
thread via `asyncio.to_thread`.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any, cast

import aiofiles

from sxm.api.storage.base import FileStat

_META_SUFFIX = ".meta"

_OPEN_WRITE_MODES = frozenset({"wb", "w", "ab", "a"})


def _validate_key(key: str) -> tuple[str, ...]:
    """Split a logical key into segments, rejecting anything unsafe."""
    if not key:
        msg = "storage key must not be empty"
        raise ValueError(msg)
    if "\x00" in key or "\\" in key:
        msg = f"storage key {key!r} must not contain NUL or backslash characters"
        raise ValueError(msg)
    if key.startswith("/"):
        msg = f"storage key {key!r} must be relative, not absolute"
        raise ValueError(msg)
    segments = key.split("/")
    for segment in segments:
        if not segment or segment in (".", ".."):
            msg = f"storage key {key!r} contains an empty, '.', or '..' segment"
            raise ValueError(msg)
    if segments[-1].endswith(_META_SUFFIX):
        msg = f"storage key {key!r} must not end in {_META_SUFFIX!r}"
        raise ValueError(msg)
    return tuple(segments)


class FileSystemClient:
    """
    A key-to-file store rooted at a directory.

    Knows nothing about cache/secrets semantics. `write` is atomic:
    a temp file in the same directory (created with `tempfile.mkstemp`,
    so never wider than 0600), chmod to the configured file mode, then
    `os.replace`.
    """

    def __init__(
        self,
        root: Path | str,
        *,
        dir_mode: int = 0o755,
        file_mode: int = 0o644,
    ) -> None:
        self.root = Path(root).resolve()
        self.dir_mode = dir_mode
        self.file_mode = file_mode

    def path_for(self, key: str) -> Path:
        """Resolve `key` to a file inside the root, validating it first."""
        segments = _validate_key(key)
        resolved = self.root.joinpath(*segments).resolve()
        if not resolved.is_relative_to(self.root):
            msg = f"storage key {key!r} resolves outside the storage root"
            raise ValueError(msg)
        return resolved

    async def get_file(self, key: str) -> Path | None:
        """Return the existing file for `key`, or None."""
        path = self.path_for(key)
        return path if await asyncio.to_thread(path.is_file) else None

    async def read(self, key: str) -> bytes | None:
        """Read the file for `key`, or None when missing."""
        path = await self.get_file(key)
        if path is None:
            return None
        async with aiofiles.open(path, "rb") as file:
            return cast("bytes", await file.read())

    async def read_text(self, key: str, *, encoding: str = "utf-8") -> str | None:
        """Read the file for `key` as text, or None when missing."""
        path = await self.get_file(key)
        if path is None:
            return None
        async with aiofiles.open(path, encoding=encoding) as file:
            return cast("str", await file.read())

    async def write(self, key: str, data: bytes) -> None:
        """Atomically write `data` to the file for `key`."""
        path = self.path_for(key)
        await self._mkdir_parents(path.parent)
        await self._atomic_write(path, data)

    async def write_text(self, key: str, data: str, *, encoding: str = "utf-8") -> None:
        """Atomically write `data` as text to the file for `key`."""
        path = self.path_for(key)
        await self._mkdir_parents(path.parent)
        _fd, temp_name = await asyncio.to_thread(
            tempfile.mkstemp,
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        await asyncio.to_thread(os.close, _fd)
        temp_path = Path(cast("str", temp_name))
        try:
            async with aiofiles.open(temp_path, "w", encoding=encoding) as temp_file:
                await temp_file.write(data)
            await asyncio.to_thread(temp_path.chmod, self.file_mode)
            await asyncio.to_thread(temp_path.replace, path)
        except BaseException:
            await asyncio.to_thread(temp_path.unlink, missing_ok=True)
            raise

    async def delete(self, key: str) -> None:
        """Remove the file for `key`; a missing file is a no-op."""
        await asyncio.to_thread(self.path_for(key).unlink, missing_ok=True)

    async def exists(self, key: str) -> bool:
        """Return whether a file for `key` exists."""
        return await self.get_file(key) is not None

    async def modified_at(self, key: str) -> float | None:
        """Return the file's modification time, or None when missing."""
        path = await self.get_file(key)
        if path is None:
            return None
        return await asyncio.to_thread(lambda: path.stat().st_mtime)

    async def ls(self, key: str) -> list[str]:
        """Return sorted entry names in the dir `key`."""

        def _list() -> list[str]:
            path = self.path_for(key)
            if not path.is_dir():
                if path.exists():
                    msg = f"storage key {key!r} is not a directory"
                    raise NotADirectoryError(msg)
                msg = f"storage key {key!r} is missing"
                raise FileNotFoundError(msg)
            return sorted(p.name for p in path.iterdir())

        return await asyncio.to_thread(_list)

    async def stat(self, key: str) -> FileStat:
        """Return metadata for the file (or dir) `key`."""

        def _stat() -> FileStat:
            result = self.path_for(key).stat()
            return FileStat(
                size=result.st_size,
                mtime=result.st_mtime,
                is_dir=Path(self.path_for(key)).is_dir(),
            )

        return await asyncio.to_thread(_stat)

    async def copy(self, source_key: str, dest_key: str) -> None:
        """Copy `source_key` to `dest_key`, keeping the source."""
        source = self.path_for(source_key)
        dest = self.path_for(dest_key)
        await self._mkdir_parents(dest.parent)
        await asyncio.to_thread(shutil.copyfile, source, dest)

    async def move(self, source_key: str, dest_key: str) -> None:
        """Move `source_key` to `dest_key`, removing the source."""
        source = self.path_for(source_key)
        dest = self.path_for(dest_key)
        await self._mkdir_parents(dest.parent)
        await asyncio.to_thread(source.replace, dest)

    @asynccontextmanager
    async def open(self, key: str, mode: str = "rb") -> AsyncGenerator[Any]:
        """Open `key` in `mode` and yield the async file handle."""
        if mode not in {"rb", "r", "wb", "w", "ab", "a"}:
            msg = f"storage open mode {mode!r} is not supported"
            raise ValueError(msg)
        path = self.path_for(key)
        if mode in _OPEN_WRITE_MODES:
            await self._mkdir_parents(path.parent)
        async with aiofiles.open(path, mode) as file:
            yield file

    async def _mkdir_parents(self, directory: Path) -> None:
        """
        Create `directory` (and missing parents) under the root.

        Only directories this call creates get `dir_mode` explicitly;
        an existing root is never chmodded.
        """
        missing: list[Path] = []
        cursor = directory
        while cursor.is_relative_to(self.root):
            if await asyncio.to_thread(cursor.exists):
                break
            missing.append(cursor)
            if cursor == self.root:
                break
            cursor = cursor.parent
        await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=True)
        for path in reversed(missing):
            await asyncio.to_thread(path.chmod, self.dir_mode)

    async def _atomic_write(self, path: Path, data: bytes) -> None:
        _fd, temp_name = await asyncio.to_thread(
            tempfile.mkstemp,
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        await asyncio.to_thread(os.close, _fd)
        temp_path = Path(cast("str", temp_name))
        try:
            async with aiofiles.open(temp_path, "wb") as temp_file:
                await temp_file.write(data)
            await asyncio.to_thread(temp_path.chmod, self.file_mode)
            await asyncio.to_thread(temp_path.replace, path)
        except BaseException:
            await asyncio.to_thread(temp_path.unlink, missing_ok=True)
            raise
