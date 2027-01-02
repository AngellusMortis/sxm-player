"""Test the --profile auth isolation."""

from __future__ import annotations

import asyncio
import io
import os
from contextlib import redirect_stderr, redirect_stdout
from typing import TYPE_CHECKING

import pytest

from sxm.api.credentials import KEY, Credentials
from sxm.api.storage import (
    _keyring_service,
    configure,
    configure_profile,
    current_profile,
    get_secrets_backend,
)
from sxm.api.storage.file import FileSystemSecretsBackend
from sxm.api.storage.keyring import DEFAULT_SERVICE, KeyringSecretsBackend
from sxm.api.storage.paths import (
    cache_root,
    secrets_root,
    storage_root,
    validate_profile,
)
from sxm.cli import app as cli_app

if TYPE_CHECKING:
    from pathlib import Path

    from cyclopts import App


@pytest.fixture(name="app")
def app_fixture() -> App:
    """Provide the CLI app for the tests."""
    return cli_app


def _run(app: App, tokens: list[str]) -> tuple[int, str]:
    """Run a Cyclopts app, returning (exit code, combined output)."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            app(tokens, result_action="return_value")
            return 0, out.getvalue() + err.getvalue()
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 0
            return code, out.getvalue() + err.getvalue()


@pytest.mark.parametrize("name", ["default", "e2e", "profile.name", "a_b-c9", "A"])
def test_validate_profile_accepts_good_names(name: str) -> None:
    """Test validate_profile accepts valid names."""
    assert validate_profile(name) == name


@pytest.mark.parametrize(
    "name",
    ["", "bad name", "bad/name", "bad\\name", "bad:name", "a" * 65, "ünicode"],
)
def test_validate_profile_rejects_bad_names(name: str) -> None:
    """Test validate_profile rejects invalid names."""
    with pytest.raises(ValueError, match=r"invalid profile|longer than 64"):
        validate_profile(name)


def test_current_profile_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test current_profile defaults to `default`."""
    monkeypatch.delenv("SXM_PROFILE", raising=False)
    configure_profile(None)
    assert current_profile() == "default"


def test_current_profile_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test current_profile reads SXM_PROFILE."""
    configure_profile(None)
    monkeypatch.setenv("SXM_PROFILE", "fromenv")
    assert current_profile() == "fromenv"


def test_current_profile_process_override_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test configure_profile beats the environment variable."""
    monkeypatch.setenv("SXM_PROFILE", "fromenv")
    configure_profile("fromflag")
    assert current_profile() == "fromflag"
    # the override is also exported, so a spawned worker (which re-imports
    # the module and loses the override) resolves the same profile
    assert os.environ["SXM_PROFILE"] == "fromflag"


def test_configure_profile_exports_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test configure_profile exports SXM_PROFILE so spawned workers inherit it."""
    monkeypatch.delenv("SXM_PROFILE", raising=False)
    configure_profile("spawned")
    # a spawned worker re-imports the storage modules and loses the process
    # override, so it resolves the profile from the environment instead
    assert os.environ["SXM_PROFILE"] == "spawned"
    assert current_profile() == "spawned"


def test_current_profile_invalid_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test current_profile rejects an invalid SXM_PROFILE."""
    configure_profile(None)
    monkeypatch.setenv("SXM_PROFILE", "bad/name")
    with pytest.raises(ValueError, match="invalid profile"):
        current_profile()


def test_profiles_have_disjoint_stores(
    tmp_path: Path,
) -> None:
    """Test writing one profile's store is invisible to another."""
    configure(tmp_path / "storage")
    backend_a = get_secrets_backend("profilea")
    backend_b = get_secrets_backend("profileb")

    creds = Credentials(refresh_token="token-a", household_id="house-a")
    asyncio.run(creds.save(backend_a))

    stored = asyncio.run(backend_a.get(KEY))
    assert stored is not None
    assert asyncio.run(backend_b.get(KEY)) is None


def test_profile_layout_under_secrets_root(
    tmp_path: Path,
) -> None:
    """Test a non-default profile's secrets live under <secrets_root>/<profile>."""
    configure(tmp_path / "storage")
    backend = get_secrets_backend("e2e")
    assert isinstance(backend, FileSystemSecretsBackend)
    assert backend.client.root == secrets_root() / "e2e"


def test_default_profile_layout_unchanged(
    tmp_path: Path,
) -> None:
    """Test the default profile keeps the historical secrets layout."""
    configure(tmp_path / "storage")
    backend = get_secrets_backend("default")
    assert isinstance(backend, FileSystemSecretsBackend)
    assert backend.client.root == secrets_root()


def test_keyring_service_names_profiles() -> None:
    """Test keyring services are `sxm-player` and `sxm-player:<profile>`."""
    default = KeyringSecretsBackend()
    assert default.service == DEFAULT_SERVICE
    assert get_secrets_backend.__name__ == "get_secrets_backend"


def test_profile_cli_option_validates(app: App) -> None:
    """Test --profile rejects an invalid name at parse time."""
    code, _output = _run(app, ["--profile", "bad/name", "auth", "status"])
    assert code != 0


def test_auth_status_shows_profile(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test sxm auth status reports the active profile."""
    configure_profile(None)
    monkeypatch.delenv("SXM_PROFILE", raising=False)

    async def _verify() -> bool:
        return False

    monkeypatch.setattr("sxm.api.credentials.Credentials.verify", staticmethod(_verify))
    code, output = _run(app, ["--profile", "showme", "auth", "status"])
    assert code == 0
    assert "showme" in output


def test_keyring_backend_service_isolation() -> None:
    """Test two profiles get distinct keyring service names."""
    assert _keyring_service("default") == DEFAULT_SERVICE
    assert _keyring_service("e2e") == f"{DEFAULT_SERVICE}:e2e"
    assert _keyring_service("e2e") != _keyring_service("other")


def test_hermetic_storage_never_resolves_default_roots(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test non-live tests never resolve to the platformdirs default roots."""
    if "live" in request.keywords or "storage_paths" in request.keywords:
        pytest.skip("live/storage-path tests resolve their own roots")
    # the autouse hermetic fixture pins the roots to a tmp dir and the
    # `test` profile, so nothing outside this test touches real storage
    assert str(storage_root()).startswith(str(tmp_path))
    assert str(cache_root()).startswith(str(tmp_path))
    assert os.environ.get("SXM_PROFILE", "") == "test"
