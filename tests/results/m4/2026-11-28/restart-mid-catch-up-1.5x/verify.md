| Check | Gate | Measured | Result |
|---|---|---|---|
| one publish session per playout process | 2 | 2 sessions, 1 kills | pass |
| restart 1: output back after the kill | < 5 s | 1.7 s | pass |
| restart 1: frames repeated at the join | <= 30 (1 s) | 28 | pass |
| restart 1: nothing skipped at the join | <= +3 (catch-up frame drop) | next frame -32 | pass |
| recording 0: footage frames in source order, none twice | 0 repeated, 0 out of order | 1727 frames, 0 repeated, 0 out of order | pass |
| recording 1: footage frames in source order, none twice | 0 repeated, 0 out of order | 4337 frames, 0 repeated, 0 out of order | pass |
| recording 0: video PTS strictly increasing | 0 | 0 non-increasing of 2902 | pass |
| recording 0: video gaps over 1.5 frames | 0 | 0 (max 34.0 ms) | pass |
| recording 1: video PTS strictly increasing | 0 | 0 non-increasing of 4668 | pass |
| recording 1: video gaps over 1.5 frames | 0 | 0 (max 34.0 ms) | pass |
| every source second shown (nothing skipped) | all | 240 of 240 | pass |

**Verdict: pass.**
