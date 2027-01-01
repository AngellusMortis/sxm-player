"""Tests for Credentials stored via SecretsBackend."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

import pytest

from sxm.api.clients.filesystem import FileSystemClient
from sxm.api.credentials import Credentials
from sxm.api.storage.file import FileSystemSecretsBackend


@pytest.fixture(name="backend")
def backend_fixture(tmp_path: Path) -> FileSystemSecretsBackend:
    """Return a filesystem secrets backend rooted in a tmp dir."""
    return FileSystemSecretsBackend(
        FileSystemClient(tmp_path, dir_mode=0o700, file_mode=0o600)
    )


async def test_credentials_round_trip(backend: FileSystemSecretsBackend) -> None:
    """Test save then load returns the same model."""
    creds = Credentials(household_id="h", refresh_token="tok")
    await creds.save(backend)
    loaded = await Credentials.load(backend)
    assert loaded is not None
    assert loaded.refresh_token == "tok"


async def test_credentials_missing_loads_none(
    backend: FileSystemSecretsBackend,
) -> None:
    """Test load returns None when nothing is stored."""
    assert await Credentials.load(backend) is None


async def test_credentials_delete_is_noop_when_missing(
    backend: FileSystemSecretsBackend,
) -> None:
    """Test delete of a missing entry does not raise."""
    await Credentials.delete(backend)


async def test_credentials_export_deletes_from_store(
    backend: FileSystemSecretsBackend, tmp_path: Path
) -> None:
    """Test export writes 0600 JSON and removes the stored entry."""
    await Credentials(household_id="h", refresh_token="tok").save(backend)
    out = tmp_path / "creds.json"
    assert await Credentials.export(out, backend) is True
    assert await Credentials.load(backend) is None
    assert out.stat().st_mode & 0o777 == 0o600
    assert Credentials.model_validate_json(out.read_text()).refresh_token == "tok"


async def test_credentials_export_missing_returns_false(
    backend: FileSystemSecretsBackend, tmp_path: Path
) -> None:
    """Test export with nothing stored returns False."""
    assert await Credentials.export(tmp_path / "x.json", backend) is False


async def test_credentials_import_round_trip(
    backend: FileSystemSecretsBackend, tmp_path: Path
) -> None:
    """Test import stores the file's credentials."""
    path = tmp_path / "creds.json"
    path.write_text(
        Credentials(household_id="h", refresh_token="tok").model_dump_json()
    )
    await Credentials.import_from(path, backend)
    loaded = await Credentials.load(backend)
    assert loaded is not None
    assert loaded.refresh_token == "tok"
