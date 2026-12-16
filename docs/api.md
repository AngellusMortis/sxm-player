# API Reference

Everything on this page is re-exported from the root `sxm_player` package, so
`from sxm_player import Runner, PlayerState, Song, BasePlayer, ...` works without
reaching into submodules. The SXM session, channel models (`XMChannel`,
`XMLiveChannel`), and the HLS proxy underneath are provided by
[sxm-client](https://angellusmortis.github.io/sxm-client/api/).

## Players

Players plug into the runner and consume a stream. `BasePlayer` is the
extension point — subclass it and pass the dotted path as the trailing
argument to `sxm-player`. A player contributes extra command-line options
(`Option` objects from `get_params()`) and the worker it wants spawned (from
`get_worker_args()`, which receives the parsed player options through the
click context's `meta`). See
[Writing a player class](usage.md#writing-a-player-class) for a worked
example.

::: sxm_player.BasePlayer

::: sxm_player.CLIPlayer

::: sxm_player.Option

## Runner

`Runner` is the supervised runtime a player plugs into: it spawns the
multiprocessing workers, routes events between them over an event queue,
and handles restarts and graceful shutdown.

::: sxm_player.Runner

## Shutdown

`TerminateInterrupt` is what a supervised process raises and re-raises to
break out of its run loop on SIGTERM: it derives from `BaseException`, not
`Exception`, so it is not swallowed by broad `except Exception` handlers.
Embedders that run their own loop around a `Runner` catch it alongside
`KeyboardInterrupt` to shut down cleanly.

::: sxm_player.TerminateInterrupt

## State

`PlayerState` is the shared state object the runner and workers mutate: the
parsed channel lineup, live now-playing metadata, the active stream, and
the reconnect cooldown bookkeeping.

::: sxm_player.PlayerState

## Metadata Models

`Song` and `Episode` are the pydantic views of the items the archive
records — what a player shows as now-playing or queued content. `DBSong`
and `DBEpisode` are the SQLAlchemy models for the archive database
(`songs.db`, created under `--output-folder`, see
[Archiving and Processing](usage.md#archiving-and-processing)); consumers
that query the archive directly work against these. `Song.from_orm` /
`Episode.from_orm` convert a database row into its pydantic counterpart.

::: sxm_player.Song

::: sxm_player.Episode

::: sxm_player.DBSong

::: sxm_player.DBEpisode

## Event Queue

Workers communicate with the main process over a multiprocessing queue of
`EventMessage` events, each tagged with an `EventTypes` enum value. The
runner pushes updates down per-worker subscriber queues; workers push
events back up the shared event queue.

::: sxm_player.EventTypes

::: sxm_player.EventMessage

::: sxm_player.Queue

## Workers

`BaseWorker` is the worker extension point; the classes between it and the
built-in workers provide the looping and event-subscription machinery a
custom worker composes from:

- `LoopedWorker` adds a timed `setup`/`loop`/`cleanup` loop; `EventedWorker`
  extends it to also drain event queues every iteration.
- `InterruptableWorker` swaps the default signal handlers for ones that
  raise on SIGINT/SIGTERM instead of just setting the shutdown event.
- `SXMStatusSubscriber` and `HLSStatusSubscriber` are mixins that give a
  worker its own runner-fed status queue.
- `SXMLoopedWorker`, `HLSLoopedWorker`, and `ComboLoopedWorker` combine the
  looped/evented bases with the subscriber mixins and a private `PlayerState`
  seeded from the spawn kwargs.

The built-in workers run the supervised proxy out of the box: `ServerWorker`
runs the SXM client and HLS proxy, `StatusWorker` health-checks it, and —
when archiving is enabled — `HLSWorker` records the stream, `ArchiveWorker`
rotates the raw recordings, and `ProcessorWorker` splices them into songs
and shows. `CLIPlayerWorker` backs the built-in `CLIPlayer`.

::: sxm_player.BaseWorker

::: sxm_player.InterruptableWorker

::: sxm_player.LoopedWorker

::: sxm_player.EventedWorker

::: sxm_player.SXMStatusSubscriber

::: sxm_player.HLSStatusSubscriber

::: sxm_player.SXMLoopedWorker

::: sxm_player.HLSLoopedWorker

::: sxm_player.ComboLoopedWorker

::: sxm_player.ServerWorker

::: sxm_player.StatusWorker

::: sxm_player.HLSWorker

::: sxm_player.ArchiveWorker

::: sxm_player.ProcessorWorker

::: sxm_player.CLIPlayerWorker
