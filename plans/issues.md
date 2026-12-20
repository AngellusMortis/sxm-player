# Known Issues

Working list of open issues. Items are removed once fixed; the fix history lives in the commit log and `HISTORY.md` releases.

## Open

### 1. [High] XTRA Stream Files Fall Behind the Wall Clock and Cuts Splice at the Wrong Offset

- **Where:** `src/sxm/api/xtra.py:466-471` (`_append_stream` takes each segment's length from `#EXTINF`) and `xtra.py:280` (`get_playlist` moves the window at wall-clock pace), `src/sxm/player/handlers.py:458` (`phi`), `src/sxm/player/workers/processor.py:314-343` (`ProcessorWorker._resolve_splice`), `src/sxm/player/workers/archiver.py:334-365` (`ArchiveWorker._process_stream_file`).

- **Problem:** the stitched timeline counts each segment at its `#EXTINF` length and is served at wall-clock pace, and the processor and archiver read a stream file offset as wall-clock seconds since the recorder spawned (`cut time - phi`, `monotonic() - spawn`). XTRA segments hold less audio than their `#EXTINF` says, so the stream file gains less than a second of audio per second and falls further behind for the recorder's whole life. A cut is spliced from an offset later than where its clip sits, so the song file holds whatever plays there. The splice also waits until the file reaches that offset, and the archiver cuts chunks past the end of the audio (#4).

- **Evidence (`player.log`, 2026-12-19 to 2026-12-20, UTC):** seconds since each recorder's ffmpeg started against the audio offset ffmpeg reports at its last clip boundary before the daily buffer reset at 08:00Z on 2026-12-20 (`timestamp discontinuity … new offset=`):

    | Channel                  | Wall (s) | Audio (s) | Behind (min) | Behind (%) |
    | ------------------------ | -------- | --------- | ------------ | ---------- |
    | nitro                    | 105368   | 100393    | 82.9         | 4.72       |
    | octane-test-drive        | 105355   | 100946    | 73.5         | 4.19       |
    | octane-workout           | 105214   | 102454    | 46.0         | 2.62       |
    | octane-just-music        | 105200   | 102888    | 38.5         | 2.20       |
    | octane-deep-cuts         | 105307   | 103168    | 35.6         | 2.03       |
    | octane-top-hits          | 105259   | 103297    | 32.7         | 1.86       |
    | ozzys-boneyard-deep-cuts | 105178   | 103368    | 30.2         | 1.72       |
    | turbo-deep-cuts          | 105216   | 103415    | 30.0         | 1.71       |
    | turbo-workout            | 105196   | 104063    | 18.9         | 1.08       |
    | turbo-top-100            | 105343   | 105121    | 3.7          | 0.21       |
    | turbo-party              | 105328   | 105176    | 2.5          | 0.14       |

    On nitro the recorder reaches the clip for "Like A Stone" (cut at 06:18:01Z, 5:00 long) at 06:17:44Z with 94,534 s in the stream file. The processor splices 99,213 to 99,523 s at 07:53:09Z, audio the recorder wrote between 07:39Z and 07:45Z. "Right Now" (06:08:31Z) sits at 93,994 s and is spliced from 98,641 s, "Rise" (06:14:01Z) at 94,309 s and from 98,971 s, "Black Flag" (06:26:11Z) at 95,001 s and from 99,703 s. The processors logged `stream file holds Ns, cut needs Ms; trying again next pass` 1,464 times on XTRA channels (nitro 957, short by up to 4,789 s). No `stream anchor moved` warning fired, so the anchor never shows the drift.

- **Notes / likely cause (unconfirmed):** nitro's clip lengths fit every segment counting as 10 s on the timeline while a full segment holds 9.752 s (420 AAC frames at 44.1 kHz) and the last one less: 315.30 s of audio for a 330 s cut (32 × 9.752 + 3.24), 225.07 s for 240 s, 291.53 s for 300 s. All 270 nitro cuts last a whole multiple of 10 s. The log holds no clip playlist, so the `#EXTINF` values are inferred, and the recorder's playlist reloads back them up: ffmpeg reloads one last-segment duration after a load that lists a new segment, and on turbo-deep-cuts it reloads every 10.0 s through some clips and every 9.75 s through others while every full segment is the same 315,246 bytes. Some clips also end on a segment it waits 19.5 to 19.75 s on, though that segment is no larger than a full one (314,494 bytes), so such a clip's timeline runs about 10 s longer than its audio. The spliced files were not listened to: the wrong audio follows from the offsets above.

- **Fix:** make positions follow the audio instead of the clock. Either build the timeline from what each segment holds (count the ADTS frames of a fetched segment instead of trusting `#EXTINF`), or have the server track how much audio it has served to the recorder and ship that position with the anchor, so each cut maps to a measured offset. Cover it with a test whose clips declare more `#EXTINF` time than they hold.

### 2. [High] One Channel's Playlist Failure Moves Every Linear Channel to Its Other Stream

- **Where:** `src/sxm/api/client.py:951-963` (`SXMClientAsync._get_linear_playlist`) and `client.py:339-350` (`set_primary`), `src/sxm/api/linear.py:171-200` (`_fetch_playlist`), `linear.py:378` (`_trim_playlist` passes SXM's media sequence through).
- **Problem:** `_use_primary` is one flag for the whole client. When one channel's playlist fetch fails and its other stream answers, the flag flips, every linear channel's next playlist comes from its other stream, and it stays that way until a fetch on that stream fails in turn. The two streams number their segments independently and the proxy passes the number through, so each running recorder sees its media sequence jump. Where it jumps back, ffmpeg keeps polling the playlist without fetching a segment and exits 25 minutes later. Where it jumps forward, ffmpeg restarts at the top of the 30-segment window and records about 29 segments more than real time, which the position math does not account for.
- **Evidence (`player.log`, UTC):** twice, each from one playlist error. 2026-12-19 03:19:57Z: `Error getting playlist for channel #41 SiriusXM Turbo … ReadTimeout('')` and `Playlist fetch failed on primary stream for channel #41 SiriusXM Turbo, trying the secondary stream`. Within 10 s the recorders logged `Media sequence changed unexpectedly: 588316 -> 427914` (siriusxm-turbo), `588011 -> 427839` (maximum-metallica), `587948 -> 427816` (ozzys-boneyard), `skipping 327126 segments ahead, expired from playlists` (octane) and `skipping 327333 segments ahead` (liquid-metal). The first three fetched 6 segments a minute until 03:19Z and none from 03:20Z to 03:44Z while their playlists kept answering 200. Their ffmpeg exited at 03:45Z and the runner logged `Restarting hls_<channel> after it died unexpectedly`. At 03:56Z the processors gave up on eight songs and a two-hour show (maximum-metallica "Live from the Metallica Black Box"), and 11 more songs that aired 03:20Z to 03:39Z were never spliced or reported (#3). liquid-metal and octane fetched 35 segments in minute 03:20 instead of 6. 2026-12-18 23:13:20Z: the same sequence after `Error getting playlist for channel #38 Ozzy's Boneyard` (`586429 -> 426298`, `586494 -> 426322`, `586800 -> 426397` and the same two `skipping` lines), ending in `archive not increasing, resetting channel` on the three stalled channels at 23:30Z.
- **Notes:** whether the 29 extra segments on liquid-metal and octane repeat audio already in the stream file, which would shift every later cut by 4.7 minutes, was not verified.
- **Fix:** keep the stream choice per channel in `LinearPlaybackState` and go back to the primary once it answers. Make a switch safe for a running recorder: restart it, or keep the served playlist's media sequence continuous across the switch so ffmpeg carries on at the live edge. A recorder that polls playlists without fetching a segment for a minute can be restarted without waiting for ffmpeg to give up.

### 3. [Medium] Unspliceable Cuts Are Retried on Every Pass Without Being Recorded

- **Where:** `src/sxm/player/workers/processor.py:565-586` (`ProcessorWorker._splice_cut`), `processor.py:413-422` (`_archive_windows`), `processor.py:373-375` (`_resolve_archive_splice`).
- **Problem:** two cases never reach `_record_splice_failure`, so the cut is tried again on every pass for as long as SXM's metadata lists it. When ffmpeg fails on a splice, `_splice_cut` returns without counting the attempt (only a too-small output counts), and `_archive_windows` assumes a chunk it cannot probe holds its whole named window, so a chunk with no media is picked again each pass and logs an error each time. When no archive chunk overlaps a cut that predates the stream file, `_resolve_archive_splice` returns `None` with nothing above debug, so a cut that aired in a recording hole is lost without a word.
- **Evidence (`player.log`, 2026-12-19 to 2026-12-20, UTC):** after the daily buffer reset at 08:00Z on 2026-12-20 nine XTRA cuts failed on every pass from 08:01Z to the 13:12Z shutdown: 281 `failed to split file` errors (nitro 186, octane-deep-cuts 32, ozzys-boneyard-deep-cuts 32, turbo-deep-cuts 31) and 381 `could not probe duration` warnings, for example `CalledProcessError(234, ['ffmpeg', …, '-i', '…/nitro.20261220-062429+0000.20261220-063429+0000.m4a', …, '-ss', '347', '-to', '567', …])` on a 258-byte chunk (#4). 91 other cuts logged only `cut predates the stream file, falling back to the archive`, on 8 to 32 passes each (1,925 debug lines): 79 that aired before the run started, 11 that aired during the stall of #2 and one that aired four minutes before the reset.
- **Fix:** count a failed splice like a too-small one and record the cut after the retry. Treat a chunk that still cannot be probed on a later pass as a hole. Record a cut that no chunk overlaps once a newer chunk exists or the cut is older than `TAIL_GRACE`.

### 4. [Medium] `splice_file` Reports Success for an Output with No Media

- **Where:** `src/sxm/player/utils.py:442-452` (`splice_file`), `src/sxm/player/workers/archiver.py:340-374` (`ArchiveWorker._process_stream_file`).

- **Problem:** ffmpeg exits 0 when `-ss` lies past the end of its input and leaves a 258-byte file with no audio. `splice_file` logs `spliced file` and returns the path. The archiver sizes its chunk count from the wall clock without measuring the stream file, counts the empty chunk as archived, and its exists check skips that name on every later pass, so the chunk stays empty after the audio arrives.

- **Evidence (`output/archive/` file names and sizes after the 2026-12-20 13:12Z shutdown):** 901 of the 1,914 chunks on the XTRA channels are 258 bytes and 150 more are short (under 15 MB, where a full chunk is 17 to 19 MB):

    | Channel                  | Chunks | 258 Bytes | Short |
    | ------------------------ | ------ | --------- | ----- |
    | nitro                    | 174    | 113       | 7     |
    | octane-deep-cuts         | 174    | 107       | 6     |
    | octane-just-music        | 174    | 113       | 0     |
    | octane-test-drive        | 174    | 113       | 3     |
    | octane-top-hits          | 175    | 108       | 19    |
    | octane-workout           | 175    | 113       | 1     |
    | ozzys-boneyard-deep-cuts | 175    | 95        | 27    |
    | turbo-deep-cuts          | 174    | 103       | 10    |
    | turbo-workout            | 173    | 36        | 76    |
    | turbo-party              | 173    | 0         | 0     |
    | turbo-top-100            | 173    | 0         | 1     |

    The five linear channels have none of either. On nitro every chunk named 2026-12-19 13:04Z to 2026-12-20 07:44Z is empty. Each was logged as `spliced file`, for example `nitro.20261220-062429+0000.20261220-063429+0000.m4a` at 06:37:49Z.

- **Fix:** have `splice_file` check that the output holds media (probe its duration) and delete it and return `None` when it does not. Bound the archiver's chunk count by `probe_duration` of the stream file, as `ProcessorWorker._resolve_splice` does.

### 5. [Medium] JSON Log Drops Every Traceback

- **Where:** `src/sxm/player/utils.py:617-628` (`_json_formatter`), `utils.py:424-448` (`splice_file` runs ffmpeg at `-loglevel fatal` and does not capture its output).
- **Problem:** the formatter's chain has no `structlog.processors.format_exc_info`, so `JSONRenderer` writes `exc_info` as the exception class, its `repr` and `<traceback object at 0x…>`. No stack trace reaches the log file, and a failed splice carries no reason from ffmpeg either.
- **Evidence (`player.log`):** all 352 records with `exc_info` end in a traceback object's `repr`: 281 `failed to split file`, 70 `aiohttp.server` `Error handling request` and one `Error while handling HLS_STREAM_STARTED event`. The handler behind #8 is known only from the access log.
- **Fix:** add `structlog.processors.format_exc_info` (or `dict_tracebacks`) to the chain. Capture ffmpeg's stderr on a failed splice and log it.

### 6. [Low] Retention Re-Creates the Chunks It Deletes While the Stream File Is Older Than 24 Hours

- **Where:** `src/sxm/player/workers/archiver.py:233-273` (`ArchiveWorker._delete_old_archives`) and `archiver.py:346-356` (`_process_stream_file`).
- **Problem:** retention deletes a chunk 24 hours after its mtime. The same pass then walks the chunk grid from the start of the stream file, finds that name missing and splices it again, so the chunk returns with a fresh mtime and lives another 24 hours. It happens on every pass while the stream file is older than 24 hours, which is any run that starts less than 12 hours before 03:00, because the daily buffer reset skips a stream file under 12 hours long.
- **Evidence (`player.log`, 2026-12-20, UTC):** from 02:55Z to the 08:00Z reset 475 chunks were deleted and spliced again in the same pass, one per channel per pass (476 passes logged `archived: deleted files: 1, archived files: 2`), for example `octane.20261219-024336+0000.20261219-025336+0000.m4a` at 02:55:04Z.
- **Fix:** skip a chunk whose window is older than `ARCHIVE_DROPOFF` in `_process_stream_file`.

### 7. [Low] Recorder ffmpeg Often Outlasts the 3-Second Stop Window

- **Where:** `src/sxm/player/utils.py:770-804` (`FFmpeg.stop_ffmpeg`), `FFMPEG_STOP_TIMEOUT` at `utils.py:120`.
- **Problem:** a running recorder's ffmpeg often does not exit within 3 seconds of SIGTERM, so a routine stop waits out the window, logs a warning and sends SIGKILL. The stream file is raw ADTS, so no audio is lost, but each reset and shutdown takes longer and the shutdown ends with the runner terminating workers.
- **Evidence (`player.log`, 2026-12-20, UTC):** `ffmpeg did not stop gracefully in 3s, killing` for 10 of the 16 recorders at the 08:00:03Z buffer reset and 8 of 16 at the 13:12:57Z shutdown, where the runner then logged `Terminating:` for four of them (octane-test-drive, octane-just-music, turbo-party, ozzys-boneyard).
- **Notes / likely cause (unconfirmed):** ffmpeg acts on the signal between reads, and its HLS input can sleep for a playlist reload interval (about 10 s) before the next one.
- **Fix:** kill at once when no output needs finalizing (a raw ADTS or MP3 stream file, UDP or socket playback), or raise the window above the reload interval.

### 8. [Low] Listener Disconnect Mid-Write Is Logged as `Error handling request`

- **Where:** `src/sxm/api/http/episodes.py:512-519` (`EpisodesRequestHandler._serve_episode_aac`), with the same `except` at `src/sxm/api/http/streaming.py:302-307` and `streaming.py:528` (`StreamingMixin`).
- **Problem:** the stream handlers swallow `ConnectionResetError` and `ConnectionAbortedError` when a listener hangs up. When the connection drops while `response.write()` waits for the socket to drain, aiohttp 3.13.5 raises the base `ConnectionError("Connection lost")`, which that tuple does not cover, so the request ends as `Error handling request` at error level.
- **Evidence (`player.log`, 2026-12-18, UTC):** two `aiohttp.server` errors with `ConnectionError('Connection lost')`, at 22:10:51Z and 22:43:49Z, each while a browser played `/api/episodes/<id>/stream.aac` (range requests answered 200 and 206 from 22:10:28Z and 22:43:08Z). The log has no traceback (#5), so the handler is inferred from the access log.
- **Fix:** catch `ConnectionError` in the three handlers.
