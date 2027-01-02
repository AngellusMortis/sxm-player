"""sxm auth commands."""

from __future__ import annotations

from typing import Annotated

from cyclopts import App, Parameter

from sxm.cli import (
    NOT_LOGGED_IN,
    _error,
    _fail_already_logged_in,
    _fail_not_logged_in,
    _verify_logged_in,
)

auth_app = App(name="auth")


@auth_app.command
def status() -> None:
    """Verify stored credentials still refresh against SXM."""
    from sxm.api.storage import current_profile  # noqa: PLC0415

    if _verify_logged_in():
        print(f"Logged in (profile {current_profile()}).")  # noqa: T201
    else:
        _error(f"{NOT_LOGGED_IN} (profile {current_profile()})")


@auth_app.command
def login() -> None:
    """Link this install: enter the printed code on the printed URL."""
    import asyncio  # noqa: PLC0415

    import httpx  # noqa: PLC0415

    from sxm.api.linking import link_device  # noqa: PLC0415

    if _verify_logged_in():
        _fail_already_logged_in()

    async def run() -> None:
        async with httpx.AsyncClient() as client:
            creds = await link_device(
                client,
                on_code=lambda url, code: print(  # noqa: T201
                    f"Enter this code on the URL below:\n{code}\n{url}",
                    flush=True,
                ),
            )
        await creds.save()
        print("Linked. Credentials saved to the secrets backend.")  # noqa: T201

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        print("Cancelled", flush=True)  # noqa: T201


OPTION_EXPORT_PATH = Annotated[
    str,
    Parameter(name="PATH", help="File to write (default: credentials.json)"),
]
OPTION_EXPORT_YES = Annotated[
    bool,
    Parameter(name="-y", help="Skip the confirmation prompt"),
]


@auth_app.command
def export(
    path: OPTION_EXPORT_PATH = "credentials.json",
    *,
    yes: OPTION_EXPORT_YES = False,
) -> None:
    """Export stored credentials to a .json file, deleting them locally."""
    import asyncio  # noqa: PLC0415
    import pathlib  # noqa: PLC0415

    from sxm.api.credentials import Credentials  # noqa: PLC0415

    if not _verify_logged_in():
        _fail_not_logged_in()
    if not yes:
        print(  # noqa: T201
            f"Exporting to {path} deletes the credentials from the local store. "
            "The refresh token rotates on use, so only one instance can use "
            "the credentials at a time. Continue?",
            flush=True,
        )
        if input("y/N: ") not in ("y", "Y", "yes", "Yes"):
            print("Cancelled.")  # noqa: T201
            return
    if asyncio.run(Credentials.export(pathlib.Path(path))):
        print(f"Exported credentials to {path} (deleted from local store).")  # noqa: T201
    else:
        _error("No stored credentials to export.")
        raise SystemExit(1)


OPTION_IMPORT_PATH = Annotated[
    str, Parameter(name="PATH", help="Exported credentials .json")
]


@auth_app.command(name="import")
def import_(
    path: OPTION_IMPORT_PATH,
) -> None:
    """Import credentials from a .json file into the local secrets store."""
    import asyncio  # noqa: PLC0415
    import pathlib  # noqa: PLC0415

    from sxm.api.credentials import Credentials  # noqa: PLC0415

    if _verify_logged_in():
        _fail_already_logged_in()
    try:
        asyncio.run(Credentials.import_from(pathlib.Path(path)))
    except (OSError, ValueError) as exc:
        _error(f"Import failed: {exc}")
        raise SystemExit(1) from exc
    print(f"Imported credentials from {path}.")  # noqa: T201


@auth_app.command
def logout() -> None:
    """Delete stored passwordless credentials."""
    import asyncio  # noqa: PLC0415

    from sxm.api.credentials import Credentials  # noqa: PLC0415

    if not _verify_logged_in():
        _fail_not_logged_in()
    asyncio.run(Credentials.delete())
    print("Logged out.")  # noqa: T201
