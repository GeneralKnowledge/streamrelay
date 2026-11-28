"""Destination fan-out (M5, ADR 0006): one copy-only forwarder per destination of each active broadcast.

Each forwarder is `ffmpeg -i <playout output on MediaMTX> -c copy -f flv <rtmps ingest>/<key>`, with
TLS peer verification on. A forwarder that exits or stalls is restarted with a growing delay
(1 s doubling to 30 s), so a destination that is down reconnects by itself and never affects
another. Status goes to broadcast_destinations (connecting, up, retrying, stopped) with a
reconnect count and the last error; up and down go to events. The stream key is decrypted
only here, passed to ffmpeg as an argument (no shell), and removed (raw and URL-encoded) from
every line before it is logged or stored.

    streamrelay-fanout
"""
from __future__ import annotations

import logging
import os
import re
import select
import signal
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field

import psycopg
from psycopg.types.json import Jsonb

from . import secrets
from .config import Settings

log = logging.getLogger("streamrelay.fanout")

ACTIVE = ("starting", "live", "holding", "catching_up", "finishing")
STALL_S = 15.0            # no progress for this long: the forwarder is restarted
STEADY_S = 30.0           # up this long: the retry delay starts again from 1 s
BACKOFF_MAX_S = 30.0
SYSTEM_CA = "/etc/ssl/certs/ca-certificates.crt"


@dataclass
class Target:
    broadcast_id: uuid.UUID
    destination_id: uuid.UUID
    ingest_url: str
    stream_key: str
    source: str


def command(t: Target, ca_file: str) -> list[str]:
    return ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning", "-stats", "-stats_period", "1",
            "-rw_timeout", "10000000", "-i", t.source,
            "-c", "copy", "-f", "flv", "-flvflags", "no_duration_filesize",
            "-tls_verify", "1", "-ca_file", ca_file, "-rw_timeout", "10000000",
            f"{t.ingest_url}/{t.stream_key}"]


@dataclass
class Forwarder:
    """Runs one destination's ffmpeg in a loop until stopped."""
    target: Target
    db_url: str
    ca_file: str
    stop_ev: threading.Event = field(default_factory=threading.Event)
    tail: deque[str] = field(default_factory=lambda: deque(maxlen=20))
    reconnects: int = 0
    proc: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        threading.Thread(target=self.run, daemon=True, name=f"fwd-{self.target.destination_id}").start()

    def stop(self) -> None:
        self.stop_ev.set()
        p = self.proc
        if p and p.poll() is None:
            p.terminate()

    def clean(self, line: str) -> str:
        """The key removed, and ffmpeg's object addresses ("[tls @ 0x55...]") dropped."""
        return re.sub(r" @ 0x[0-9a-f]+\]", "]", secrets.redact(line, self.target.stream_key))[:300]

    def record(self, status: str, error: str | None = None, event: str | None = None) -> None:
        t = self.target
        try:
            with psycopg.connect(self.db_url, autocommit=True) as conn, conn.transaction():
                conn.execute("UPDATE broadcast_destinations SET status = %s, reconnects = %s,"
                             " last_error = COALESCE(%s, last_error) WHERE broadcast_id = %s AND destination_id = %s",
                             (status, self.reconnects, error, t.broadcast_id, t.destination_id))
                if event:
                    conn.execute("INSERT INTO events (broadcast_id, kind, detail) VALUES (%s, %s, %s)",
                                 (t.broadcast_id, event, Jsonb({"destination_id": str(t.destination_id),
                                                                "error": error, "reconnects": self.reconnects})))
        except psycopg.Error as e:
            log.warning("destination %s: status not saved: %s", t.destination_id, e)

    def run(self) -> None:
        delay = 1.0
        t = self.target
        while not self.stop_ev.is_set():
            self.record("connecting")
            up_at, error = self.once()
            if self.stop_ev.is_set():
                break
            # the source ends when the broadcast does, or when the playout restarts: reconnect only in
            # the second case (the playout writes its final state as it closes the output)
            # the input side ended (MediaMTX ends its readers with an I/O error when the publisher goes)
            source_side = error is not None and (error == "source ended" or error.startswith("[in#"))
            if up_at is not None and source_side and self.broadcast_over():
                break
            if up_at is not None and time.time() - up_at >= STEADY_S:
                delay = 1.0
            self.reconnects += 1
            log.warning("destination %s down, retry in %.0f s: %s", t.destination_id, delay, error)
            self.record("retrying", error or "forwarder exited", event="destination_down")
            self.stop_ev.wait(delay)
            delay = min(delay * 2, BACKOFF_MAX_S)
        self.record("stopped")

    def broadcast_over(self, wait_s: float = 3.0) -> bool:
        """True once the broadcast has left the active states (checked for up to wait_s)."""
        end = time.time() + wait_s
        while True:
            try:
                with psycopg.connect(self.db_url, autocommit=True) as conn:
                    row = conn.execute("SELECT state, deleted_at IS NOT NULL FROM broadcasts WHERE id = %s",
                                       (self.target.broadcast_id,)).fetchone()
                if row is None or row[1] or row[0] not in ACTIVE:
                    return True
            except psycopg.Error:
                return False
            if time.time() >= end or self.stop_ev.wait(0.5):
                return False

    def once(self) -> tuple[float | None, str | None]:
        """One ffmpeg run. Returns (when it came up, the last error line)."""
        t = self.target
        self.tail.clear()
        self.proc = p = subprocess.Popen(command(t, self.ca_file), stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        assert p.stderr is not None
        fd = p.stderr.fileno()
        buf, up_at, last_progress, last_size = b"", None, time.time(), ""
        while True:
            r, _, _ = select.select([fd], [], [], 1.0)
            if r:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                buf += chunk
                *lines, buf = buf.replace(b"\r", b"\n").split(b"\n")
                for raw in lines:
                    line = self.clean(raw.decode(errors="replace").strip())
                    if not line:
                        continue
                    if line.startswith(("frame=", "size=")):
                        size = line.split("size=")[-1].split()[0] if "size=" in line else line
                        if size != last_size:                    # bytes are moving
                            last_size, last_progress = size, time.time()
                            if up_at is None:
                                up_at = time.time()
                                log.info("destination %s up", t.destination_id)
                                self.record("up", event="destination_up")
                    else:
                        self.tail.append(line)
                        log.info("destination %s: %s", t.destination_id, line)
            if self.stop_ev.is_set():
                p.terminate()
            elif time.time() - last_progress > STALL_S:
                self.tail.append(f"no progress for {STALL_S:.0f} s")
                p.kill()
        rc = p.wait()
        # the first component's line says why ("[tls @ ...] Peer certificate failed verification");
        # ffmpeg's closing lines ("Error opening output files: ...") are generic
        error = next((x for x in self.tail if x.startswith("[")), None) or next(reversed(self.tail), None)
        return up_at, error or (f"ffmpeg exited {rc}" if rc != 0 else "source ended")


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    s = Settings.from_env()
    kek = secrets.load_key(s.key_encryption_key)
    ca = s.fanout_ca_file or SYSTEM_CA
    source_tpl = s.fanout_source_template or s.rtmp_url_template
    fwd: dict[tuple[uuid.UUID, uuid.UUID], Forwarder] = {}
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    if kek is None:            # idle rather than exit, so a Compose restart policy doesn't loop
        log.error("SR_KEY_ENCRYPTION_KEY is not set: destinations are off")
        stopping.wait()
        return 0
    while not stopping.is_set():
        try:
            with psycopg.connect(s.database_url, autocommit=True) as conn:
                rows = conn.execute(
                    "SELECT bd.broadcast_id, d.id, d.ingest_url, d.stream_key_enc, d.stream_key_nonce"
                    " FROM broadcast_destinations bd JOIN destinations d ON d.id = bd.destination_id"
                    " JOIN broadcasts b ON b.id = bd.broadcast_id"
                    " JOIN playout_checkpoints p ON p.broadcast_id = b.id"      # the playout is publishing
                    " WHERE bd.enabled AND b.deleted_at IS NULL AND b.state = ANY(%s)",
                    (list(ACTIVE),)).fetchall()
        except psycopg.Error as e:
            log.warning("database: %s", e)
            stopping.wait(2)
            continue
        wanted = set()
        for bid, did, url, enc, nonce in rows:
            k = (bid, did)
            wanted.add(k)
            if k in fwd:
                continue
            try:
                key = secrets.open_(kek, did, enc, nonce)
            except Exception:                                  # wrong server key or a damaged row
                log.error("destination %s: stream key does not decrypt", did)
                continue
            f = Forwarder(Target(bid, did, url, key, source_tpl.format(broadcast_id=bid)), s.database_url, ca)
            fwd[k] = f
            log.info("destination %s of broadcast %s: starting", did, bid)
            f.start()
        for k, f in list(fwd.items()):
            if k not in wanted:
                f.stop()
                del fwd[k]
        stopping.wait(1)
    for f in fwd.values():
        f.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
