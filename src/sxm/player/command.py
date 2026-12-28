"""Provide the custom click command used for the player CLI."""

from __future__ import annotations

import contextlib
import importlib
import inspect
import pathlib
import tomllib
from typing import Any

import click
import typer
from typer.core import TyperCommand
from typing_extensions import override  # noqa: UP035  # typing.override is 3.12+, floor is 3.11

from sxm.player.players import BasePlayer

BASE_PLAYER = "sxm.player.players.BasePlayer "
CONFIG_FILE_PARAM_HINT = "'-c' / '--config-file'"


class ConfigCommandClass(TyperCommand):
    """Extend click's command to resolve the player class from options."""

    @override
    def make_context(
        self,
        info_name: str | None,
        args: list[str],
        parent: click.Context | None = None,
        **extra: Any,
    ) -> click.Context:
        config_file = self.get_config_file(args)
        if config_file is not None:
            config = self.load_config(config_file)
            extra["default_map"] = config

        return super().make_context(info_name, args, parent, **extra)

    @override
    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        parser = self.make_parser(ctx)
        options, _, _ = parser.parse_args(args=args.copy())

        # this early raw pass runs before the player's own options are
        # registered, so with ignore_unknown_options they fall into the
        # positional slot assigned to PLAYER_CLASS; a real class path
        # never starts with "-", so drop those tokens here
        raw_player_class = options.get("player_class")
        if isinstance(raw_player_class, str) and raw_player_class.startswith("-"):
            del options["player_class"]

        extra_args: list[str] = []
        # resolve PLAYER_CLASS wherever it came from — the raw parse for a
        # positional, its envvar, or the config-file default map — so the
        # player's own options register however the class was chosen
        player_class = self.get_player_class(ctx, options)
        if player_class is not None:
            player_params = player_class.get_params()
            self.params = self.params + player_params
            extra_args = [p.name for p in player_params if p.name]

        self.map_config_keys(ctx)
        result = super().parse_args(ctx, args)
        self.map_extra_args(ctx, extra_args)
        self.warn_unknown_config_keys(ctx)
        return result

    def map_config_keys(self, context: click.Context) -> None:
        """
        Rename config file keys from option names to parameter names.

        A config file key is the long name of its option (`format` for
        `--format`), while click reads its defaults by parameter name
        (`audio_format`).

        Parameters
        ----------
        context : click.Context
            The context whose default map holds the loaded config file.

        """
        config = context.default_map

        if config is None:
            return

        names = {param.name for param in self.params}
        for param in self.params:
            if not isinstance(param, click.Option):
                continue

            for opt in [*param.opts, *param.secondary_opts]:
                key = opt[2:].replace("-", "_")
                # a parameter's own name is a key click already reads
                if not opt.startswith("--") or key in names or key not in config:
                    continue

                value = config.pop(key)
                if param.is_bool_flag:
                    # the key says the flag is passed, which turns an off
                    # switch like `--no-precache` into `False`
                    if opt in param.secondary_opts:
                        value = not value
                    else:
                        value = param.flag_value if value else not param.flag_value
                config[param.name] = value

    def warn_unknown_config_keys(self, context: click.Context) -> None:
        """Report the config file keys that name no option of the command."""
        names = {param.name for param in self.params}
        unknown = [key for key in context.default_map or {} if key not in names]
        if unknown:
            typer.echo(
                f"Ignoring unrecognized config file keys: {' '.join(unknown)}",
                err=True,
            )

    def map_extra_args(self, context: click.Context, extra_args: list[str]) -> None:
        """Map extra arguments onto the command's options."""
        for arg in extra_args:
            if arg in context.params:
                param = context.params.pop(arg)
                context.meta[arg] = param

    def get_player_class(
        self, context: click.Context, options: dict[str, Any]
    ) -> type[BasePlayer] | None:
        """Resolve the player class for the current context."""
        player_param = None
        player_class = None

        for param in self.params:
            if param.human_readable_name == "PLAYER_CLASS":
                player_param = param
                break

        if player_param is not None:
            player_param.expose_value = False
            player_class, _ = player_param.handle_parse_result(context, options, [])
            player_param.expose_value = True
        return player_class  # type: ignore[ty:unsound-return]  # handle_parse_result returns Any

    def get_config_file(self, args: list[Any]) -> str | None:
        """Find the config file named by the given arguments."""
        config_file = None
        index = -1

        with contextlib.suppress(ValueError):
            index = args.index("-c")
        if index == -1:
            with contextlib.suppress(ValueError):
                index = args.index("--config-file")

        index += 1
        if index != 0 and len(args) > index:
            config_file = args[index]

        return config_file  # type: ignore[ty:unsound-return]  # args elements are Any

    def load_config(self, config_file: str) -> dict[str, Any]:
        # the config file is read ahead of click's own `exists`/`file_okay`
        # validation, so load failures must surface as usage errors here
        # rather than raw tracebacks
        """Load the config file into a dict."""
        try:
            with pathlib.Path(config_file).open("rb") as f:
                return tomllib.load(f)
        except OSError as err:
            msg = f"could not read config file {config_file}: {err.strerror or err}"
            raise typer.BadParameter(
                msg,
                param_hint=CONFIG_FILE_PARAM_HINT,
            ) from err
        except tomllib.TOMLDecodeError as err:
            msg = f"invalid TOML in config file {config_file}: {err}"
            raise typer.BadParameter(
                msg,
                param_hint=CONFIG_FILE_PARAM_HINT,
            ) from err


def _get_module(class_name: str) -> tuple[str, str]:
    module_path = "sxm.player.players"

    if "." in class_name:
        try:
            module_path, class_name = class_name.rsplit(".", 1)
        except ValueError as err:
            msg = f"{class_name} is not a Python path"
            raise typer.BadParameter(msg) from err

    return (module_path, class_name)


def validate_player(value: str | type[BasePlayer]) -> str | type[BasePlayer]:
    """Validate a player class or its import path."""
    if not isinstance(value, str) and issubclass(value, BasePlayer):
        return value

    module_path, class_name = _get_module(value)

    try:
        module = importlib.import_module(module_path)
    except ModuleNotFoundError as err:
        msg = f"{module_path} is not a Python module"
        raise typer.BadParameter(msg) from err

    try:
        klass = getattr(module, class_name)
    except AttributeError as err:
        msg = f"{class_name} does not exist in {module_path}"
        raise typer.BadParameter(msg) from err

    if not inspect.isclass(klass):
        msg = f"{class_name} is not a class"
        raise typer.BadParameter(msg)

    if not issubclass(klass, BasePlayer):
        msg = f"{class_name} does not inherit from {BASE_PLAYER}"
        raise typer.BadParameter(msg)

    return klass
