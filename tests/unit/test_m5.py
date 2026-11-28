"""M5 destinations: encrypted stream keys, the rtmps rule, attaching to a broadcast, the forwarder command."""
from __future__ import annotations

import base64
import dataclasses
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

from streamrelay import fanout, secrets
from streamrelay.api.main import create_app
from streamrelay.config import Settings

KEK = base64.b64encode(bytes(range(32))).decode()
KEY = "live_123456789_AbC/dEf+gh"


@pytest.fixture
def dclient(settings: Settings) -> Iterator[TestClient]:
    from conftest import TOKEN  # pytest puts this test's folder on sys.path
    s = dataclasses.replace(settings, key_encryption_key=KEK)
    with TestClient(create_app(s), headers={"Authorization": f"Bearer {TOKEN}"}) as c:
        yield c


def add(c: TestClient, url: str = "rtmps://live.example.com/app", key: str = KEY, kind: str = "twitch"):
    return c.post("/v1/destinations", json={"kind": kind, "name": "Test", "ingest_url": url, "stream_key": key})


def test_seal_and_open():
    k, did = bytes(range(32)), uuid.uuid4()
    enc, nonce = secrets.seal(k, did, KEY)
    assert KEY.encode() not in enc
    assert secrets.open_(k, did, enc, nonce) == KEY
    with pytest.raises(InvalidTag):                      # copied onto another destination's row
        secrets.open_(k, uuid.uuid4(), enc, nonce)


def test_redact_raw_and_url_encoded():
    line = f"Error opening rtmps://x/app/{KEY} (also rtmps://x/app/{KEY.replace('/', '%2F').replace('+', '%2B')})"
    out = secrets.redact(line, KEY)
    assert "live_123" not in out and out.count("***") == 2


def test_server_without_kek_refuses(client: TestClient):
    assert add(client).status_code == 503


def test_rtmps_only(dclient: TestClient):
    assert add(dclient, "rtmp://live.example.com/app").status_code == 422
    assert add(dclient, "rtmps://user:pw@live.example.com/app").status_code == 422
    assert add(dclient, "rtmps://live.example.com/app?key=1").status_code == 422


def test_key_stored_encrypted_and_never_returned(dclient: TestClient, settings: Settings):
    r = add(dclient)
    assert r.status_code == 201 and KEY not in r.text and "stream_key" not in r.json()
    listed = dclient.get("/v1/destinations")
    assert KEY not in listed.text and len(listed.json()["destinations"]) == 1
    with psycopg.connect(settings.database_url) as db:
        enc = db.execute("SELECT stream_key_enc FROM destinations").fetchone()[0]
    assert KEY.encode() not in bytes(enc)


def test_broadcast_with_destinations(dclient: TestClient):
    did = add(dclient).json()["id"]
    bad = dclient.post("/v1/broadcasts", json={"title": "t", "client_broadcast_ref": str(uuid.uuid4()),
                                               "destination_ids": [str(uuid.uuid4())]})
    assert bad.status_code == 422
    r = dclient.post("/v1/broadcasts", json={"title": "t", "client_broadcast_ref": str(uuid.uuid4()),
                                             "destination_ids": [did, did]})
    assert r.status_code == 201, r.text
    bid = r.json()["broadcast_id"]
    st = dclient.get(f"/v1/broadcasts/{bid}/status").json()
    assert [(d["id"], d["status"], d["reconnects"]) for d in st["destinations"]] == [(did, "idle", 0)]
    assert dclient.delete(f"/v1/destinations/{did}").status_code == 409        # in use by an active broadcast


def test_delete_unused(dclient: TestClient):
    did = add(dclient).json()["id"]
    assert dclient.delete(f"/v1/destinations/{did}").status_code == 204
    assert dclient.delete(f"/v1/destinations/{did}").status_code == 404


def test_forwarder_command_verifies_tls_and_keeps_the_key_last():
    t = fanout.Target(uuid.uuid4(), uuid.uuid4(), "rtmps://live.example.com/app", KEY, "rtmp://127.0.0.1/live/x")
    cmd = fanout.command(t, "/ca.pem")
    assert cmd[cmd.index("-tls_verify") + 1] == "1" and cmd[cmd.index("-ca_file") + 1] == "/ca.pem"
    assert [i for i, x in enumerate(cmd) if KEY in x] == [len(cmd) - 1]
    assert "-c" in cmd and cmd[cmd.index("-c") + 1] == "copy"                 # nothing is encoded twice
