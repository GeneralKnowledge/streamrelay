# M4 end-to-end proof: iPhone → relay → receiver, with a 5-minute outage

What it proves: a real iPhone broadcast survives 5 minutes without network. Viewers see the
holding picture, then every recorded second once and in order at the catch-up speed, and the
stream is back near live without the receiver reconnecting. Takes about 30 minutes.

Needs: the server (Hetzner, `https://`) with the playout and MediaMTX running, the iPhone app
paired with it, and a shell on the server. Before this sitting the app's plain-http exception is
removed or limited to debug builds (decision 2026-11-23).

## Server (one command)

```bash
python3 tools/e2e/watch.py --rtmp rtmp://127.0.0.1:1935/live/<broadcast id> --out tests/results/m4/<date>/e2e
```

`SR_DATABASE_URL` must be set (as for the API). Start it right after step 1, once the app shows
the broadcast; without `--broadcast` it takes the newest one. It prints each step it confirms.

## Person, on the iPhone

| Step | Do | The server script prints |
|---|---|---|
| 1 | Start a broadcast (Catch up, 1.25×). | |
| 2 | Wait for the script. | `step 2 OK: the relay is receiving and publishing` |
| 3 | Turn on airplane mode (or Wi-Fi off with mobile data off). Keep the app open and recording. | |
| 4 | Keep recording for 5 minutes. Note the time. | |
| 5 | | `step 5 OK: holding media is being published` |
| 6 | Turn airplane mode off. Note the time. | |
| 7 | Wait. The app's "Waiting to upload" falls to 0. | `step 7 OK: the missing segments arrived` |
| 8 | The app shows "Viewers: Catching up · N min behind live". | `step 8 OK: catching up at 1.25x` |
| 9 | | (only a PROBLEM line if the receiver reconnects) |
| 10 | Wait for "Viewers: Live" (about 20 minutes at 1.25×, 10 at 1.5×), then Stop. | `step 10 OK: back to live` |

Then on the server press Ctrl-C (prints the step 9 result), pull the recording folder off the
phone (Files app: On My iPhone > StreamRelay > Recordings > <id>) to the server, and run:

```bash
python3 tools/e2e/watch.py --broadcast <id> --out tests/results/m4/<date>/e2e --check <pulled folder>
python3 tools/ios_check/check_recording.py <pulled folder>
```

The first compares the phone's manifest with what the server stored and played (every recorded
segment stored with the same SHA-256, played once, in order, nothing skipped or damaged, one
receiver session). Keep `state.jsonl`, `report.json`, a short excerpt of `rec0.flv` around the
outage and the person's step notes (times, what the app showed) in the results folder.
