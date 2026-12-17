"""Console script for sxm."""

import logging

import typer

from sxm import (
    QualitySize,
    RegionChoice,
    SXMClient,
    XMLiveChannel,
    XMSong,
    run_http_server,
)

app = typer.Typer()

OPTION_USERNAME = typer.Option(
    ..., "--username", "-U", help="SXM username", prompt=True, envvar="SXM_USERNAME"
)
OPTION_PASSWORD = typer.Option(
    ...,
    "--password",
    "-P",
    help="SXM password",
    prompt=True,
    hide_input=True,
    envvar="SXM_PASSWORD",
)
OPTION_PORT = typer.Option(
    9999, "--port", "-p", help="Port to run SXM server on", envvar="SXM_PORT"
)
OPTION_HOST = typer.Option(
    "127.0.0.1", "--host", "-h", help="IP to bind SXM server to", envvar="SXM_HOST"
)
OPTION_VERBOSE = typer.Option(
    False, "--verbose", "-v", help="Enable debug logging", envvar="SXM_DEBUG"
)
OPTION_QUIET = typer.Option(
    False,
    "--quiet",
    "-Q",
    help="Reduce logging verbosity (ERROR level)",
    envvar="SXM_QUIET",
)
OPTION_REGION = typer.Option(
    RegionChoice.US,
    "--region",
    "-r",
    help="No longer used: SXM stopped taking a region. Kept for compatibility",
    envvar="SXM_REGION",
)
OPTION_QUALITY = typer.Option(
    QualitySize.LARGE_256k,
    "--quality",
    "-q",
    help="Sets stream quality.",
    envvar="SXM_QUALITY",
)
OPTION_PRECACHE = typer.Option(
    True,
    "--precache/--no-precache",
    help="Enable or disable precaching AAC chunks",
    envvar="SXM_PRECACHE",
)
ARGUMENT_CHANNEL = typer.Argument(..., help="SXM channel to check")


def _setup_logging(verbose: bool, quiet: bool) -> None:
    if verbose:
        logging.basicConfig(level=logging.DEBUG)
    elif quiet:
        logging.basicConfig(level=logging.ERROR)
    else:
        logging.basicConfig(level=logging.INFO)


@app.command()
def server(
    username: str = OPTION_USERNAME,
    password: str = OPTION_PASSWORD,
    port: int = OPTION_PORT,
    host: str = OPTION_HOST,
    verbose: bool = OPTION_VERBOSE,
    quiet: bool = OPTION_QUIET,
    region: RegionChoice = OPTION_REGION,
    quality: QualitySize = OPTION_QUALITY,
    precache: bool = OPTION_PRECACHE,
) -> int:
    """SXM proxy command line application."""

    _setup_logging(verbose, quiet)
    sxm = SXMClient(username, password, region=region, quality=quality)
    run_http_server(sxm, port, ip=host, precache=precache)
    return 0


@app.command()
def list_channels(
    username: str = OPTION_USERNAME,
    password: str = OPTION_PASSWORD,
    verbose: bool = OPTION_VERBOSE,
    quiet: bool = OPTION_QUIET,
    region: RegionChoice = OPTION_REGION,
    quality: QualitySize = OPTION_QUALITY,
) -> int:
    """Lists all available SXM channels."""

    _setup_logging(verbose, quiet)
    sxm = SXMClient(username, password, region=region, quality=quality)
    lineup = list(sxm.channels.values())
    l1 = max(len(x.id) for x in lineup)
    l2 = max(len(str(x.channel_number)) for x in lineup)
    l3 = max(len(x.name) for x in lineup)

    typer.echo(f"{'ID'.ljust(l1)} | {'Num'.ljust(l2)} | {'Name'.ljust(l3)}")
    for channel in lineup:
        channel_id = channel.id.ljust(l1)[:l1]
        channel_num = str(channel.channel_number).ljust(l2)[:l2]
        channel_name = channel.name.ljust(l3)[:l3]
        typer.echo(f"{channel_id} | {channel_num} | {channel_name}")
    return 0


@app.command()
def now_playing(
    channel_id: str = ARGUMENT_CHANNEL,
    username: str = OPTION_USERNAME,
    password: str = OPTION_PASSWORD,
    verbose: bool = OPTION_VERBOSE,
    quiet: bool = OPTION_QUIET,
    region: RegionChoice = OPTION_REGION,
    quality: QualitySize = OPTION_QUALITY,
) -> int:
    """Gets the currently playing song on a SXM channel."""

    _setup_logging(verbose, quiet)
    sxm = SXMClient(username, password, region=region, quality=quality)

    channel = sxm.get_channel(channel_id)
    if channel is None:
        typer.echo(f"No channel found for '{channel_id}'")
        raise typer.Exit(code=1)

    data = sxm.get_now_playing(channel)
    try:
        if data is None or data["messages"][0]["code"] != 100:
            typer.echo(f"Could not get live channel data for '{channel_id}'")
            raise typer.Exit(code=1)
        live = XMLiveChannel.from_dict(data["moduleList"]["modules"][0])
    except (KeyError, IndexError):
        typer.echo("Error parsing SXM live channel response")
        raise typer.Exit(code=1) from None

    cut = live.get_latest_cut()
    if cut is None:
        typer.echo(f"Could not get latest cut for '{channel_id}'")
        raise typer.Exit(code=1)

    typer.echo(f"Currently playing on {channel_id}:")
    typer.echo(f"  Title: {cut.cut.title}")
    if cut.cut.artists:
        typer.echo(f"  Artist: {cut.cut.artists[0].name}")
    if isinstance(cut.cut, XMSong) and cut.cut.album is not None:
        typer.echo(f"  Album: {cut.cut.album.title}")
    return 0


def main():
    """Entrypoint for the SXM CLI."""
    app()


if __name__ == "__main__":
    main()
