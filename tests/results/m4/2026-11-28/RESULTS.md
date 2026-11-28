# M4 bench runs, 2026-11-28

**Verdict: every bench gate passes.** The fake phone uploads the test clip (1 kHz tone, a barcode on every frame) in real time over protocol v1, with upload outages. An independent viewer (`ffmpeg -c copy` reading what MediaMTX serves) records the output, and `tools/verify` checks it. The iPhone end-to-end proof ([phone-outage.md](../../../e2e/phone-outage.md)) is not part of this; it needs the phone and the https server.

Machine: the cloud container (4 vCPU Xeon, no GPU), PostgreSQL 16, MediaMTX v1.9.3, FFmpeg 6.1.1, Python 3.13, PyAV. Services ran directly, not under Compose.

## Runs

| Run | Command | What it checks | Result |
|---|---|---|---|
| `catch_up-1.25x-5min-gap` | `m4_catch_up.sh <dir> catch_up 1.25` (30-min clip, 5-min outage at 120 s, 5% duplicated and 5% reordered uploads) | The M4 bench gate at 1.25× | pass |
| `catch_up-1.5x-5min-gap` | same at 1.5× | The M4 bench gate at 1.5× | pass |
| `catch_up-1.5x-short` | `run_upload.sh` 4-min clip, `--mode catch_up --max-speed 1.5 --offline 30:40` | Catch-up and its timing on a short clip | pass |
| `hold-short` | 4-min clip, `--mode hold --offline 30:40,120:20` | Hold with no limit | pass |
| `hold-maxdelay20-short` | 4-min clip, `--mode hold --max-delay 20 --max-speed 1.5`, same outages | Hold with `max_delay_s` | pass |
| `restart-mid-catch-up-1.5x` | 4-min clip, catch-up 1.5×, outage 30:40, `KILL_PLAYOUT_AT=100` | `kill -9` of the playout while catching up | pass |

## Gates ([milestones M4](../../../../docs/plan/milestones.md#m4-hybrid-recovery-and-end-to-end-proof))

**Catch-up, 5-minute outage.**

| Check | Gate | 1.25× | 1.5× |
|---|---|---|---|
| Publish sessions / viewer sessions | 1 / 1 | 1 / 1 | 1 / 1 |
| Video and audio continuity (PTS, gaps) | 0 gaps | 0 (max 34 ms video, 1 ms audio) | 0 (max 34 ms video, 1 ms audio) |
| Every source second shown, in order, none twice | all | 1800 of 1800; 45,227 footage frames, 0 repeated, 0 out of order | 1800 of 1800; 45,218 footage frames, 0 repeated, 0 out of order |
| Tone during catch-up (pitch kept) | 1000 Hz ± 2% | 1000.0–1001.4 Hz over 1,169 windows | 1000.0–1000.9 Hz over 584 windows |
| Back to `buffer_target` within the arithmetic + 2 min | 1200 s + 120 s (1.25×); 600 s + 120 s (1.5×) | 1170 s | 586 s |
| Holding visible after uploads stopped | ≤ 10 s | 6.3 s | 6.2 s |

The prediction is the outage length over (s − 1): 300 s / 0.25 = 1200 s, 300 s / 0.5 = 600 s. It came in a little early because the phone kept recording during the outage and the uploads after it arrive faster than real time, so the playout starts the catch-up with the backlog already complete.

**Hold.** No limit: every second shown, speed never above 1×, the first outage (40 s) held from 6.2 s after uploads stopped, and the second (20 s) needed no holding at all, because the 40 s of delay from the first was stored footage that covered it. Final delay 42.1 s = starting delay (8 s plus start-up) + 34.1 s holding, within the ±2 s gate. With `max_delay_s` = 20: the delay after the first outage (about 30 s) was brought back to 20 s at 1.5× in 42 s, then 1×; the second outage held after 19.7 s, the time the 20 s of stored footage took to play.

The plan's wording, "final delay equals the total gap time", only holds when outages don't overlap the stored delay; the gate now checks starting delay plus time actually spent holding, which is what a viewer experiences.

**Restart mid catch-up.** One publish session per playout process (2 for 1 kill), output back 1.7 s after the kill, 28 frames repeated at the join (gate ≤ 30), nothing skipped, 240 of 240 seconds shown. The first attempt failed this gate: the viewer, reconnecting after the restart, missed 1.7 s of catch-up footage (second 72) because the restarted playout went straight back to footage. A restarted playout now shows the holding picture for 3 s first, so every reader of the output (viewers here, the destination forwarders in M5) is back before footage plays.

## Found and fixed during these runs

- **The API could answer before its write was committed.** Pool connections weren't in autocommit mode, so the first statement opened a transaction, `conn.transaction()` blocks became savepoints, and the commit waited until the pool took the connection back, which can be after the response is sent. The hold run's `finish`, sent right after its epoch end, got `409 epochs without an end call`. That ordering also applied to segment acknowledgements, which the phone treats as "safe to delete". Pool connections now autocommit, so each transaction commits before its handler answers.
- **The restart skip** above.

## Not measured here

- Listening test notes for speech at 1.25× and 1.5× (Reuben; the S1 samples are in `/mnt/project-files/streamrelay/s1-samples/`).
- The beep-every-1/s-seconds check: pitch is checked on the tone, the beeps are not counted.
- Client restarted mid-outage: the reconciliation it relies on is covered by the M3 chaos run and the Core tests, not re-run with catch-up.
- The iPhone end-to-end proof.

Each folder holds `verify.md` / `verify.json` (the checker's report), the phone and playout logs, and the segment and state summaries. Recordings are not kept (hundreds of MB); rerun the command to make them.
