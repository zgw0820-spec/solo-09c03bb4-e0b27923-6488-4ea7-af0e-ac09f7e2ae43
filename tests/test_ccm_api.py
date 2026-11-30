"""HTTP-level tests for the CCM drill endpoints.

The drill snapshots the live switch on start (current binding + remaining
retention of old pairs) and then advances on its own virtual clock; ordinary
frame injection must remain untouched.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import main
from app.engine import Switch
from tests.helpers import access_frame, downlink_frame


@pytest.fixture()
def client(monkeypatch):
    fresh = Switch(["P1", "P2", "P3", "P4"], default_retention=30.0)
    monkeypatch.setattr(main, "engine", fresh)
    monkeypatch.setattr(main, "ccm_drill", None)
    with TestClient(main.app) as c:
        yield c


def start(client, port="P1", svid=100, cvid=10):
    return client.post("/api/ccm/start",
                       json={"port": port, "svid": svid, "cvid": cvid})


def test_ccm_status_before_start(client):
    assert client.get("/api/ccm").json() == {"running": False}
    r = client.post("/api/ccm/advance", json={"ms": 1000})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "ccm_not_started"


def test_start_requires_known_and_bound_port(client):
    r = start(client, port="P9")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "unknown_port"
    r = start(client, port="P1")
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "port_unbound"


def test_start_snapshots_current_binding_and_remaining_retention(client):
    client.post("/api/bind", json={"port": "P1", "svid": 100, "cvid": 10})
    client.post("/api/bind", json={"port": "P1", "svid": 300, "cvid": 30,
                                   "retention_seconds": 10})
    body = start(client, port="P1", svid=100, cvid=10).json()
    drill = body["drill"]
    assert drill["access_pair"] == {"svid": 300, "cvid": 30}
    assert drill["uplink_pair"] == {"svid": 100, "cvid": 10}
    assert len(drill["retained"]) == 1
    ret = drill["retained"][0]
    assert (ret["svid"], ret["cvid"]) == (100, 10)
    # 10 s window observed a moment ago; snapshot keeps only the remainder.
    assert 8_000 <= ret["remaining_ms"] <= 10_000
    assert client.get("/api/ccm").json()["now_ms"] == 0


def test_advance_and_link_endpoints_drive_the_drill(client):
    client.post("/api/bind", json={"port": "P1", "svid": 100, "cvid": 10})
    start(client)
    client.post("/api/ccm/advance", json={"ms": 3000})
    r = client.post("/api/ccm/link", json={"direction": "downlink", "up": False})
    assert r.status_code == 200 and r.json()["drill"]["links"]["downlink"] is False
    # Last valid CCM reached the access end at 3000 -> local loss at 6500.
    r = client.post("/api/ccm/advance", json={"ms": 5500})
    drill = r.json()["drill"]
    assert drill["now_ms"] == 8500
    assert drill["ends"]["access"]["local_loss"] is True
    assert drill["ends"]["uplink"]["local_loss"] is False
    alarms = [(a["at_ms"], a["end"], a["alarm"], a["value"]) for a in drill["alarms"]]
    assert (6500, "access", "local_loss", True) in alarms
    assert (7000, "uplink", "remote_rdi", True) in alarms
    client.post("/api/ccm/link", json={"direction": "downlink", "up": True})
    drill = client.post("/api/ccm/advance", json={"ms": 1000}).json()["drill"]
    assert drill["ends"]["access"]["local_loss"] is False


def test_ccm_events_endpoint(client):
    client.post("/api/bind", json={"port": "P1", "svid": 100, "cvid": 10})
    start(client)
    client.post("/api/ccm/advance", json={"ms": 3000})
    events = client.get("/api/ccm/events?limit=50").json()["events"]
    kinds = [e["kind"] for e in events]
    assert kinds.count("ccm_tx") >= 6
    assert kinds.count("ccm_rx") >= 6


def test_ccm_start_does_not_touch_forwarding_engine(client):
    client.post("/api/bind", json={"port": "P1", "svid": 100, "cvid": 10})
    before = client.get("/api/events?limit=200").json()["events"]
    start(client)
    client.post("/api/ccm/link", json={"direction": "uplink", "up": False})
    client.post("/api/ccm/advance", json={"ms": 20_000})
    after = client.get("/api/events?limit=200").json()["events"]
    assert after == before, "CCM drill must use its own event log"
    d = client.post("/api/forward",
                    json={"ingress": "P1", "frame": access_frame(10)}).json()
    assert d["ok"] is True
    assert d["decision"]["output_tags"]["outer"]["vid"] == 100


def test_stop_and_reset_clear_the_drill(client):
    client.post("/api/bind", json={"port": "P1", "svid": 100, "cvid": 10})
    start(client)
    assert client.post("/api/ccm/stop").json()["running"] is False
    assert client.get("/api/ccm").json() == {"running": False}
    start(client)
    assert client.get("/api/ccm").json()["running"] is True
    client.post("/api/reset")
    assert client.get("/api/ccm").json() == {"running": False}


def test_link_rejects_bad_direction_and_negative_advance(client):
    client.post("/api/bind", json={"port": "P1", "svid": 100, "cvid": 10})
    start(client)
    r = client.post("/api/ccm/link", json={"direction": "sideways", "up": False})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "bad_direction"
    assert client.post("/api/ccm/advance", json={"ms": -5}).status_code == 422


def test_legacy_downlink_forward_still_works_after_ccm_drill(client):
    client.post("/api/bind", json={"port": "P1", "svid": 100, "cvid": 10})
    start(client)
    client.post("/api/ccm/advance", json={"ms": 5000})
    d = client.post("/api/forward",
                    json={"ingress": "uplink",
                          "frame": downlink_frame(100, 10)}).json()
    assert d["decision"]["egress_port"] == "P1"
