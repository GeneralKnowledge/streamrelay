| Check | Gate | Measured | Result |
|---|---|---|---|
| publish sessions at the receiver | 1 | 1 | pass |
| viewer sessions (no reconnect) | 1 | 1 | pass |
| viewer disconnected only after the broadcast ended | True | True | pass |
| viewer warnings | 0 | 0 | pass |
| video PTS strictly increasing | 0 | 0 non-increasing of 54520 | pass |
| video gaps over 1.5 frames | 0 | 0 (max 34.0 ms) | pass |
| audio gaps over 25 ms | 0 | 0 (max 1.0 ms) | pass |
| footage frames in source order, none twice | 0 repeated, 0 out of order | 45218 frames, 0 repeated, 0 out of order | pass |
| recorded switches match the playout log | <= 1 frame | 4 switches, max 0 frame off | pass |
| gap 1: holding visible after uploads stopped | <= 10 s | 6.2 s | pass |
| gap 1: footage back after uploads resumed | <= 12 s | 0.4 s | pass |
| every source second shown (nothing skipped) | all | 1800 of 1800 | pass |
| tone pitch during catch-up (1 kHz) | 1000 Hz ±2% | 1000.0-1000.9 Hz over 584 windows | pass |
| catch-up 1: back to target within prediction + 2 min | <= 720 s | 586 s (predicted 600 s) | pass |

**Verdict: pass.**
