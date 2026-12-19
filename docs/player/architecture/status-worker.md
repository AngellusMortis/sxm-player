# Status Worker

`StatusWorker` (`sxm.player.workers.status`) is the player's watchdog:
a `SXMLoopedWorker` named `status_check` that periodically asks the
proxy itself whether it is still healthy — because the server worker
can be alive as a process while its upstream connection has gone bad.

## Loop

Every 30 seconds it issues `GET /api/channels/` against the local
proxy. The endpoint is a deliberate choice: answering it requires a
working HTTP server, so it doubles as a heartbeat with the freshest
catalog as the proof of life.

- **Success** — the poll resets the failure counter, restores the
  30-second interval, and publishes the response as
  `UPDATE_CHANNELS`, keeping the catalog fresh even if no client is
  streaming.
- **Failure** (connection error or error response) — the interval
  tightens to 5 seconds and the failure counter increments. After more
  than 3 consecutive failures the worker publishes `RESET_SXM`, and the
  main loop's handler terminates and respawns the server worker through
  its [cooldown ladder](server-worker.md#failure-and-recovery).

A slow proxy is not a dead proxy: the timeout is 15 seconds because
`/api/channels/` refetches the whole paginated catalog from SXM
upstream, which can take seconds under multi-channel archive load.

```mermaid
flowchart TD
    SW["StatusWorker<br />(name: status_check)"]

    P{"GET /api/channels/<br />every 30s (5s while failing)"}
    OK["Publish UPDATE_CHANNELS<br />failures = 0, interval = 30s"]
    BAD["failures += 1<br />interval = 5s"]
    RESET{"failures > 3?"}
    RS["Publish RESET_SXM<br />main loop respawns the server worker"]

    SW --> P
    P -->|"200 + catalog"| OK
    P -->|"error or timeout"| BAD --> RESET
    RESET -->|"no"| P
    RESET -->|"yes"| RS

    P -.->|"HTTP"| SV["[Server Worker](server-worker.md)<br />the proxy under test"]
```

## Related

- [Server Worker](server-worker.md) — what this worker guards
- [Architecture overview](index.md)
