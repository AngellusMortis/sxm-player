# API Reference

## State

`PlayerState` is the shared state object the runner and workers mutate;
`Song` and `Episode` describe the media spliced out of the live stream. The
channel lineup and live metadata it exposes use the `XMChannel` and
`XMLiveChannel` models from the underlying
[sxm-client](https://angellusmortis.github.io/sxm-client/api/) library.

::: sxm_player.models.PlayerState

::: sxm_player.models.Song

::: sxm_player.models.Episode

## Event Queue

Workers communicate with the main process over a multiprocessing queue of
`EventMessage` events, tagged with an `EventTypes` enum value.

::: sxm_player.queue.EventTypes

::: sxm_player.queue.EventMessage

::: sxm_player.queue.Queue

## Players

Players plug into the runner and consume a stream. `BasePlayer` is the
extension point — subclass it and pass the dotted path on the command line.

::: sxm_player.players.BasePlayer

::: sxm_player.players.CLIPlayer

## Runner

`Runner` spawns and supervises the worker processes, and owns the event
queue and shutdown signaling.

::: sxm_player.runner.Runner

## Utilities

`init_db` opens the processed-media sqlite database; the art helpers pick
the right logo/thumbnail out of an SXM channel's creative arts; `FFmpeg`
supervises an ffmpeg subprocess for a stream.

::: sxm_player.utils.init_db

::: sxm_player.utils.get_art_url_by_size

::: sxm_player.utils.get_art_thumb_url

::: sxm_player.utils.FFmpeg
