# M5 local fan-out bench, 2026-11-28

**Verdict: pass on every gate.** `tests/media-continuity/m5_fanout.sh`: a 6-minute test clip uploaded in real time by the fake phone (catch-up mode), played out once, and forwarded by `streamrelay-fanout` to four local `rtmps://` receivers (MediaMTX v1.9.3, TLS only). Receiver **b** was cut off with `iptables -j DROP` from 120 s to 240 s. Receivers **self** (self-signed certificate) and **other** (certificate from the trusted test CA, but for another hostname) must be refused.

Machine: the cloud container (4 vCPU), FFmpeg 6.1.1 with GnuTLS, PostgreSQL 16, Python 3.13. It ran alongside the M4 1.25× bench (separate ports).

## Gates ([milestones M5](../../../../docs/plan/milestones.md#m5-destination-fanout))

| Check | Gate | Measured | Result |
|---|---|---|---|
| a: one publish at the receiver for the whole run | 1 | 1 | pass |
| a: no reconnects reported by the API | 0 | 0 | pass |
| a: footage in source order, none twice | 0, 0 | 10,771 frames, 0 repeated, 0 out of order | pass |
| b: was up before the block | publish before 120 s | published at 6.3 s | pass |
| b: reconnected by itself after the block lifted | ≤ 40 s | 8.3 s (publish at 248.3 s) | pass |
| b: reconnects counted by the API | ≥ 1 | 6 | pass |
| b: footage in source order in both sessions | 0, 0 | 3,324 + 3,571 frames, 0 repeated, 0 out of order | pass |
| self: self-signed certificate refused | nothing delivered | 0 sessions; API: `[tls] Peer certificate failed verification` | pass |
| other: certificate for another hostname refused | nothing delivered | 0 sessions; API: `[tls] The certificate's owner does not match hostname localhost` | pass |
| Stream keys in server logs, `events`, API answers | none | none (raw and URL-encoded searched) | pass |

Reconnects are measured from each receiver's own log (when the forwarder started publishing), not from the fan-out's log. The key scan covers every file the server side wrote (API, playout, fan-out logs, `events` dump, status and destination answers). It leaves out the test's own side, which holds the keys by design: the receivers' logs and the recorders reading from them.

## What else the run showed

- **A blocked destination never touched the other one.** a's single session ran from 6 s to the end of the broadcast while b's forwarder failed 6 times (`[tcp] Connection ... failed`, 1 s doubling to 30 s).
- **The 8.3 s back** is mostly the retry delay: b's forwarder was waiting out its backoff when the block lifted. A capped backoff of 30 s means a destination is back at most about 30 s after it becomes reachable again.
- **Bad certificates keep failing politely**: 16 tries each over 6 minutes, never delivering a byte, with the TLS reason shown on the status API.
- **The end of the broadcast isn't counted as a drop.** MediaMTX ends its readers with an I/O error when the playout stops publishing; the forwarder checks the broadcast's state and stops instead of retrying (an earlier run counted it as a reconnect, fixed in the same PR).

## Not covered here

Real Twitch and YouTube test channels (45-minute broadcast, 5-minute outage, forced playout restart, platform health and VOD continuity) wait on test channels and the platform-terms check (risk R9). The server image's FFmpeg (Debian's, in `python:3.12-slim`) still needs the same two certificate checks when it is built for the Hetzner server (ADR 0006).

Files: `fanout_report.json` (checker output), `status.json` and `destinations.json` (API answers at the end), `events.txt`, `fanout.log`, `playout.log`, `phone.jsonl`, `block.log`.
