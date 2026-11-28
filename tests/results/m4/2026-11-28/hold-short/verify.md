| Check | Gate | Measured | Result |
|---|---|---|---|
| publish sessions at the receiver | 1 | 1 | pass |
| viewer sessions (no reconnect) | 1 | 1 | pass |
| viewer disconnected only after the broadcast ended | True | True | pass |
| viewer warnings | 0 | 0 | pass |
| video PTS strictly increasing | 0 | 0 non-increasing of 8674 | pass |
| video gaps over 1.5 frames | 0 | 0 (max 34.0 ms) | pass |
| audio gaps over 25 ms | 0 | 0 (max 1.0 ms) | pass |
| footage frames in source order, none twice | 0 repeated, 0 out of order | 7200 frames, 0 repeated, 0 out of order | pass |
| recorded switches match the playout log | <= 1 frame | 4 switches, max 0 frame off | pass |
| gap 1: holding visible after uploads stopped | <= 10 s | 6.2 s | pass |
| gap 1: footage back after uploads resumed | <= 12 s | 0.3 s | pass |
| gap 2: covered by 40 s of stored footage, no holding | none | none | pass |
| every source second shown (nothing skipped) | all | 240 of 240 | pass |
| hold without a limit never speeds up | 1x | max 1.0x | pass |
| final delay = starting delay + time holding | ±2 s | 42.1 s vs 43.2 s | pass |

**Verdict: pass.**
