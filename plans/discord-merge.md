# Merging `sxm-discord` into `sxm-player`

Merge the standalone `sxm-discord` repo (2,000 lines, `v0.2.5`, 2021) into this package as a first-party `discord` player extra, and modernize the bot for the current Discord API: native slash commands, buttons/selects, and views instead of `discord-py-slash-command` + emoji reactions, and PyAV instead of ffmpeg.

## Baseline

`sxm-discord` is a `BasePlayer` (the `sxm_player` player-class hook) whose `DiscordWorker` runs a `discord.py` bot in a supervised worker, subscribing to the SXM/HLS event queues, and plays live HLS streams and archived songs/shows in voice channels.

## The Gap

Every layer of the old bot is one API generation behind:

| Layer          | Old (`sxm-discord`)                                                                            | Current (`sxm-player`)                                                                 |
| -------------- | ---------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------- |
| Player hook    | `click` `Option`, single `get_worker_args` → one tuple                                         | `PlayerParam`, `get_worker_args` → `list[WorkerSpec]`                                  |
| Worker base    | `InterruptableWorker` + `SXMStatusSubscriber`/`HLSStatusSubscriber` mixins, `Queue.safe_get()` | `ComboLoopedWorker`/`EventedWorker` — `loop()`/`_handle_event()`                       |
| State          | `PlayerState()` built by hand from `get_raw_channels()`/`get_raw_live()`                       | `PlayerState` fields (`stream_channel`, `processed_folder`, `sxm_running`) still exist |
| Models         | `Song`/`Episode`/`XMChannel`/`XMLiveChannel`/`XMCutMarker`/`XMSong` — mostly still compatible  | `XMArt`/`XMEpisode.long_title` gone; `XMImage` only                                    |
| Slash commands | `discord-py-slash-command` + `discord_slash`                                                   | `discord.py` native `app_commands`                                                     |
| Interaction    | `ReactionCarousel` — `⬅️`/`➡️` emoji, `on_reaction_add`                                        | `discord.ui.View` buttons/selects                                                      |
| Audio          | `FFmpegOpusAudio` subprocess                                                                   | PyAV (`av`) in-process                                                                 |
| Packaging      | flit, py3.7, `sxm-player>=0.2.1`                                                               | hatchling, py3.12+, `uv.lock`                                                          |

## Goals

1. One distribution: `sxm-player[discord]` installs the bot; `sxm player DiscordPlayer` works.
2. Slash commands only, via native `discord.py` `app_commands` (no `discord-py-slash-command`).
3. No emoji reactions anywhere: carousels are `discord.ui.View` with buttons.
4. No ffmpeg: voice playback through PyAV + `discord.py`'s `AudioSource` protocol.
5. No `tabulate`/`humanize`/`pydantic` v1 idioms where the current code has them.
6. Tests cover the bot, following the suite style in `tests/test_style.py`.
7. `sxm-discord` repo is archived after the merge (not deleted until a release).

## Non-Goals

- 100% coverage of the bot (aim for the 95%+ bar of the rest of the package).
- Migrating `sxm-discord`'s docs wholesale — write fresh `docs/player/discord.md`.
- Supporting `sxm-discord`'s `sxm_player` (0.2.x) API — this merge targets the current `sxm.player` package only.
- A separate `sxm-discord` distribution — it is retired, not re-published.

## Phased Implementation

### Phase 1 — Scaffold the Extra

1. `pyproject.toml`: add a `discord` dependency group (runtime) and a `discord` extra (mirroring the `player` extra pattern): `discord.py>=2.6`, `PyNaCl`, `humanize`. Keep `tabulate` out — render the channel list as an embed or a `discord.ui.Select`.
2. `src/sxm/player/discord/` package: `__init__.py`, `player.py`, `worker.py`, `audio.py`, `views.py`, `embeds.py`, `state.py`.
3. `DiscordPlayer(BasePlayer)` with `PlayerParam`s (token, root command, description, output channel) and `get_worker_args` returning `[(DiscordWorker, "discord", params)]`. Register it in `src/sxm/player/players/__init__.py` as a lazy import guarded by `ImportError`, like `DebugPlayer`.
4. `just lock` + `uv build` sanity: `sxm-player[discord]` resolves.

### Phase 2 — Worker Core

1. `DiscordWorker(ComboLoopedWorker)` — `loop()` drains `sxm_status_queue` and `hls_stream_queue` with `safe_get()`, calls `_handle_event()` for `SXM_STATUS`, `HLS_STREAM_STARTED`, `UPDATE_METADATA`, `UPDATE_CHANNELS`, `KILL_HLS_STREAM` (mirroring `workers/base.py`'s `ComboLoopedWorker`).
2. `PlayerState` built in `__init__` from the worker kwargs (`sxm_status`, `stream_data`, `channels`, `raw_live_data`, `processed_folder`).
3. Presence/activity update loop: `bot.change_presence` with `Activity` built from the live cut (like the old `SXMActivity`/`SongActivity`).
4. `__unload`/`cleanup` stops the `AudioPlayer` and closes the bot loop.

### Phase 3 — Slash Commands (Native `app_commands`)

Replace the `discord-py-slash-command` cog with `discord.ext.commands.Bot` + `@bot.tree.command` / `@bot.tree.group` under a root name from `SXM_DISCORD_ROOT_COMMAND` (default `music`). Commands:

- `playing`, `recent`, `repeat`, `reset`, `stop`, `summon`
- `sxm channel`, `sxm channels`, `sxm playlist`, `sxm show`, `sxm shows`, `sxm song`, `sxm songs`

Use `app_commands.describe`/`autocomplete` for channel pickers (autocompleted from `PlayerState.get_channel`), `app_commands.check`s for `require_voice` / `require_sxm` / `is_playing` / `no_pm`, and `interaction.response.send_message` (deferred where needed) instead of `send_message()`.

### Phase 4 — Views (Kill the Emoji Carousels)

1. `discord.ui.View` subclasses: `CarouselView` (Previous/Next buttons + `timeout=30` refresh), `ChannelSelectView` (`discord.ui.Select` for channel pickers), `SongSelectView` (search results).
2. Delete `ReactionCarousel`, `on_reaction_add`, and the `carousels` dict — the view owns its message and its own timeout.
3. Embeds: `generate_now_playing_embed`, `generate_embed_from_cut`, `generate_embed_from_archived`, `get_recent_songs` — port to current `XMChannel`/`XMLiveChannel`/`XMCutMarker`/`XMSong`/`XMImage` (no `XMArt`, no `XMEpisode.long_title`).

### Phase 5 — Audio (PyAV)

1. `AudioPlayer` plays an `AudioSource` built from a PyAV demux loop (reuse `sxm.player.av.AvRecorder`'s demux/mux pattern, or a small `PyAVAudioSource(discord.AudioSource)` that reads ADTS/TS bytes and encodes Opus frames in-process).
2. Drop `FFmpegOpusAudio` and the `before_options="-f mpegts"` plumbing.
3. Keep `PlayType` (`FILE`/`LIVE`/`RANDOM`), the queue/`_audio_player` task, `recent`/`upcoming`/`repeat`, and `TRIGGER_HLS_STREAM` via `event_queue`.

### Phase 6 — Docs, Tests, Retirement

1. `docs/player/discord.md`: install (`pip install 'sxm-player[discord]'`), `sxm player DiscordPlayer`, token/env vars, command table, and a mermaid flow diagram (per the worker/player docs convention). Link it from `docs/player/index.md` and replace the `sxm-discord` repo links.
2. Tests in `tests/player/test_discord_*.py` (mocked `discord.py` — no live gateway): slash command registration, `CarouselView` pagination, `_handle_event` dispatch, `AudioPlayer` queue order, embed builders.
3. `HISTORY.md`: entry for the merge + modernization.
4. Archive the `sxm-discord` GitHub repo; remove the `sxm-discord` docs links from `docs/player/index.md` and `docs/player/usage.md`.

## Tests

All runs go through `./.bin/test.sh`, plus `ruff check .`, `ruff format --check .`, `rumdl check .`, and `ty check --error-on-warning`. Each phase is verified by re-running the targeted test files and confirming the new `src/sxm/player/discord/` files' coverage, then a full-suite run before the next phase.
