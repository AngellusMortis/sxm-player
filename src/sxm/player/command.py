"""Provide the custom Cyclopts app used for the player CLI."""

from __future__ import annotations

import contextlib
import functools
import importlib
import inspect
import os
import pathlib
import sys
import tomllib
import types
from typing import Annotated, Any, Union, get_args, get_origin, get_type_hints, override

import cyclopts
from cyclopts import App

from sxm.player.players import BasePlayer

BASE_PLAYER = "sxm.player.players.BasePlayer "
CONFIG_FILE_PARAM_HINT = "'-c' / '--config-file'"


class PlayerApp(App):
    """
    Parse `sxm player` in two passes.

    The first pass reads the plain options and resolves the player class
    (from the positional argument, `SXM_PLAYER_CLASS`, or the config
    file); the class's own options are then added to the default command
    and the whole invocation is parsed again, so player options and
    config-file values bind against the final signature.
    """

    @override
    def __call__(self, tokens=None, **kwargs):  # noqa: ANN001, ANN003, ANN204
        """Parse in two passes, registering player-class options first."""
        tokens = list(tokens) if tokens is not None else None
        if tokens is None:
            tokens = sys.argv[1:]
        if self._meta_parent is None and not getattr(self, "_meta_active", False):
            # the meta default binds the logging options into
            # PLAYER_CONTEXT, then dispatches through _prepare below
            return self.meta(tokens, **kwargs)
        if not self._needs_second_pass(tokens):
            return super().__call__(tokens, **kwargs)

        try:
            self._prepare(tokens)
        except cyclopts.exceptions.CycloptsError as err:
            # config-file failures surface before Cyclopts' own error
            # handling, so print and exit like a usage error
            self._handle_parse_error(err, tokens)
        return super().__call__(tokens, **kwargs)

    @staticmethod
    def _needs_second_pass(tokens: list[str]) -> bool:
        # a bare invocation parses fine on the plain signature; only a
        # real invocation (help included, so player options show) needs
        # the class resolved and registered first
        return bool(tokens)

    def _prepare(self, tokens: list[str]) -> None:
        # when invoked through the meta app, register on the parent app
        # (its default command is the real one, not the meta launcher)
        target: PlayerApp = self._meta_parent if self._meta_parent is not None else self  # type: ignore[ty:invalid-assignment]
        registered: set[str] = getattr(target, "_registered", None) or set()  # type: ignore[ty:unsound-assignment]
        target._registered = registered  # type: ignore[ty:missing-attribute]
        player_class = self._player_class(tokens)
        if player_class is not None and player_class.__name__ not in registered:
            registered.add(player_class.__name__)
            target._register_player_params(player_class)

        config_file = self._config_file(tokens)
        if config_file is not None:
            config = self._load_config(config_file)
            target.config = [cyclopts.config.Dict(target._known_keys(config))]

    @staticmethod
    def _config_file(tokens: list[str]) -> str | None:
        """Find the config file named by the given arguments."""
        for flag in ("-c", "--config-file"):
            with contextlib.suppress(ValueError):
                index = tokens.index(flag)
                if index + 1 < len(tokens):
                    return tokens[index + 1]
        return None

    @staticmethod
    def _load_config(config_file: str) -> dict[str, Any]:
        # the config file is read ahead of Cyclopts' own validation, so
        # load failures must surface as usage errors here
        """Load the config file into a dict."""
        try:
            with pathlib.Path(config_file).open("rb") as f:
                return tomllib.load(f)
        except OSError as err:
            msg = f"could not read config file {config_file}: {err.strerror or err}"
            raise cyclopts.exceptions.CycloptsError(msg) from err
        except tomllib.TOMLDecodeError as err:
            msg = f"invalid TOML in config file {config_file}: {err}"
            raise cyclopts.exceptions.CycloptsError(msg) from err

    def _player_class(self, tokens: list[str]) -> type[BasePlayer] | None:
        """Resolve the player class from the tokens, env, or config file."""
        raw = os.environ.get("SXM_PLAYER_CLASS")
        positional = self._positional(tokens)
        if positional is not None:
            raw = positional
        config_file = self._config_file(tokens)
        if raw is None and config_file is not None:
            raw = self._load_config(config_file).get("player_class")
        if raw is None and self._defaults_to_cli_player(tokens):
            # no positional, env var, or config value: the default command's
            # own default ("CLIPlayer") applies, and its options must show
            # in help too, so register them even for a bare --help
            raw = "CLIPlayer"
        if raw is None or raw in ("-c", "--config-file"):
            return None
        try:
            result = validate_player(raw)
        except cyclopts.exceptions.CycloptsError:
            return None
        return result if isinstance(result, type) else None

    def _defaults_to_cli_player(self, tokens: list[str]) -> bool:
        """
        Return whether a flag-only invocation should register CLIPlayer.

        Help and config-file invocations need the player options in the
        signature. So does any invocation naming a flag this command does
        not know: registering the player options is what makes cyclopts
        reject it (rather than swallowing it into `**player_options`).
        An invocation of only known flags parses fine on its own, so it
        must not drag `--channel-id` in.
        """
        if (
            "--help" in tokens
            or "-h" in tokens
            or self._config_file(tokens) is not None
        ):
            return True
        known = self._known_flags()
        return any(
            token.startswith("-")  # "token" is a CLI token, not a password
            and token != "-"  # noqa: S105
            and token.split("=", 1)[0] not in known
            for token in tokens
        )

    def _known_flags(self) -> set[str]:
        """Return every flag spelling the default command accepts."""
        # through the meta app the default command is the meta launcher;
        # the real command lives on the parent app
        fn = (
            self._meta_parent.default_command
            if self._meta_parent is not None
            else self.default_command
        )
        if fn is None:
            return set()
        hints = get_type_hints(fn, include_extras=True)
        known: set[str] = set()
        for param in inspect.signature(fn).parameters.values():
            if param.kind is inspect.Parameter.VAR_KEYWORD:
                continue
            annotation = hints.get(param.name, param.annotation)
            args = get_args(annotation)
            if get_origin(annotation) is Annotated and args:
                annotation = args[0]
            spellings = [f"--{param.name.replace('_', '-')}"]
            for extra in get_args(annotation):
                if isinstance(extra, cyclopts.Parameter):
                    for field in ("alias", "negative_alias", "negative_bool"):
                        spellings.extend(
                            alias if alias.startswith("-") else f"--{alias}"
                            for alias in _as_tuple(getattr(extra, field))
                        )
            if _is_bool_annotation(annotation):
                spellings.append(f"--no-{param.name.replace('_', '-')}")
            known.update(spellings)
        return known

    def _positional(self, tokens: list[str]) -> str | None:
        """Return the first bare token (the PLAYER_CLASS positional)."""
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token in ("-c", "--config-file") and index + 1 < len(tokens):
                index += 2
                continue
            if token.startswith("-") and token != "-":  # noqa: S105  # "token" is a CLI token, not a password
                index += 1
                continue
            return token
        return None

    def _known_keys(self, config: dict[str, Any]) -> dict[str, Any]:
        # Cyclopts exits on unknown config keys; the old click command
        # reported them and carried on, so keep only keys that name a
        # parameter of the (possibly player-augmented) default command.
        # Keys keep their click-era spelling (`format` for --format,
        # `no_precache` for --no-precache); translate the ones that moved
        known = set(inspect.signature(self.default_command).parameters)  # type: ignore[ty:invalid-argument-type]
        renamed = {"format": "audio_format"}
        kept: dict[str, Any] = {}
        for key, value in config.items():
            if key in renamed:
                kept[renamed[key]] = value
            elif key.startswith("no_") and key[3:] in known:
                # `no_precache = true` names the off-switch, inverting it
                kept[key[3:]] = not value
            elif key in known:
                kept[key] = value
        return kept

    def _register_player_params(self, player_class: type[BasePlayer]) -> None:
        """Add the player class's options to the default command."""
        for param in player_class.get_params():
            self._add_parameter(param)

    def _add_parameter(self, param: Any) -> None:  # noqa: ANN401
        """Wrap the default command with one more keyword-only parameter."""
        fn = self.default_command
        if fn is None:
            return
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        index = len(params)
        for i, p in enumerate(params):
            if p.kind == inspect.Parameter.VAR_KEYWORD:
                index = i
                break
        params.insert(
            index,
            inspect.Parameter(
                param.name,
                inspect.Parameter.KEYWORD_ONLY,
                annotation=param.as_annotated(),
                default=param.default,
            ),
        )

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            return fn(*args, **kwargs)

        wrapper.__signature__ = sig.replace(parameters=params)  # type: ignore[ty:missing-attribute]
        self.default_command = wrapper


def _as_tuple(value: Any) -> tuple[Any, ...]:  # noqa: ANN401
    """Normalize a `str | Iterable[str] | None` Parameter field to a tuple."""
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(value)


def _is_bool_annotation(annotation: Any) -> bool:  # noqa: ANN401
    """Return whether an option annotation is a (possibly Optional) bool."""
    if annotation is bool:
        return True
    return bool(
        get_origin(annotation) in (Union, types.UnionType)
        and set(get_args(annotation)) <= {bool, type(None)}
    )


def _get_module(class_name: str) -> tuple[str, str]:
    module_path = "sxm.player.players"

    if "." in class_name:
        try:
            module_path, class_name = class_name.rsplit(".", 1)
        except ValueError as err:
            msg = f"{class_name} is not a Python path"
            raise cyclopts.exceptions.CycloptsError(msg) from err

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
        raise cyclopts.exceptions.CycloptsError(msg) from err

    try:
        klass = getattr(module, class_name)
    except AttributeError as err:
        msg = f"{class_name} does not exist in {module_path}"
        raise cyclopts.exceptions.CycloptsError(msg) from err

    if not inspect.isclass(klass):
        msg = f"{class_name} is not a class"
        raise cyclopts.exceptions.CycloptsError(msg)

    if not issubclass(klass, BasePlayer):
        msg = f"{class_name} does not inherit from {BASE_PLAYER}"
        raise cyclopts.exceptions.CycloptsError(msg)

    return klass
