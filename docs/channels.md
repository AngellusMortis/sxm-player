# Channels

The {{ channel_count }} channels in the lineup on 2026-12-19. The lineup rotates through the year, and `sxm channels` prints the current list. A channel's number, name and ID all work wherever a channel is asked for: `--channel-id`, `sxm channels <channel>` and the [stream URLs](usage.md#streams).

## Satellite Channels

Channels that are also broadcast over satellite.

{{ channel_table('satellite') }}

## Streaming-Only Channels

Live channels with no satellite feed.

{{ channel_table('streaming') }}

## XTRA Channels

Shuffle channels that play curated clips instead of a live broadcast.

{{ channel_table('xtra') }}
