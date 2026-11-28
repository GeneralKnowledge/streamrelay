"""M4 end-to-end proof, server side: watches one broadcast from the iPhone while the person follows
tests/e2e/phone-outage.md, records the receiver's view of the output, and checks the result.

    python3 tools/e2e/watch.py --db postgresql://... --rtmp rtmp://127.0.0.1:1935/live/<id> --out <dir>
        [--broadcast <id>] [--speed 1.25]
    # then, after pulling the recording folder off the phone (Files app):
    python3 tools/e2e/watch.py --db ... --broadcast <id> --out <dir> --check <pulled folder>

While watching it prints each step it can confirm (receiving and publishing, holding published,
holes filled, catching up at the configured speed, back to live, one receiver session) and writes
state.jsonl (every 2 s) and rec<N>.flv (one file per receiver session). Stop it with Ctrl-C when
the person stops the broadcast. With --check it compares the phone's own manifest with what the
server stored and played: every recorded segment stored with the same SHA-256 and played once,
in order, nothing skipped or damaged. Writes report.json; exit status 1 if a check fails.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from typing import Any

import psycopg


def latest_broadcast(db: psycopg.Connection) -> str:
    row = db.execute("SELECT id FROM broadcasts ORDER BY created_at DESC LIMIT 1").fetchone()
    if row is None:
        sys.exit("no broadcasts yet: start one on the iPhone first")
    return str(row[0])


def snapshot(db: psycopg.Connection, bid: str) -> dict[str, Any]:
    b = db.execute("SELECT state, catch_up_mode, catch_up_max_speed FROM broadcasts WHERE id = %s", (bid,)).fetchone()
    p = db.execute("SELECT speed, behind_live_ms, position_us FROM playout_checkpoints WHERE broadcast_id = %s",
                   (bid,)).fetchone()
    holes = db.execute(
        "SELECT count(*) FROM (SELECT epoch, sequence, lag(sequence) OVER (PARTITION BY epoch ORDER BY sequence) AS prev"
        " FROM segments WHERE broadcast_id = %s) s WHERE prev IS NOT NULL AND sequence > prev + 1", (bid,)).fetchone()
    n = db.execute("SELECT count(*), count(played_at) FROM segments WHERE broadcast_id = %s", (bid,)).fetchone()
    return {"wall": round(time.time(), 2), "state": b[0] if b else None, "mode": b[1] if b else None,
            "max_speed": float(b[2]) if b else None, "speed": float(p[0]) if p else None,
            "behind_live_ms": p[1] if p else None, "holes": holes[0] if holes else None,
            "stored": n[0] if n else 0, "played": n[1] if n else 0}


class Recorder:
    """Records the receiver's view (rec0.flv, rec1.flv, ...); each new file is one more receiver session."""

    def __init__(self, url: str, out: str) -> None:
        self.url, self.out, self.sessions = url, out, 0
        self.proc: subprocess.Popen[bytes] | None = None
        self.bytes_at: list[tuple[float, int]] = []

    def poll(self) -> None:
        if self.proc is None or self.proc.poll() is not None:
            path = os.path.join(self.out, f"rec{self.sessions}.flv")
            if self.proc is not None and os.path.exists(path) and os.path.getsize(path) > 0:
                self.sessions += 1
                path = os.path.join(self.out, f"rec{self.sessions}.flv")
            self.proc = subprocess.Popen(["ffmpeg", "-loglevel", "error", "-y", "-rw_timeout", "10000000",
                                          "-i", self.url, "-c", "copy", path],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=open(os.path.join(self.out, "recorder.log"), "a"))
        size = sum(os.path.getsize(os.path.join(self.out, f)) for f in os.listdir(self.out) if f.endswith(".flv"))
        self.bytes_at.append((time.time(), size))

    def growing(self) -> bool:
        """Output bytes arrived in the last 6 s."""
        old = [s for t, s in self.bytes_at if t < time.time() - 6]
        return bool(old) and self.bytes_at[-1][1] > old[-1]

    def stop(self) -> int:
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
            self.proc.wait(10)
        files = [f for f in os.listdir(self.out) if f.startswith("rec") and f.endswith(".flv")
                 and os.path.getsize(os.path.join(self.out, f)) > 0]
        return len(files)


def watch(a: argparse.Namespace, db: psycopg.Connection, bid: str) -> None:
    rec = Recorder(a.rtmp, a.out)
    said: set[str] = set()
    seen: list[str] = []

    def say(key: str, text: str) -> None:
        if key not in said:
            said.add(key)
            print(time.strftime("%H:%M:%S"), text, flush=True)

    stop = False

    def on_int(*_: object) -> None:
        nonlocal stop
        stop = True
    signal.signal(signal.SIGINT, on_int)
    print(f"watching broadcast {bid}; Ctrl-C when the person has stopped it", flush=True)
    with open(os.path.join(a.out, "state.jsonl"), "a") as log:
        while not stop:
            rec.poll()
            s = snapshot(db, bid)
            s["receiver_sessions"] = rec.sessions + 1
            s["output_growing"] = rec.growing()
            log.write(json.dumps(s) + "\n")
            log.flush()
            st = s["state"]
            if not seen or seen[-1] != st:
                seen.append(st)
            if st == "live" and s["output_growing"] and "holding" not in seen:
                say("2", "step 2 OK: the relay is receiving and publishing")
            if st == "holding" and s["output_growing"]:
                say("5", "step 5 OK: holding media is being published")
            if "holding" in seen and st != "holding" and s["holes"] == 0:
                say("7", f"step 7 OK: the missing segments arrived (no holes, {s['stored']} stored)")
            if st == "catching_up" and s["speed"] and abs(s["speed"] - (a.speed or s["max_speed"] or 0)) < 0.01:
                say("8", f"step 8 OK: catching up at {s['speed']}x, {s['behind_live_ms'] / 1000:.0f} s behind live")
            if "catching_up" in seen and st == "live":
                say("10", "step 10 OK: back to live; the person can stop the broadcast")
            if rec.sessions:
                say("9x", f"step 9 PROBLEM: the receiver reconnected ({rec.sessions + 1} sessions)")
            time.sleep(2)
    n = rec.stop()
    print(f"step 9 {'OK' if n == 1 else 'PROBLEM'}: {n} receiver session(s)", flush=True)


def check(a: argparse.Namespace, db: psycopg.Connection, bid: str) -> int:
    man = sqlite3.connect(os.path.join(a.check, "manifest.sqlite"))
    phone = {(e, s): sha for e, s, sha in man.execute("SELECT epoch, sequence, sha256 FROM segments")}
    rows = db.execute("SELECT epoch, sequence, encode(sha256, 'hex'), played_at, play_result FROM segments"
                      " WHERE broadcast_id = %s", (bid,)).fetchall()
    server = {(e, s): (sha, at, res) for e, s, sha, at, res in rows}
    missing = sorted(set(phone) - set(server))
    wrong = sorted(k for k in phone if k in server and server[k][0] != phone[k].lower())
    extra = sorted(set(server) - set(phone))
    not_played = sorted(k for k, v in server.items() if v[2] != "played")
    order = [k for k, v in sorted(((k, v) for k, v in server.items() if v[1] is not None), key=lambda kv: kv[1][1])]
    out_of_order = sum(1 for x, y in zip(order, order[1:], strict=False) if y < x)
    checks = {
        "every phone segment stored": (not missing, f"{len(phone) - len(missing)} of {len(phone)}"),
        "same SHA-256 as the phone": (not wrong, f"{len(wrong)} differ"),
        "nothing the phone didn't record": (not extra, f"{len(extra)} extra"),
        "every segment played (none skipped or damaged)": (not not_played, f"{len(not_played)} not played"),
        "played in recording order": (out_of_order == 0, f"{out_of_order} out of order"),
    }
    sessions = len([f for f in os.listdir(a.out) if f.startswith("rec") and f.endswith(".flv")]) if os.path.isdir(a.out) else 0
    checks["one receiver session"] = (sessions == 1, f"{sessions} recordings")
    for name, (ok, val) in checks.items():
        print(f"{'PASS' if ok else 'FAIL'}  {name}: {val}")
    report = {"broadcast": bid, "checks": {k: {"passed": v[0], "value": v[1]} for k, v in checks.items()},
              "missing": missing[:50], "not_played": not_played[:50]}
    with open(os.path.join(a.out, "report.json"), "w") as f:
        json.dump(report, f, indent=1, default=str)
    return 0 if all(ok for ok, _ in checks.values()) else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=os.environ.get("SR_DATABASE_URL"), required="SR_DATABASE_URL" not in os.environ)
    ap.add_argument("--broadcast", help="default: the newest broadcast")
    ap.add_argument("--rtmp", help="the playout's output as a receiver reads it (MediaMTX path)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--speed", type=float, help="expected catch-up speed (default: the broadcast's own)")
    ap.add_argument("--check", metavar="FOLDER", help="pulled phone recording folder: compare and report")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    with psycopg.connect(a.db, autocommit=True) as db:
        bid = a.broadcast or latest_broadcast(db)
        if a.check:
            return check(a, db, bid)
        if not a.rtmp:
            ap.error("--rtmp is needed to watch")
        watch(a, db, bid)
    return 0


if __name__ == "__main__":
    sys.exit(main())
