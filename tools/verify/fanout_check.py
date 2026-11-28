"""Checks an M5 fan-out run (tests/media-continuity/m5_fanout.sh) made by run_upload.sh with FANOUT_RECEIVERS.

For every receiver: its recordings (dest-<name>-<n>.flv, one per session) hold footage in source
order with no frame twice. A receiver that was never blocked kept one session the whole time; a
blocked one reconnected by itself within the gate after the block lifted. The status API shows each
destination's reconnects, and no stream key appears anywhere: logs, events, API answers.

    python3 tools/verify/fanout_check.py <work dir> [--blocked b:60:120] [--reconnect-gate 40]
Exit status 1 if any check fails; writes fanout_report.json.
"""
from __future__ import annotations

import argparse
import glob
import importlib.util
import json
import os
import sys
import time
from typing import Any
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("verify", os.path.join(HERE, "verify.py"))
assert spec and spec.loader
verify = importlib.util.module_from_spec(spec)
sys.modules["verify"] = verify
spec.loader.exec_module(verify)
Check = verify.Check


def sessions(work: str, name: str) -> list[str]:
    files = glob.glob(os.path.join(work, f"dest-{name}-*.flv"))
    files = [f for f in files if os.path.getsize(f) > 0]
    return sorted(files, key=lambda f: int(f.rsplit("-", 1)[1].split(".")[0]))


def session_closes(work: str, name: str) -> list[float]:
    try:
        return [float(line.split()[0]) for line in open(os.path.join(work, f"dest-{name}.sessions"))]
    except FileNotFoundError:
        return []


def publishes(work: str, name: str) -> list[float]:
    """When the forwarder started publishing to a receiver, from the receiver's own log (MediaMTX, local time)."""
    out = []
    try:
        for line in open(os.path.join(work, f"rx-{name}.log")):
            if "] is publishing to path" in line:
                out.append(time.mktime(time.strptime(line[:19], "%Y/%m/%d %H:%M:%S")))
    except FileNotFoundError:
        pass
    return out


def key_leaks(work: str, keys: list[str]) -> list[str]:
    """Text files in the run that contain a stream key, raw or URL-encoded (receivers.txt is the test's own)."""
    hits = []
    forms = {f for k in keys for f in (k, quote(k, safe=""))}
    for path in glob.glob(os.path.join(work, "**", "*"), recursive=True):
        base = os.path.basename(path)
        # the test's own side knows the keys: its receiver list, the receivers (rx-*) and their recorders (dest-*)
        if not os.path.isfile(path) or base == "receivers.txt" or base.startswith(("rx-", "dest-")) \
                or base.endswith((".flv", ".mp4", ".m4s")):
            continue
        if "/store/" in path:
            continue
        with open(path, "rb") as fh:
            text = fh.read().decode(errors="replace")
        if any(f in text for f in forms):
            hits.append(os.path.relpath(path, work))
    return hits


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("work")
    ap.add_argument("--blocked", action="append", default=[], help="name:start_s:duration_s (from the phone's t0)")
    ap.add_argument("--refused", action="append", default=[], help="receiver whose certificate must be refused")
    ap.add_argument("--reconnect-gate", type=float, default=40.0, help="seconds after the block lifts")
    a = ap.parse_args(argv)
    W = a.work
    rx = [line.split() for line in open(os.path.join(W, "receivers.txt"))]
    t0 = verify.jl(os.path.join(W, "phone.jsonl"))[0]["t0"]
    blocked = {b.split(":")[0]: (float(b.split(":")[1]), float(b.split(":")[2])) for b in a.blocked}
    status = json.load(open(os.path.join(W, "status.json"))) if os.path.exists(os.path.join(W, "status.json")) else {}
    by_name = {d["name"]: d for d in status.get("destinations", [])}
    checks: list[Any] = []
    report: dict[str, object] = {"receivers": {}}
    for name, _port, _key in rx:
        files = sessions(W, name)
        codes = [verify.read_codes(f) for f in files]
        frames = sum(len([c for c in cs if c != verify.HOLD]) for cs in codes)
        info: dict[str, object] = {"sessions": len(files), "footage_frames": frames}
        for i, cs in enumerate(codes):
            c = verify.check_order(cs)
            c.name = f"{name} session {i}: {c.name}"
            checks.append(c)
        d = by_name.get(name, {})
        info["api_status"], info["api_reconnects"] = d.get("status"), d.get("reconnects")
        if name in a.refused:
            err = d.get("last_error") or ""
            checks.append(Check(f"{name}: bad certificate refused (nothing delivered)", not files and frames == 0,
                                f"{len(files)} sessions", "0"))
            checks.append(Check(f"{name}: the API says why", "certificate" in err or "verif" in err or
                                "hostname" in err, err[:120] or "no error", "a TLS error"))
        elif name in blocked:
            b0, dur = blocked[name]
            block, lift = t0 + b0, t0 + b0 + dur
            pubs = publishes(W, name)
            info["publishes_s"] = [round(p - t0, 1) for p in pubs]
            checks.append(Check(f"{name}: was up before the block", any(p < block for p in pubs),
                                info["publishes_s"], f"a publish before {b0:.0f} s"))
            back = next((p - lift for p in pubs if p >= block), None)
            info["reconnected_after_lift_s"] = round(back, 1) if back is not None else None
            # the receiver log has whole seconds: a publish in the second of the lift counts as 0
            checks.append(Check(f"{name}: reconnected by itself after the block lifted",
                                back is not None and -1 <= back <= a.reconnect_gate,
                                f"{back:.1f} s" if back is not None else "never", f"<= {a.reconnect_gate:.0f} s"))
            checks.append(Check(f"{name}: reconnects counted in the API", (d.get("reconnects") or 0) >= 1,
                                d.get("reconnects"), ">= 1"))
        else:
            pubs = publishes(W, name)
            checks.append(Check(f"{name}: never dropped (one publish at the receiver)", len(pubs) == 1, len(pubs), "1"))
            checks.append(Check(f"{name}: one recording session", len(files) == 1, len(files), "1"))
            checks.append(Check(f"{name}: no reconnects in the API", (d.get("reconnects") or 0) == 0,
                                d.get("reconnects"), "0"))
        report["receivers"][name] = info  # type: ignore[index]
    leaks = key_leaks(W, [k for _, _, k in rx])
    checks.append(Check("stream keys in logs, events or API answers", not leaks, leaks or "none", "none"))
    for c in checks:
        print(f"{'PASS' if c.passed else 'FAIL'}  {c.name}: {c.value} (gate {c.gate})")
    report["checks"] = [c.__dict__ for c in checks]
    report["verdict"] = "pass" if all(c.passed for c in checks) else "fail"
    with open(os.path.join(W, "fanout_report.json"), "w") as f:
        json.dump(report, f, indent=1, default=str)
    print("verdict:", report["verdict"])
    return 0 if report["verdict"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
