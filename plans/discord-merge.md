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

### Vertical-Slice Rule

Every phase after 2 is a full vertical slice: a feature lands only when it is implemented end to end — audio, the commands/views that drive it, and its tests — and verified by playing audio. No slice ships a command that cannot be fully tested, and no command ships that depends on machinery a later phase builds (a control command without audio is useless; a channel/show picker without its views is useless).

### Phase 3 — MVP: Audio Playback + Bot Control, End to End

The minimum playable bot: summon it into a voice channel, play an archived song/show by guid, and control playback — all in one slice, since audio without `/summon`/`/stop`/`/reset` is unplayable.

1. Control commands first: the command group under the root name (`SXM_DISCORD_ROOT_COMMAND`, default `music`) with `@bot.tree.command` + `app_commands.describe`/`autocomplete`, the `require_voice`/`require_sxm`/`is_playing`/`no_pm` checks, and `interaction.response.send_message` (deferred where needed). `/summon` joins the bot's voice channel; `/stop` and `/reset` stop playback and leave the channel.
2. `/play {guid}`: queues one archived song/episode by its guid — resolve the guid against the song database (the same `Song`/`Episode` rows `add_file` consumes), then `add_file` onto the queue. No browsing, searching, or querying in the MVP: the caller supplies the guid. (The old bot's `_play_file` queued a `Song`/`Episode` by file path; the guid is the durable identifier and maps to the same row.)
3. `PyAVAudioSource(discord.AudioSource)`: a PyAV demux loop reads an archived file (m4a) from disk, decodes to PCM, and feeds Opus frames to `discord.VoiceClient`; `_make_source` in `AudioPlayer` stops raising `NotImplementedError`.
4. FILE playback end to end: `add_file` queues the archived song/episode, the `_audio_player` task plays it, and `playing`/`recent`/`repeat` reflect the queue — no SXM streaming machinery involved, files come straight from the processed folder.
5. Tests: command registration and behavior (mocked interaction + `AudioPlayer`), the guid lookup, an `AudioSource` consuming frames from a fake file feed, and `add_file`/`stop` against a mocked voice client.

### Phase 4 — Live Audio, End to End

1. `AudioPlayer` LIVE playback: `add_live_stream` plays off the channel's UDP stream — if the channel is already being archived, re-use that stream; otherwise spin up the scoped pipeline (`hls_<id>` + `archiver_<id>` + `processor_<id>`, exactly as `start_archive_streams` does for `--channel-id`) and play off its UDP stream. On stop, the bot shuts down the archiver it spun up for the channel, leaving permanent `--channel-id` archives untouched (see the `--channel-id` rule).
2. Live voice lifecycle: the voice-timeout behavior in `DiscordWorker.update` (leave the channel after `VOICE_TIMEOUT` idle ticks) and `_reset_live` on a disappeared stream, now that there is real audio.
3. Tests: `add_live_stream`/`stop` against a mocked voice client (including the reuse vs. spin-up-vs-tear-down archiver lifecycle) and the voice-timeout/reconnect paths.

### Phase 5 — Browsing (Channels + Songs/Shows), End to End

Browsing and querying, as its own slice on top of the MVP's `/play {guid}` and the live-audio path:

1. The `sxm` command group: `sxm channels`/`sxm channel`, `sxm songs`/`sxm song`, `sxm shows`/`sxm show`, and `sxm playlist` — with `app_commands.describe`/`autocomplete` for the pickers.
2. The browsing UI: `discord.ui.Select`/paginated views for channel, song, show, and playlist choices; embeds ported to the current models (`XMChannel`/`XMLiveChannel`/`XMCutMarker`/`XMSong`/`XMImage`; no `XMArt`, no `XMEpisode.long_title`).
3. Channel picking plays the chosen channel through the Phase 4 live path (UDP reuse or spin-up); song/show picking plays through the existing `/play {guid}` path (guid lookup + `add_file`) — browsing never duplicates the playback machinery.
4. Tests: command registration, the select/pagination interactions, and the browse-to-play flows (live and file) against mocked `discord.py`.

### Phase 6 — Docs, Tests, Retirement

1. `docs/player/discord.md`: install (`pip install 'sxm-player[discord]'`), `sxm player DiscordPlayer`, token/env vars, command table, and a mermaid flow diagram (per the worker/player docs convention). Link it from `docs/player/index.md` and replace the `sxm-discord` repo links.
2. Tests in `tests/player/test_discord_*.py` (mocked `discord.py` — no live gateway): slash command registration, channel browsing views, `_handle_event` dispatch, `AudioPlayer` queue order, embed builders.
3. `HISTORY.md`: entry for the merge + modernization.
4. Archive the `sxm-discord` GitHub repo; remove the `sxm-discord` docs links from `docs/player/index.md` and `docs/player/usage.md`.

## The `--channel-id` Rule

`--channel-id` must keep working EXACTLY like it does for the CLI player: chaining ~10 `--channel-id` values archives those channels permanently, regardless of what the bot plays. When the bot starts playing a channel:

- If the channel is already being archived in the background (a scoped `hls_<id>`/`archiver_<id>` pipeline is running for it), re-use that channel's UDP stream and play off it — do not spawn a second recorder or a second HLS pipeline for it.
- If the channel is not being archived, spin up an archiver for it (the scoped pipeline: `hls_<id>` + `archiver_<id>` + `processor_<id>`, exactly as `start_archive_streams` does for `--channel-id`), then play off its UDP stream.
- When the bot stops playing the channel, shut that channel's archiver down (`KILL_HLS_STREAM` scoped to the channel id) — but only if nothing else still needs it: a channel archived via `--channel-id` is permanent, so the bot's stop must not tear it down.

## Tests

All runs go through `./.bin/test.sh`, plus `ruff check .`, `ruff format --check .`, `rumdl check .`, and `ty check --error-on-warning`. Each phase is verified by re-running the targeted test files and confirming the new `src/sxm/player/discord/` files' coverage, then a full-suite run before the next phase.
