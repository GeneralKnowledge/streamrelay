"""Check a media-continuity run from an independent recording of the output.

Reads, from a run folder made by tests/media-continuity/run_upload.sh:
  rec.flv         what a viewer (ffmpeg -c copy) received from MediaMTX
  mediamtx.log    the receiver's log: publish and read sessions
  reader.log      the viewer's warnings
  phone.jsonl     the fake phone's log: offline windows, uploads
  playout.jsonl   the playout's log: output clock start, what it showed, CPU

Every check is computed from the recording, except two that need wall-clock
time (when holding appeared, when footage came back): those map a recorded
frame to the playout's output clock (output frame n is sent at t0 + n/30),
anchored on the first footage frame, and the mapping is cross-checked against
every switch the playout logged.

Writes verify.json and verify.md into the run folder; exits 1 if a gate fails.

    python3 tools/verify/verify.py RUN_DIR [--buffer-target 8] [--resume-threshold 10]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass

import av
import numpy as np

FPS = 30
BITS, BLOCK = 24, 40
HOLD = (1 << BITS) - 1
CENTERS = [i * BLOCK + BLOCK // 2 for i in range(BITS)]


def jl(path: str) -> list[dict]:
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def read_codes(path: str) -> list[int]:
    """Barcode value of every decoded frame, in decode-output order."""
    out = []
    with av.open(path) as c:
        for f in c.decode(video=0):
            y = f.planes[0]
            row = np.frombuffer(y, np.uint8).reshape(-1, y.line_size)[BLOCK // 2]
            v = 0
            for b in row[CENTERS] > 128:
                v = (v << 1) | int(b)
            out.append(v)
    return out


def read_packets(path: str, kind: str) -> list[tuple[float, float]]:
    with av.open(path) as c:
        st = c.streams.video[0] if kind == "video" else c.streams.audio[0]
        return [(float(p.pts * p.time_base), float((p.duration or 0) * p.time_base))
                for p in c.demux(st) if p.pts is not None]


# ---- checks: pure functions, unit-tested in tests/unit/test_verify.py ----------------------------

@dataclass
class Check:
    name: str
    passed: bool
    value: object
    gate: str

    def row(self) -> str:
        return f"| {self.name} | {self.gate} | {self.value} | {'pass' if self.passed else '**FAIL**'} |"


def check_video_pts(pts: list[float]) -> list[Check]:
    d = np.diff(pts) if len(pts) > 1 else np.array([1 / FPS])
    bad = int((d <= 0).sum())
    gaps = int((d > 1.5 / FPS + 0.001).sum())
    return [Check("video PTS strictly increasing", bad == 0, f"{bad} non-increasing of {len(pts)}", "0"),
            Check("video gaps over 1.5 frames", gaps == 0, f"{gaps} (max {round(float(d.max()) * 1000, 1)} ms)", "0")]


def check_audio(packets: list[tuple[float, float]]) -> Check:
    gaps = [packets[i + 1][0] - (packets[i][0] + packets[i][1]) for i in range(len(packets) - 1)]
    big = sum(g > 0.025 for g in gaps)
    return Check("audio gaps over 25 ms", big == 0, f"{big} (max {round(max(gaps or [0]) * 1000, 1)} ms)", "0")


def check_order(codes: list[int]) -> Check:
    """Footage frames (not generated cards) appear in source order, none twice."""
    src = [c for c in codes if c != HOLD]
    d = np.diff(src) if len(src) > 1 else np.array([1])
    repeats = int((d == 0).sum())
    backwards = int((d < 0).sum())
    return Check("footage frames in source order, none twice", repeats == 0 and backwards == 0,
                 f"{len(src)} frames, {repeats} repeated, {backwards} out of order", "0 repeated, 0 out of order")


def runs(codes: list[int]) -> list[tuple[str, int, int]]:
    """(kind, first index, last index) for each run of footage or generated frames."""
    out: list[tuple[str, int, int]] = []
    for i, c in enumerate(codes):
        k = "card" if c == HOLD else "footage"
        if out and out[-1][0] == k:
            out[-1] = (k, out[-1][1], i)
        else:
            out.append((k, i, i))
    return out


def gap_timing(codes: list[int], offset: int, t0: float, windows: list[tuple[float, float]],
               buffer_target: float, resume_threshold: float, play: list[dict] | None = None) -> list[Check]:
    """For each upload outage: when holding became visible and when footage came back.

    Recorded frame k was sent at wall time t0 + (k + offset) / 30. With the playout log, an outage
    shorter than the stored footage ahead at its start (catch_up and hold run that far behind after
    an earlier outage) needs no holding: the check is then that none was shown during it.
    """
    wall = [t0 + (k + offset) / FPS for k in range(len(codes))]
    rs = runs(codes)
    checks = []
    hold_gate, back_gate = f"<= {buffer_target + 2:.0f} s", f"<= {resume_threshold + 2:.0f} s"
    secs = [e for e in play or [] if e["event"] == "second" and "backlog_s" in e]
    for i, (start, end) in enumerate(windows, 1):
        ahead = next((e["backlog_s"] for e in secs if e["wall"] >= start), None)
        if ahead is not None and ahead > (end - start) + 2:
            shown = any(kind == "card" and wall[b] >= start and wall[a] <= end + ahead for kind, a, b in rs)
            checks.append(Check(f"gap {i}: covered by {ahead:.0f} s of stored footage, no holding",
                                not shown, "holding shown" if shown else "none", "none"))
            continue
        hold = next(((a, b) for kind, a, b in rs if kind == "card" and wall[b] >= start), None)
        if hold is None or wall[hold[0]] > end + resume_threshold + 30:
            checks.append(Check(f"gap {i}: holding visible after uploads stopped", False, "never", hold_gate))
            continue
        appear = wall[hold[0]] - start
        # the stored footage ahead plays out first: the buffer target, or more after an earlier outage
        lead = max(buffer_target, ahead or 0.0)
        checks.append(Check(f"gap {i}: holding visible after uploads stopped", appear <= lead + 2,
                            f"{appear:.1f} s", f"<= {lead + 2:.0f} s"))
        if hold[1] + 1 >= len(codes):
            checks.append(Check(f"gap {i}: footage back after uploads resumed", False, "never", back_gate))
            continue
        back = wall[hold[1] + 1] - end
        checks.append(Check(f"gap {i}: footage back after uploads resumed", back <= resume_threshold + 2,
                            f"{back:.1f} s", back_gate))
    return checks


def tone_hz(x: np.ndarray, sr: int = 48000) -> float:
    """The test tone's frequency in a window of samples: the strongest peak between 500 and 1500 Hz
    (the clip's 1 kHz tone; its 2 kHz second markers are outside), refined by parabolic interpolation."""
    w = x * np.hanning(len(x))
    mag = np.abs(np.fft.rfft(w))
    freqs = np.fft.rfftfreq(len(w), 1 / sr)
    band = np.where((freqs >= 500) & (freqs <= 1500))[0]
    i = int(band[np.argmax(mag[band])])
    a, b, c = np.log(mag[i - 1] + 1e-12), np.log(mag[i] + 1e-12), np.log(mag[i + 1] + 1e-12)
    shift = 0.5 * (a - c) / (a - 2 * b + c) if (a - 2 * b + c) != 0 else 0.0
    return float((i + shift) * sr / len(w))


def check_all_seconds(codes: list[int], first: int, last: int) -> Check:
    """catch_up and hold skip nothing: every source second from first to last appears."""
    seen = {c // FPS for c in codes if c != HOLD}
    missing = [s for s in range(first, last + 1) if s not in seen]
    return Check("every source second shown (nothing skipped)", not missing,
                 f"{last - first + 1 - len(missing)} of {last - first + 1}" + (f", missing {missing[:10]}" if missing else ""),
                 "all")


def read_audio(path: str) -> tuple[np.ndarray, float]:
    """Mono audio of the recording and the pts (s) of its first sample."""
    out, start = [], None
    with av.open(path) as c:
        rs = av.AudioResampler(format="flt", layout="mono", rate=48000)
        for f in c.decode(audio=0):
            if start is None and f.pts is not None:
                start = float(f.pts * f.time_base)
            for r in rs.resample(f):
                out.append(r.to_ndarray().reshape(-1))
    return (np.concatenate(out) if out else np.zeros(0, np.float32)), (start or 0.0)


def catch_up_checks(play: list[dict], audio: np.ndarray, a0: float, n0: int, speed: float,
                    backlog_target: float | None, windows: list[tuple[float, float]]
                    ) -> tuple[list[Check], dict[str, object]]:
    """Pitch during catch-up, and how long it took to get back to the target.

    Output frame n is at recording time (n - n0) / 30 + a0, where n0 is the output frame of the
    recording's first sample (taken from the clock mapping)."""
    info: dict[str, object] = {}
    checks: list[Check] = []
    fast = [e for e in play if e["event"] == "second" and e.get("speed", 1.0) >= speed - 1e-3]
    hz = []
    for e in fast:
        t = (e["n"] - n0) / FPS - a0
        i0, i1 = int((t - 0.9) * 48000), int((t - 0.1) * 48000)    # the 0.8 s before this second's log line
        if i0 < 0 or i1 > len(audio):
            continue
        seg = audio[i0:i1]
        if np.sqrt(np.mean(seg ** 2)) < 0.05:                     # comfort noise or a card: no tone
            continue
        hz.append(tone_hz(seg))
    info["catch_up_seconds_at_full_speed"] = len(fast)
    if fast:
        dev = max((abs(h - 1000) / 10 for h in hz), default=None)
        checks.append(Check("tone pitch during catch-up (1 kHz)", bool(hz) and dev is not None and dev <= 2.0,
                            f"{min(hz):.1f}-{max(hz):.1f} Hz over {len(hz)} windows" if hz else "no windows",
                            "1000 Hz ±2%"))
    else:
        checks.append(Check("catch-up happened at the configured speed", False, "never at full speed",
                            f"{speed}x"))
    # each catch-up episode: back to 1x within the arithmetic's prediction + 2 min
    goals = [e for e in play if e["event"] == "speed_goal"]
    eps = []
    for i, g in enumerate(goals):
        if g["goal"] > 1.0:
            end = next((h for h in goals[i + 1:] if h["goal"] <= 1.0), None)
            # the arithmetic (milestones M4): an outage of B seconds takes B / (s - 1) to play back
            outage = max((e - s0 for s0, e in windows if e <= g["wall"] + 1), default=g["backlog_s"])
            pred = outage / (speed - 1)
            took = (end["wall"] - g["wall"]) if end else None
            eps.append({"backlog_s": g["backlog_s"], "outage_s": round(outage, 1), "predicted_s": round(pred, 1),
                        "took_s": round(took, 1) if took is not None else None})
            # 'end' before the broadcast finished: compare; no end = still catching up at the finish
            checks.append(Check(f"catch-up {len(eps)}: back to target within prediction + 2 min",
                                took is not None and took <= pred + 120,
                                f"{took:.0f} s (predicted {pred:.0f} s)" if took is not None else "never",
                                f"<= {pred + 120:.0f} s"))
    info["catch_up_episodes"] = eps
    return checks, info


def restart_checks(codes_per_rec: list[list[int]], kills: list[float], starts: list[float]) -> list[Check]:
    """A playout killed and restarted: the receiver reconnects once per kill, quickly, and the footage
    carries on where it stopped (at most about a second repeated, nothing skipped)."""
    checks = [Check("one publish session per playout process", len(codes_per_rec) == len(kills) + 1,
                    f"{len(codes_per_rec)} sessions, {len(kills)} kills", f"{len(kills) + 1}")]
    for i, k in enumerate(kills):
        nxt = min((t for t in starts if t > k), default=None)
        gap = (nxt - k) if nxt is not None else None
        checks.append(Check(f"restart {i + 1}: output back after the kill", gap is not None and gap < 5,
                            f"{gap:.1f} s" if gap is not None else "never", "< 5 s"))
    for i in range(1, len(codes_per_rec)):
        before = [c for c in codes_per_rec[i - 1] if c != HOLD]
        after = [c for c in codes_per_rec[i] if c != HOLD]
        if not before or not after:
            continue
        repeated = sum(1 for c in after if c <= before[-1])
        jump = after[0] - before[-1]
        checks.append(Check(f"restart {i}: frames repeated at the join", repeated <= FPS, repeated, "<= 30 (1 s)"))
        checks.append(Check(f"restart {i}: nothing skipped at the join", jump <= 3, f"next frame {jump:+d}",
                            "<= +3 (catch-up frame drop)"))
    for i, codes in enumerate(codes_per_rec):
        c = check_order(codes)
        c.name = f"recording {i}: {c.name}"
        checks.append(c)
    return checks


def count_sessions(mtx_log: str, path: str) -> tuple[int, int]:
    pub = len(re.findall(rf"is publishing to path '{re.escape(path)}'", mtx_log))
    read = len(re.findall(rf"is reading from path '{re.escape(path)}'", mtx_log))
    return pub, read


def viewer_closed_after_publisher(mtx_log: str) -> bool:
    """MediaMTX closes the reader only when (or after) the publisher's connection ends."""
    conns: dict[str, str] = {}
    closed: dict[str, str] = {}
    for line in mtx_log.splitlines():
        m = re.match(r"(\S+ \S+) .*\[conn ([\d.:]+)\] (is publishing|is reading|closed)", line)
        if not m:
            continue
        t, conn, what = m.groups()
        if what == "closed":
            closed[conn] = t
        else:
            conns[conn] = what
    pubs = [closed.get(c) for c, w in conns.items() if w == "is publishing"]
    reads = [closed.get(c) for c, w in conns.items() if w == "is reading"]
    if not pubs or not reads or any(t is None for t in pubs + reads):
        return False
    return min(t for t in reads if t) >= max(t for t in pubs if t)


# ---- main ----------------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("run")
    ap.add_argument("--buffer-target", type=float, default=8.0)
    ap.add_argument("--resume-threshold", type=float, default=10.0)
    ap.add_argument("--mode", default="skip_to_live", choices=["catch_up", "hold", "skip_to_live"])
    ap.add_argument("--speed", type=float, default=1.25, help="the broadcast's catch-up speed")
    ap.add_argument("--max-delay", type=float, help="hold mode's max_delay_s, if set")
    a = ap.parse_args(argv)
    W = a.run
    rec = os.path.join(W, "rec.flv")
    if not os.path.exists(rec):                       # a run with playout kills: one recording per session
        return main_restart(a)
    phone = jl(os.path.join(W, "phone.jsonl"))
    play = jl(os.path.join(W, "playout.jsonl"))
    start = next(e for e in phone if e["event"] == "start")
    bid = start["broadcast_id"]
    ptstart = next(e for e in play if e["event"] == "start")
    t0 = ptstart["t0"] - ptstart["n"] / FPS           # wall time of output frame 0 on this process's clock
    windows = []
    for e in phone:
        if e["event"] == "offline_start":
            windows.append([e["wall"], None])
        elif e["event"] == "offline_end":
            windows[-1][1] = e["wall"]
    windows_t = [(s, e) for s, e in windows if e is not None]
    checks: list[Check] = []
    R: dict[str, object] = {"broadcast_id": bid, "offline_windows_rel_s": start["offline"]}

    mtx = open(os.path.join(W, "mediamtx.log")).read()
    pub, read = count_sessions(mtx, f"live/{bid}")
    checks.append(Check("publish sessions at the receiver", pub == 1, pub, "1"))
    checks.append(Check("viewer sessions (no reconnect)", read == 1, read, "1"))
    closed = viewer_closed_after_publisher(mtx)
    checks.append(Check("viewer disconnected only after the broadcast ended", closed, closed, "True"))
    # ffmpeg reports the end of the stream as an I/O error on its last read: not a warning
    reader_lines = [ln for ln in open(os.path.join(W, "reader.log")).read().splitlines()
                    if ln.strip() and "Input/output error" not in ln]
    checks.append(Check("viewer warnings", not reader_lines, len(reader_lines), "0"))
    R["viewer_warning_lines"] = reader_lines[:20]

    vp = [p[0] for p in read_packets(rec, "video")]
    checks += check_video_pts(vp)
    checks.append(check_audio(read_packets(rec, "audio")))
    R["recording_seconds"] = round(vp[-1] - vp[0], 1)

    codes = read_codes(rec)
    checks.append(check_order(codes))
    src = [c for c in codes if c != HOLD]
    seen = sorted({c // FPS for c in src})
    R["source_seconds_shown"] = len(seen)
    R["source_seconds_range"] = [seen[0], seen[-1]] if seen else None
    R["source_frame_largest_step"] = int(np.diff(src).max()) if len(src) > 1 else None

    # map recorded frames to the output clock: first footage frame <-> first 'showing footage' event
    shows = [e for e in play if e["event"] == "showing"]
    first_footage_n = next(e["n"] for e in shows if e["what"] == "footage")
    k0 = next(i for i, c in enumerate(codes) if c != HOLD)
    offset = first_footage_n - k0
    rec_switches = [b + 1 for _, _, b in runs(codes)[:-1]]
    log_switches = [e["n"] - offset for e in shows if e["what"] in ("footage", "holding", "ended", "interrupted")]
    mism = [min((abs(k - n) for n in log_switches), default=999) for k in rec_switches]
    R["clock_mapping"] = {"offset_frames": offset, "recorded_switches": len(rec_switches),
                          "max_mismatch_frames": max(mism, default=0)}
    checks.append(Check("recorded switches match the playout log", max(mism, default=0) <= 1,
                        f"{len(rec_switches)} switches, max {max(mism, default=0)} frame off", "<= 1 frame"))
    checks += gap_timing(codes, offset, t0, windows_t, a.buffer_target, a.resume_threshold,
                         play if a.mode != "skip_to_live" else None)
    if a.mode != "skip_to_live":
        last_src = (start["segments"] * 2) - 1           # 2 s segments
        checks.append(check_all_seconds(codes, 0, last_src))
        target = a.buffer_target if a.mode == "catch_up" else a.max_delay
        if target is not None:
            audio, a0 = read_audio(rec)
            more, info = catch_up_checks(play, audio, a0 - vp[0], offset, a.speed, target, windows_t)
            checks += more
            R.update(info)
        else:                                            # hold without a limit: never faster than 1x
            fastest = max((e.get("speed", 1.0) for e in play if e["event"] == "second"), default=1.0)
            checks.append(Check("hold without a limit never speeds up", fastest <= 1.0, f"max {fastest}x", "1x"))
        # the delay at the end of the broadcast (last footage on air minus end of capture)
        last_footage = max((e["wall"] for e in play if e["event"] == "second" and e["showing"] == "footage"),
                           default=None)
        cap_end = start["t0"] + start["duration_s"]
        if last_footage is not None:
            R["final_delay_s"] = round(last_footage - cap_end, 1)
            R["total_offline_s"] = round(sum(e - s0 for s0, e in windows_t), 1)
            if a.mode == "hold" and target is None:
                # hold without a limit: the delay only grows, by the time spent holding (an outage the
                # stored footage covers adds nothing), so it ends at the starting delay plus that
                states = [e for e in play if e["event"] == "state"]
                held = sum(nxt["wall"] - e["wall"] for e, nxt in zip(states, states[1:], strict=False)
                           if e["state"] == "holding")
                first = min((e["wall"] for e in play if e["event"] == "second" and e["showing"] == "footage"),
                            default=start["t0"])
                expect = (first - start["t0"]) + held
                R["holding_s"] = round(held, 1)
                checks.append(Check("final delay = starting delay + time holding", abs(R["final_delay_s"] - expect) <= 2,
                                    f"{R['final_delay_s']} s vs {expect:.1f} s", "±2 s"))

    # informative: CPU, lateness, what the phone and the store say
    secs = [e for e in play if e["event"] == "second"]
    by: dict[str, list[float]] = {}
    for s in secs:
        by.setdefault(s["showing"], []).append(s["cpu"])
    end = next((e for e in play if e["event"] == "end"), {})
    R["cpu_mean_core"] = round(float(np.mean([s["cpu"] for s in secs])), 3) if secs else None
    R["cpu_by_showing"] = {k: round(float(np.mean(v)), 3) for k, v in by.items()}
    R["cpu_max_1s"] = max((s["cpu"] for s in secs), default=None)
    R["late_ticks"], R["late_max_s"] = end.get("late_ticks"), end.get("late_max")
    puts = [e for e in phone if e["event"] == "put"]
    R["phone_puts"] = {str(k): sum(1 for p in puts if p["status"] == k) for k in sorted({p["status"] for p in puts})}
    fin = next((e for e in phone if e["event"] == "finish"), {})
    R["phone_acknowledged"], R["phone_segments"] = fin.get("acked"), start["segments"]
    archive = os.path.join(W, "segments_played.txt")
    if os.path.exists(archive):
        R["store_play_results"] = dict(ln.split("|") for ln in open(archive).read().split())
    R["checks"] = [c.__dict__ for c in checks]
    ok = all(c.passed for c in checks)
    R["verdict"] = "pass" if ok else "fail"
    json.dump(R, open(os.path.join(W, "verify.json"), "w"), indent=1)
    md = ["| Check | Gate | Measured | Result |", "|---|---|---|---|"] + [c.row() for c in checks]
    md.append("")
    md.append(f"**Verdict: {R['verdict']}.**")
    open(os.path.join(W, "verify.md"), "w").write("\n".join(md) + "\n")
    print("\n".join(md))
    print(json.dumps({k: v for k, v in R.items() if k != "checks"}, indent=1))
    return 0 if ok else 1


def main_restart(a: argparse.Namespace) -> int:
    """Verify a run with playout kills (KILL_PLAYOUT_AT): rec0.flv, rec1.flv, ... one per publish session."""
    import glob
    W = a.run
    recs = sorted(glob.glob(os.path.join(W, "rec*.flv")), key=lambda p: int(re.findall(r"rec(\d+)", p)[-1]))
    recs = [r for r in recs if os.path.getsize(r) > 0]
    play = jl(os.path.join(W, "playout.jsonl"))
    phone = jl(os.path.join(W, "phone.jsonl"))
    start = next(e for e in phone if e["event"] == "start")
    kills = [float(ln.split()[0]) for ln in open(os.path.join(W, "kills.log")).read().splitlines() if ln.strip()]
    starts = [e["wall"] for e in play if e["event"] == "start"]
    codes = [read_codes(r) for r in recs]
    checks = restart_checks(codes, kills, starts)
    for i, r in enumerate(recs):
        for c in check_video_pts([p[0] for p in read_packets(r, "video")]):
            c.name = f"recording {i}: {c.name}"
            checks.append(c)
    allc = [c for cs in codes for c in cs]
    if a.mode != "skip_to_live":
        checks.append(check_all_seconds(allc, 0, start["segments"] * 2 - 1))
    restored = [e for e in play if e["event"] == "restored"]
    R: dict[str, object] = {"broadcast_id": start["broadcast_id"], "recordings": [os.path.basename(r) for r in recs],
                            "kills": kills, "restored_from": [e["checkpoint"] for e in restored],
                            "checks": [c.__dict__ for c in checks]}
    ok = all(c.passed for c in checks)
    R["verdict"] = "pass" if ok else "fail"
    json.dump(R, open(os.path.join(W, "verify.json"), "w"), indent=1)
    md = ["| Check | Gate | Measured | Result |", "|---|---|---|---|"] + [c.row() for c in checks]
    md += ["", f"**Verdict: {R['verdict']}.**"]
    open(os.path.join(W, "verify.md"), "w").write("\n".join(md) + "\n")
    print("\n".join(md))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
