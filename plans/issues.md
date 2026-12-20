# Known Issues

Working list of open issues. Items are removed once fixed; the fix history lives in the commit log and `HISTORY.md` releases.

## Open

### 1. [High] XTRA Stream Files Fall Behind the Wall Clock and Cuts Splice at the Wrong Offset

- **Where:** `src/sxm/api/xtra.py:466-471` (`_append_stream` takes each segment's length from `#EXTINF`) and `xtra.py:280` (`get_playlist` moves the window at wall-clock pace), `src/sxm/player/handlers.py:458` (`phi`), `src/sxm/player/workers/processor.py:314-343` (`ProcessorWorker._resolve_splice`), `src/sxm/player/workers/archiver.py:334-365` (`ArchiveWorker._process_stream_file`).

- **Problem:** the stitched timeline counts each segment at its `#EXTINF` length and is served at wall-clock pace, and the processor and archiver read a stream file offset as wall-clock seconds since the recorder spawned (`cut time - phi`, `monotonic() - spawn`). XTRA segments hold less audio than their `#EXTINF` says, so the stream file gains less than a second of audio per second and falls further behind for the recorder's whole life. A cut is spliced from an offset later than where its clip sits, so the song file holds whatever plays there. The splice also waits until the file reaches that offset.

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
