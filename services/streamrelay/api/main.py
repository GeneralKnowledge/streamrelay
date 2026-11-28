"""Upload API, protocol v1.

Endpoints: pair, create broadcast, PUT init, PUT segment, epoch end, finish,
status, heartbeat. Auth: a bearer device token looked up by hash in `devices`
(issued by pairing; SR_STATIC_TOKEN can still provision one test device).
Every broadcast-scoped request checks ownership; another account's broadcast
is a 404, a deleted one a 410. Media is probed before it is accepted, uploads
are rate-limited per device and refused with 507 when storage is full.
"""

import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

from .. import backlog, db, pairing, secrets, validate
from ..config import Settings
from ..ids import uuid7
from ..limits import RateLimiter, StorageGuard
from ..store import Rejected, SegmentMeta, Store

log = logging.getLogger("streamrelay.api")
MISSING_CAP = 500
CONTROL_BODY_LIMIT = 64 * 1024     # JSON bodies; media uploads have their own limit (max_segment_bytes)


class ControlBodyLimit:
    """Caps the bytes of every request body except init and segment uploads before
    FastAPI reads or parses it (Content-Length or chunked), answering 413. Runs
    before any route, so an unauthenticated pairing request can't make the API
    buffer a large body."""

    def __init__(self, app: Any, limit: int = CONTROL_BODY_LIMIT):
        self.app, self.limit = app, limit

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if scope["type"] != "http" or "/segments/" in path or "/inits/" in path:
            await self.app(scope, receive, send)
            return
        for k, v in scope.get("headers", []):
            if k == b"content-length" and v.isdigit() and int(v) > self.limit:
                await self._too_large(send)
                return
        seen, refused = 0, False

        async def limited() -> Any:
            nonlocal seen, refused
            if refused:
                return {"type": "http.disconnect"}
            msg = await receive()
            if msg["type"] == "http.request":
                seen += len(msg.get("body", b""))
                if seen > self.limit:
                    # answer now and tell the app the client went away; whatever it sends after is dropped
                    refused = True
                    await self._too_large(send)
                    return {"type": "http.disconnect"}
            return msg

        async def guarded_send(msg: Any) -> None:
            if not refused:
                await send(msg)

        try:
            await self.app(scope, limited, guarded_send)
        except Exception:
            if not refused:
                raise

    async def _too_large(self, send: Any) -> None:
        body = json.dumps({"error": f"request body over {self.limit} bytes"}).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


class CatchUp(BaseModel):
    mode: Literal["catch_up", "hold", "skip_to_live"] = "catch_up"
    max_speed: float = Field(1.25, ge=1.0, le=1.5)
    max_delay_s: int | None = Field(None, gt=0)


class CreateBroadcast(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    destination_ids: list[uuid.UUID] = []
    catch_up: CatchUp = CatchUp()
    client_broadcast_ref: uuid.UUID


class NewDestination(BaseModel):
    kind: Literal["twitch", "youtube", "rtmp"]
    name: str = Field(min_length=1, max_length=100)
    ingest_url: str = Field(min_length=10, max_length=500)
    stream_key: str = Field(min_length=1, max_length=500)


def check_ingest_url(url: str) -> str:
    """rtmps:// only (ADR 0006), with a host, and no credentials, query or fragment in it."""
    from urllib.parse import urlsplit
    u = urlsplit(url)
    if u.scheme != "rtmps":
        raise Rejected(422, "ingest_url must start with rtmps:// (stream keys travel encrypted only)")
    if not u.hostname or u.username or u.password or u.query or u.fragment:
        raise Rejected(422, "ingest_url needs a host and no credentials, query or fragment")
    return url.rstrip("/")


class EpochEnd(BaseModel):
    last_sequence: int = Field(ge=-1)
    reason: Literal["interrupted", "app_restart", "camera_lost", "stopped"]


class Finish(BaseModel):
    last_epoch: int = Field(ge=0)


class Pair(BaseModel):
    code: str = Field(min_length=4, max_length=32)
    name: str = Field(min_length=1, max_length=100)
    platform: Literal["ios", "android", "test"]


class Heartbeat(BaseModel):
    epoch: int | None = None
    captured_through: int | None = None
    queue_depth: int | None = None
    queue_bytes: int | None = None
    battery: float | None = None
    thermal: str | None = Field(None, max_length=20)
    free_bytes: int | None = None
    network: str | None = Field(None, max_length=20)


def create_app(settings: Settings) -> FastAPI:
    store = Store(settings.store_dir)
    rate = RateLimiter(settings.segment_puts_per_second)
    pair_rate = RateLimiter(settings.pairing_attempts_per_minute / 60, burst=settings.pairing_attempts_per_minute)
    PAIR_KEY = uuid.UUID(int=0)
    storage = StorageGuard(store.root, settings.storage_max_bytes, settings.storage_free_min_bytes)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Migrations and the startup scan finish before the server accepts any request.
        with psycopg.connect(settings.database_url, autocommit=True) as conn:
            applied = db.migrate(conn)
            if applied:
                log.info("migrations applied: %s", applied)
            if settings.static_token:
                db.ensure_static_device(conn, settings.static_token)
            log.info("startup scan: %s", store.scan(conn))
        # autocommit: each `conn.transaction()` block commits when it ends, before the handler answers.
        # Without it the first statement opened an implicit transaction, the blocks became savepoints,
        # and the commit waited for the pool to take the connection back, which can be after the
        # response: an ack (or an epoch end) the very next request could not yet see.
        pool = AsyncConnectionPool(settings.database_url, min_size=2, max_size=10, open=False,
                                   kwargs={"autocommit": True})
        await pool.open()
        app.state.pool = pool
        yield
        await pool.close()

    app = FastAPI(title="StreamRelay upload API", version="1", lifespan=lifespan)
    app.add_middleware(ControlBodyLimit)
    app.state.store = store

    @app.exception_handler(Rejected)
    async def rejected(_: Request, exc: Rejected) -> JSONResponse:
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        return JSONResponse({"error": exc.reason}, status_code=exc.status, headers=headers)

    async def conn_dep(request: Request):
        async with request.app.state.pool.connection() as conn:
            yield conn

    Conn = Annotated[psycopg.AsyncConnection, Depends(conn_dep)]

    async def device(conn: Conn, authorization: Annotated[str | None, Header()] = None) -> tuple[uuid.UUID, uuid.UUID]:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "missing bearer token")
        cur = await conn.execute(
            "SELECT id, owner_id FROM devices WHERE token_hash = %s AND revoked_at IS NULL",
            (db.token_hash(authorization[7:]),))
        row = await cur.fetchone()
        if row is None:
            raise HTTPException(401, "unknown or revoked token")
        return row[0], row[1]

    Device = Annotated[tuple[uuid.UUID, uuid.UUID], Depends(device)]

    async def owned(conn: psycopg.AsyncConnection, dev: tuple[uuid.UUID, uuid.UUID], bid: uuid.UUID) -> None:
        cur = await conn.execute("SELECT deleted_at FROM broadcasts WHERE id = %s AND owner_id = %s", (bid, dev[1]))
        row = await cur.fetchone()
        if row is None:
            raise HTTPException(404, "broadcast not found")
        if row[0] is not None:
            raise HTTPException(410, "broadcast deleted")

    @app.get("/v1/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/devices/pair", status_code=201)
    async def pair(body: Pair, conn: Conn) -> dict[str, Any]:
        pair_rate.take(PAIR_KEY)
        token = pairing.new_token()
        dev_id = uuid.uuid4()
        async with conn.transaction():
            cur = await conn.execute(
                "UPDATE pairing_codes SET used_at = now() WHERE code_hash = %s AND used_at IS NULL AND expires_at > now()"
                " RETURNING owner_id", (pairing.code_hash(body.code),))
            row = await cur.fetchone()
            if row is None:
                raise Rejected(403, "pairing code unknown, used or expired")
            await conn.execute("INSERT INTO devices (id, owner_id, name, platform, token_hash) VALUES (%s, %s, %s, %s, %s)",
                               (dev_id, row[0], body.name, body.platform, db.token_hash(token)))
        log.info("device %s paired", dev_id)
        return {"device_id": str(dev_id), "token": token}

    kek = secrets.load_key(settings.key_encryption_key)

    def dest_json(r: tuple) -> dict[str, Any]:
        return {"id": str(r[0]), "kind": r[1], "name": r[2], "ingest_url": r[3], "created_at": r[4].isoformat()}

    @app.post("/v1/destinations", status_code=201)
    async def add_destination(body: NewDestination, conn: Conn, dev: Device) -> dict[str, Any]:
        if kek is None:
            raise Rejected(503, "destinations need SR_KEY_ENCRYPTION_KEY on the server")
        url = check_ingest_url(body.ingest_url)
        did = uuid7()
        enc, nonce = secrets.seal(kek, did, body.stream_key)
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"dest:{dev[1]}",))
            cur = await conn.execute("SELECT count(*) FROM destinations WHERE owner_id = %s", (dev[1],))
            if (await cur.fetchone() or [0])[0] >= settings.max_destinations:
                raise Rejected(429, f"at most {settings.max_destinations} destinations per account")
            cur = await conn.execute(
                "INSERT INTO destinations (id, owner_id, kind, name, ingest_url, stream_key_enc, stream_key_nonce)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id, kind, name, ingest_url, created_at",
                (did, dev[1], body.kind, body.name, url, enc, nonce))
            row = await cur.fetchone()
        assert row is not None
        log.info("destination %s added (%s)", did, body.kind)
        return dest_json(row)

    @app.get("/v1/destinations")
    async def list_destinations(conn: Conn, dev: Device) -> dict[str, Any]:
        cur = await conn.execute("SELECT id, kind, name, ingest_url, created_at FROM destinations"
                                 " WHERE owner_id = %s ORDER BY created_at", (dev[1],))
        return {"destinations": [dest_json(r) for r in await cur.fetchall()]}

    @app.delete("/v1/destinations/{did}", status_code=204)
    async def delete_destination(did: uuid.UUID, conn: Conn, dev: Device) -> Response:
        async with conn.transaction():
            cur = await conn.execute(
                "SELECT count(*) FROM broadcast_destinations bd JOIN broadcasts b ON b.id = bd.broadcast_id"
                " WHERE bd.destination_id = %s AND bd.owner_id = %s AND b.state NOT IN ('finished', 'failed')"
                " AND b.deleted_at IS NULL", (did, dev[1]))
            if (await cur.fetchone() or [0])[0]:
                raise Rejected(409, "destination is in use by an active broadcast")
            await conn.execute("DELETE FROM broadcast_destinations WHERE destination_id = %s AND owner_id = %s",
                               (did, dev[1]))
            cur = await conn.execute("DELETE FROM destinations WHERE id = %s AND owner_id = %s RETURNING id",
                                     (did, dev[1]))
            if await cur.fetchone() is None:
                raise HTTPException(404, "destination not found")
        return Response(status_code=204)

    @app.post("/v1/broadcasts", status_code=201)
    async def create(body: CreateBroadcast, conn: Conn, dev: Device, response: Response) -> dict[str, Any]:
        bid = uuid7()
        dest_ids = list(dict.fromkeys(body.destination_ids))
        if dest_ids:
            cur = await conn.execute("SELECT id FROM destinations WHERE owner_id = %s AND id = ANY(%s)",
                                     (dev[1], dest_ids))
            known = {r[0] for r in await cur.fetchall()}
            if unknown := [str(d) for d in dest_ids if d not in known]:
                raise Rejected(422, f"unknown destinations: {unknown}")
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"create:{dev[1]}",))
            cur = await conn.execute("SELECT 1 FROM broadcasts WHERE device_id = %s AND client_ref = %s",
                                     (dev[0], body.client_broadcast_ref))
            if await cur.fetchone() is None:
                cur = await conn.execute(
                    "SELECT count(*) FROM broadcasts WHERE owner_id = %s AND deleted_at IS NULL"
                    " AND state NOT IN ('finished', 'failed')", (dev[1],))
                active = (await cur.fetchone() or [0])[0]
                if active >= settings.max_active_broadcasts:
                    raise Rejected(429, f"{active} broadcasts already active (limit {settings.max_active_broadcasts})",
                                   retry_after=60)
            cur = await conn.execute(
                "INSERT INTO broadcasts (id, owner_id, device_id, client_ref, title, catch_up_mode,"
                " hold_max_delay_s, catch_up_max_speed, buffer_target_ms)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (device_id, client_ref) DO NOTHING RETURNING id",
                (bid, dev[1], dev[0], body.client_broadcast_ref, body.title, body.catch_up.mode,
                 body.catch_up.max_delay_s if body.catch_up.mode == "hold" else None,
                 body.catch_up.max_speed, settings.playout_delay_target_ms))
            if await cur.fetchone() is None:
                cur = await conn.execute("SELECT id FROM broadcasts WHERE device_id = %s AND client_ref = %s",
                                         (dev[0], body.client_broadcast_ref))
                row = await cur.fetchone()
                assert row is not None
                bid = row[0]
                response.status_code = 200
            else:
                await conn.execute("INSERT INTO events (broadcast_id, kind, detail) VALUES (%s, 'created', '{}')",
                                   (bid,))
                for d in dest_ids:
                    await conn.execute("INSERT INTO broadcast_destinations (broadcast_id, destination_id, owner_id)"
                                       " VALUES (%s, %s, %s)", (bid, d, dev[1]))
        return {"broadcast_id": str(bid), "playout_delay_target_ms": settings.playout_delay_target_ms,
                "max_segment_bytes": settings.max_segment_bytes}

    def content_length(request: Request) -> int | None:
        v = request.headers.get("content-length")
        if v is None:
            return None
        n = int(v)
        if n > settings.max_segment_bytes:
            raise Rejected(422, f"body over max_segment_bytes ({settings.max_segment_bytes})")
        return n

    def sha_header(value: str | None) -> bytes:
        try:
            if value is None or len(value) != 64:
                raise ValueError
            return bytes.fromhex(value)
        except ValueError:
            raise Rejected(422, "X-SR-SHA256 must be 64 hex characters") from None

    @app.put("/v1/broadcasts/{bid}/inits/{init_id}")
    async def put_init(bid: uuid.UUID, init_id: int, request: Request, conn: Conn, dev: Device,
                       x_sr_sha256: Annotated[str | None, Header()] = None) -> Response:
        await owned(conn, dev, bid)
        if init_id < 0:
            raise Rejected(422, "init_id must be >= 0")
        want = sha_header(x_sr_sha256)
        # a replay of a stored init is answered without reading the body, even when storage is full
        cur = await conn.execute("SELECT sha256 FROM inits WHERE broadcast_id = %s AND init_id = %s", (bid, init_id))
        row = await cur.fetchone()
        if row is not None and bytes(row[0]) == want:
            return Response(status_code=200)
        n = content_length(request)
        held = await storage.admit(conn, n if n is not None else settings.max_segment_bytes)
        try:
            rec = await store.receive(request.stream(), settings.max_segment_bytes, n)
            if rec.sha256 != want:
                store.discard(rec)
                raise Rejected(422, "checksum mismatch")
            codec, width, height = "unprobed", None, None
            if settings.validate_media:
                try:
                    p = await validate.check_init(rec.path, settings.ffprobe)
                except Rejected:
                    store.discard(rec)
                    raise
                codec, width, height = p.codec, p.width, p.height
            status = await store.put_init(conn, bid, init_id, rec, codec, width, height)
            if status == 201:
                storage.stored(rec.size)
        finally:
            storage.release(held)
        return Response(status_code=status)

    @app.put("/v1/broadcasts/{bid}/segments/{epoch}/{sequence}")
    async def put_segment(
        bid: uuid.UUID, epoch: int, sequence: int, request: Request, conn: Conn, dev: Device,
        x_sr_sha256: Annotated[str | None, Header()] = None,
        x_sr_init: Annotated[int | None, Header()] = None,
        x_sr_start_us: Annotated[int | None, Header()] = None,
        x_sr_duration_us: Annotated[int | None, Header()] = None,
        x_sr_flags: Annotated[str | None, Header()] = None,
    ) -> Response:
        await owned(conn, dev, bid)
        if epoch < 0 or sequence < 0:
            raise Rejected(422, "epoch and sequence must be >= 0")
        if x_sr_init is None or x_sr_start_us is None or x_sr_duration_us is None:
            raise Rejected(422, "X-SR-Init, X-SR-Start-Us and X-SR-Duration-Us are required")
        final = "final" in (x_sr_flags or "").split(",")
        if x_sr_start_us < 0:
            raise Rejected(422, "start_us must be >= 0")
        if final and x_sr_duration_us <= 0 or not final and not 500_000 <= x_sr_duration_us <= 4_000_000:
            raise Rejected(422, "duration_us out of range (0.5-4 s, or > 0 for the final segment)")
        want = sha_header(x_sr_sha256)
        rate.take(dev[0])
        # a replay of a stored segment is answered without reading the body or probing it
        cur = await conn.execute("SELECT sha256 FROM segments WHERE broadcast_id = %s AND epoch = %s AND sequence = %s",
                                 (bid, epoch, sequence))
        row = await cur.fetchone()
        if row is not None and bytes(row[0]) == want:
            return Response(status_code=200)
        n = content_length(request)
        held = await storage.admit(conn, n if n is not None else settings.max_segment_bytes)
        try:
            rec = await store.receive(request.stream(), settings.max_segment_bytes, n)
            if rec.sha256 != want:
                store.discard(rec)
                raise Rejected(422, "checksum mismatch")
            if settings.validate_media and row is None:
                cur = await conn.execute("SELECT storage_key FROM inits WHERE broadcast_id = %s AND init_id = %s",
                                         (bid, x_sr_init))
                init = await cur.fetchone()
                if init is None:
                    store.discard(rec)
                    raise Rejected(412, f"init segment {x_sr_init} not uploaded yet")
                try:
                    await validate.check_segment(store.path(init[0]), rec.path, x_sr_duration_us, final,
                                                 os.path.dirname(rec.path), settings.ffprobe)
                except Rejected:
                    store.discard(rec)
                    raise
            cur = await conn.execute("SELECT state = 'finished' FROM broadcasts WHERE id = %s", (bid,))
            late = bool((await cur.fetchone() or [False])[0])
            meta = SegmentMeta(bid, epoch, sequence, x_sr_init, x_sr_start_us, x_sr_duration_us, final)
            status = await store.put_segment(conn, meta, rec, late_for_live=late)
            if status == 201:
                storage.stored(rec.size)
        finally:
            storage.release(held)
        return Response(status_code=status)

    @app.post("/v1/broadcasts/{bid}/epochs/{epoch}/end")
    async def end_epoch(bid: uuid.UUID, epoch: int, body: EpochEnd, conn: Conn, dev: Device) -> dict[str, Any]:
        await owned(conn, dev, bid)
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"epoch:{bid}:{epoch}",))
            await conn.execute("INSERT INTO epochs (broadcast_id, epoch) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                               (bid, epoch))
            cur = await conn.execute("SELECT last_sequence FROM epochs WHERE broadcast_id = %s AND epoch = %s",
                                     (bid, epoch))
            row = await cur.fetchone()
            assert row is not None
            if row[0] is not None:
                if row[0] != body.last_sequence:
                    raise Rejected(409, f"epoch already ended at {row[0]}")
                return {"epoch": epoch, "last_sequence": row[0]}
            cur = await conn.execute("SELECT max(sequence) FROM segments WHERE broadcast_id = %s AND epoch = %s",
                                     (bid, epoch))
            top = (await cur.fetchone() or [None])[0]
            if top is not None and top > body.last_sequence:
                raise Rejected(409, f"sequence {top} is already stored, after last_sequence {body.last_sequence}")
            await conn.execute("UPDATE epochs SET last_sequence = %s, end_reason = %s"
                               " WHERE broadcast_id = %s AND epoch = %s", (body.last_sequence, body.reason, bid, epoch))
            await conn.execute("INSERT INTO events (broadcast_id, kind, detail) VALUES (%s, 'epoch_end', %s)",
                               (bid, Jsonb({"epoch": epoch, **body.model_dump()})))
        return {"epoch": epoch, "last_sequence": body.last_sequence}

    @app.post("/v1/broadcasts/{bid}/finish")
    async def finish(bid: uuid.UUID, body: Finish, conn: Conn, dev: Device) -> dict[str, Any]:
        await owned(conn, dev, bid)
        async with conn.transaction():
            cur = await conn.execute(
                "SELECT g FROM generate_series(0, %s) g LEFT JOIN epochs e ON e.broadcast_id = %s AND e.epoch = g"
                " WHERE e.last_sequence IS NULL ORDER BY g", (body.last_epoch, bid))
            open_ = [r[0] for r in await cur.fetchall()]
            if open_:
                raise Rejected(409, f"epochs without an end call: {open_}")
            cur = await conn.execute("SELECT max(epoch) FROM epochs WHERE broadcast_id = %s", (bid,))
            top = (await cur.fetchone() or [None])[0]
            if top is not None and top > body.last_epoch:
                raise Rejected(409, f"epoch {top} exists, after last_epoch {body.last_epoch}")
            cur = await conn.execute(
                "UPDATE broadcasts SET finish_requested_at = now(),"
                " state = CASE WHEN state IN ('finished', 'failed') THEN state ELSE 'finishing' END"
                " WHERE id = %s AND finish_requested_at IS NULL RETURNING id", (bid,))
            if await cur.fetchone() is not None:
                await conn.execute("INSERT INTO events (broadcast_id, kind, detail) VALUES (%s, 'finish', %s)",
                                   (bid, Jsonb(body.model_dump())))
        return {"state": "finishing"}

    @app.post("/v1/broadcasts/{bid}/heartbeat", status_code=204)
    async def heartbeat(bid: uuid.UUID, body: Heartbeat, conn: Conn, dev: Device) -> Response:
        await owned(conn, dev, bid)
        await conn.execute(
            "INSERT INTO device_heartbeats (broadcast_id, at, body) VALUES (%s, now(), %s)"
            " ON CONFLICT (broadcast_id) DO UPDATE SET at = now(), body = EXCLUDED.body",
            (bid, Jsonb(body.model_dump(exclude_none=True))))
        await conn.execute("UPDATE devices SET last_seen_at = now() WHERE id = %s", (dev[0],))
        return Response(status_code=204)

    @app.get("/v1/broadcasts/{bid}/status")
    async def status(bid: uuid.UUID, conn: Conn, dev: Device) -> dict[str, Any]:
        await owned(conn, dev, bid)
        cur = await conn.execute("SELECT state FROM broadcasts WHERE id = %s", (bid,))
        state = (await cur.fetchone() or ["starting"])[0]
        cur = await conn.execute("SELECT epoch, last_sequence FROM epochs WHERE broadcast_id = %s ORDER BY epoch",
                                 (bid,))
        epochs_ = await cur.fetchall()
        out = []
        for ep, last in epochs_:
            cur = await conn.execute("SELECT sequence FROM segments WHERE broadcast_id = %s AND epoch = %s"
                                     " ORDER BY sequence", (bid, ep))
            seqs = [r[0] for r in await cur.fetchall()]
            through = -1
            for s in seqs:
                if s != through + 1:
                    break
                through = s
            top = last if last is not None else (seqs[-1] if seqs else -1)
            have = set(seqs)
            missing = [s for s in range(through + 1, top + 1) if s not in have]
            item: dict[str, Any] = {"epoch": ep, "received_through": through, "missing": missing[:MISSING_CAP],
                                    "ended": last is not None}
            if len(missing) > MISSING_CAP:
                item["missing_truncated"] = True
            out.append(item)
        cur = await conn.execute("SELECT init_id FROM inits WHERE broadcast_id = %s ORDER BY init_id", (bid,))
        inits = [r[0] for r in await cur.fetchall()]
        cur = await conn.execute("SELECT position_us, speed, behind_live_ms FROM playout_checkpoints WHERE broadcast_id = %s",
                                 (bid,))
        p = await cur.fetchone()
        cur = await conn.execute("SELECT catch_up_mode, catch_up_max_speed, hold_max_delay_s, buffer_target_ms"
                                 " FROM broadcasts WHERE id = %s", (bid,))
        mode, max_speed, max_delay, buffer_ms = await cur.fetchone() or ("catch_up", 1.25, None, 8000)
        playout = None
        if p:
            # what the phone shows: Live / Holding / Catching up, and how far behind live
            target_s = buffer_ms / 1000 if mode == "catch_up" else (max_delay if mode == "hold" else None)
            behind_s = (p[2] or 0) / 1000
            eta = (backlog.playback_s(behind_s - target_s, float(max_speed))
                   if target_s is not None and behind_s > target_s else None)
            playout = {"position_us": p[0], "behind_live_ms": p[2], "speed": float(p[1]), "mode": mode,
                       "catch_up_eta_s": round(eta) if eta is not None else None}
        cur = await conn.execute(
            "SELECT d.id, d.name, d.kind, bd.enabled, bd.status, bd.reconnects, bd.last_error"
            " FROM broadcast_destinations bd JOIN destinations d ON d.id = bd.destination_id"
            " WHERE bd.broadcast_id = %s ORDER BY d.created_at", (bid,))
        dests = [{"id": str(r[0]), "name": r[1], "kind": r[2], "enabled": r[3], "status": r[4], "reconnects": r[5],
                  "last_error": r[6]} for r in await cur.fetchall()]
        return {"state": state, "epochs": out, "inits": inits, "playout": playout,
                "playout_delay_ms": p[2] if p else None, "destinations": dests}

    return app


def run() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    import os

    uvicorn.run(create_app(Settings.from_env()), host=os.environ.get("SR_HOST", "0.0.0.0"),
                port=int(os.environ.get("SR_PORT", "8080")), log_level="info")
