# API Reference

Everything on this page is re-exported from the root `sxm.player` package, so `from sxm.player import Runner, PlayerState, Song, BasePlayer, ...` works without reaching into submodules. The SXM session, channel models (`XMChannel`, `XMLiveChannel`), and the bare HLS proxy underneath are covered by the client's [API Reference](../api.md). For how the classes below fit together at runtime — supervision, event flow, and every worker — see the [Architecture](architecture/index.md) section.

## Players

Players plug into the runner and consume a stream. `BasePlayer` is the extension point — subclass it and pass the dotted path as the trailing argument to `sxm player`. A player contributes extra command-line options (`PlayerParam` objects from `get_params()`) and the workers it wants spawned (a list of `(worker class, name, kwargs)` specs from `get_worker_args()`, which reads the parsed player options from its keyword arguments). See [Writing a Player Class](usage.md#writing-a-player-class) for a worked example.

::: sxm.player.players.base.BasePlayer

::: sxm.player.players.cli.CLIPlayer

::: sxm.player.players.base.PlayerParam

## Runner

`Runner` is the supervised runtime a player plugs into: it spawns the multiprocessing workers, routes events between them over an event queue, and handles restarts and graceful shutdown.

::: sxm.player.runner.Runner

## Shutdown

`TerminateInterrupt` is what a supervised process raises and re-raises to break out of its run loop on SIGTERM: it derives from `BaseException`, not `Exception`, so it is not swallowed by broad `except Exception` handlers. Embedders that run their own loop around a `Runner` catch it alongside `KeyboardInterrupt` to shut down cleanly.

::: sxm.player.signals.TerminateInterrupt

## State

`PlayerState` is the shared state object the runner and workers mutate: the parsed channel lineup, live now-playing metadata, the active stream, and the reconnect cooldown bookkeeping.

::: sxm.player.models.PlayerState

## Metadata Models

`Song` and `Episode` are the pydantic views of the items the archive records — what a player shows as now-playing or queued content. `DBSong` and `DBEpisode` are the SQLAlchemy models for the archive database (`processed/songs.db` under `--output-folder`, see [Archiving and Processing](usage.md#archiving-and-processing)); consumers that query the archive directly work against these. `Song.model_validate(row)` and `Episode.model_validate(row)` convert a database row into its pydantic counterpart.

::: sxm.player.models.Song

::: sxm.player.models.Episode

::: sxm.player.db_models.DBSong

::: sxm.player.db_models.DBEpisode

## Event Queue

Workers communicate with the main process over a multiprocessing queue of `EventMessage` events, each tagged with an `EventTypes` enum value. The runner pushes updates down per-worker subscriber queues; workers push events back up the shared event queue.

::: sxm.player.event_queue.EventTypes

::: sxm.player.event_queue.EventMessage

::: sxm.player.event_queue.Queue

## Workers

`BaseWorker` is the worker extension point; the classes between it and the built-in workers provide the looping and event-subscription machinery a custom worker composes from:

- `LoopedWorker` adds a timed `setup`/`loop`/`cleanup` loop; `EventedWorker` extends it to also drain event queues every iteration.
- `InterruptableWorker` swaps the default signal handlers for ones that raise on SIGINT/SIGTERM instead of just setting the worker's local shutdown event.
- `SXMStatusSubscriber` and `HLSStatusSubscriber` are mixins that give a worker its own runner-fed status queue.
- `SXMLoopedWorker`, `HLSLoopedWorker`, and `ComboLoopedWorker` combine the looped/evented bases with the subscriber mixins and a private `PlayerState` seeded from the spawn kwargs.

The built-in workers run the supervised proxy out of the box: `ServerWorker` runs the SXM client and HLS proxy, `StatusWorker` health-checks it, and — when archiving is enabled — `HLSWorker` records the stream, `ArchiveWorker` rotates the raw recordings, and `ProcessorWorker` splices them into songs and shows. `CLIPlayerWorker` backs the built-in `CLIPlayer`.

::: sxm.player.workers.base.BaseWorker

::: sxm.player.workers.base.InterruptableWorker

::: sxm.player.workers.base.LoopedWorker

::: sxm.player.workers.base.EventedWorker

::: sxm.player.workers.base.SXMStatusSubscriber

::: sxm.player.workers.base.HLSStatusSubscriber

::: sxm.player.workers.base.SXMLoopedWorker

::: sxm.player.workers.base.HLSLoopedWorker

::: sxm.player.workers.base.ComboLoopedWorker

::: sxm.player.workers.server.ServerWorker

::: sxm.player.workers.status.StatusWorker

::: sxm.player.workers.hls.HLSWorker

::: sxm.player.workers.archiver.ArchiveWorker

::: sxm.player.workers.processor.ProcessorWorker

::: sxm.player.workers.cli.CLIPlayerWorker
