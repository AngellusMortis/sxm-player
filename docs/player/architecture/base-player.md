# Base Player

`BasePlayer` (`sxm.player.players.base`) is the plugin contract the whole player app is built around: `sxm player my_player.MyPlayer` loads any importable subclass by its dotted path and runs it in place of the default. The player class does not implement playback itself — it declares what command-line options it needs and which [workers](index.md#worker-base-classes) should be spawned on its behalf, and the supervision machinery does the rest.

## The Contract

Two static methods define a player:

- **`get_params()`** — the click parameters to append to `sxm player`, so a player brings its own options (plus the shared `Option` helper, a thin `click.Option` subclass that cleans up indented help strings). The parsed values reach the player through click's context meta, which is how `CLIPlayer` reads its `--channel-id` and `--filename`.
- **`get_worker_args(runner, state, **kwargs)`** — returns one `(worker class, worker name, worker kwargs)` spec per worker the player wants running, `[]` when it wants none, or `None` when it spawns its workers itself through events (the debug player does so via `DEBUG_START_PLAYER`/`DEBUG_STOP_PLAYER`).

The kwargs in a spec are whatever the worker's constructor takes. `get_worker_args` itself receives every setting of the run as a keyword argument: `host`, `port`, `quality`, `precache`, `output_folder`, `audio_format`, the logging choices and the rest, the account's `username` and `password` among them. A player can also inspect the `PlayerState` — channel catalog, SXM status, live data — while building specs.

## Life of a Player Run

```mermaid
flowchart TD
    CLI["sxm player my_player.MyPlayer<br />options from get_params appended"]
    SUP["_supervise<br />logging + Runner + event loop"]
    SPEC["get_worker_args<br />worker specs for this player"]
    RUN["Runner spawns each spec<br />as a supervised process"]
    EV["event_loop<br />drains events, updates state,<br />recovers dead workers"]
    DONE["check_player<br />every player worker gone<br />clean shutdown"]

    CLI --> SUP --> SPEC --> RUN --> EV
    EV -->|"player workers still alive"| EV
    EV -->|"last player worker exited"| DONE
```

While the player workers run, the event loop keeps the [server worker](server-worker.md) connected and the pipeline fed, so a player rarely worries about SXM health itself — its workers see that through [events](index.md#events).

## Related

- [CLI Player](cli-player.md) — the built-in player, a full worked example
- [Player usage](../usage.md) — running a custom player from the CLI
- [Architecture overview](index.md)
