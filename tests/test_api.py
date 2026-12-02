from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from app import api
from app.pool import ShortageTracker
from app.storage import LeaseStore


@pytest.fixture
def client(settings, monkeypatch):
    monkeypatch.setattr(api, "SETTINGS", settings)
    store = LeaseStore(settings.data_dir, tuple(settings.segments))
    monkeypatch.setattr(api, "STORE", store)
    monkeypatch.setattr(api, "TRACKER", ShortageTracker(settings, store))
    with TestClient(api.app) as test_client:
        yield test_client


def lease_line(host: str, ip: str, seconds: int = 1000, mac: str = "00:1b:3b:aa:01:01") -> str:
    return f"{int(time.time()) + seconds} {mac} {ip} {host} *\n"


def test_health_and_empty_segments(client):
    assert client.get("/health").json() == {"status": "ok"}
    body = client.get("/segments").json()
    assert body["domain"] == "intranet.local"
    assert {s["segment"] for s in body["segments"]} == {"seg1", "seg2"}
    assert all(s["imported"] is False for s in body["segments"])


def test_import_both_segments_and_read_back(client):
    r1 = client.put(
        "/segments/seg1/leases",
        content=lease_line("bench-1", "10.10.1.21"),
        headers={"Content-Type": "text/plain"},
    )
    assert r1.status_code == 200, r1.text
    summary = r1.json()
    assert summary["accepted_leases"] == 1
    assert summary["active_leases"] == 1
    assert len(summary["source_sha256"]) == 64

    r2 = client.put(
        "/segments/seg2/leases",
        content=lease_line("bench-2", "10.10.2.22", mac="00:1b:3b:bb:02:02"),
    )
    assert r2.status_code == 200

    seg1 = client.get("/segments/seg1/leases").json()
    seg2 = client.get("/segments/seg2/leases").json()
    assert seg1["leases"][0]["hostname"] == "bench-1"
    assert seg2["leases"][0]["ip"] == "10.10.2.22"


def test_invalid_file_rejected_and_previous_snapshot_kept(client):
    good = lease_line("bench-1", "10.10.1.21")
    assert client.put("/segments/seg1/leases", content=good).status_code == 200

    bad = lease_line("wrong", "10.10.2.99")  # address not in seg1
    resp = client.put("/segments/seg1/leases", content=bad)
    assert resp.status_code == 400
    assert "does not belong" in resp.json()["detail"]

    kept = client.get("/segments/seg1/leases").json()
    assert kept["leases"][0]["hostname"] == "bench-1"

    # Malformed syntax is also rejected.
    resp2 = client.put("/segments/seg1/leases", content="nonsense\n")
    assert resp2.status_code == 400
    assert client.get("/segments/seg1/leases").json()["leases"][0]["hostname"] == "bench-1"


def test_importing_one_segment_does_not_touch_the_other(client):
    client.put("/segments/seg1/leases", content=lease_line("bench-1", "10.10.1.21"))
    client.put("/segments/seg2/leases", content=lease_line("bench-2", "10.10.2.22", mac="00:1b:3b:bb:02:02"))
    client.put(
        "/segments/seg1/leases",
        content=lease_line("bench-1-new", "10.10.1.99"),
    )
    assert client.get("/segments/seg2/leases").json()["leases"][0]["hostname"] == "bench-2"
    assert client.get("/segments/seg1/leases").json()["leases"][0]["hostname"] == "bench-1-new"


def test_empty_body_rejected(client):
    resp = client.put("/segments/seg1/leases", content=b"")
    assert resp.status_code == 400


def test_unknown_segment_404(client):
    assert client.get("/segments/seg9").status_code == 404
    assert client.put("/segments/seg9/leases", content=b"x").status_code == 404


def test_non_utf8_body_rejected(client):
    resp = client.put(
        "/segments/seg1/leases",
        content=b"\xff\xfe\x00bad",
    )
    assert resp.status_code == 400


def test_full_file_replacement_semantics(client):
    client.put(
        "/segments/seg1/leases",
        content=lease_line("old-1", "10.10.1.21") + lease_line("old-2", "10.10.1.22", mac="00:1b:3b:aa:01:02"),
    )
    assert len(client.get("/segments/seg1/leases").json()["leases"]) == 2

    # New full file with a single lease must replace, not append.
    client.put(
        "/segments/seg1/leases",
        content=lease_line("only", "10.10.1.23", mac="00:1b:3b:aa:01:03"),
    )
    leases = client.get("/segments/seg1/leases").json()["leases"]
    assert len(leases) == 1
    assert leases[0]["hostname"] == "only"


# --------------------------------------------------------------------------- #
# Pool free-address / shortage API
# --------------------------------------------------------------------------- #

def pool_lease(ip: str, seconds: int = 1000, host: str = "h", mac: str = "00:1b:3b:aa:01:01") -> str:
    return f"{int(time.time()) + seconds} {mac} {ip} {host} *\n"


def test_pool_unknown_before_first_import(client):
    body = client.get("/segments/seg1/pool").json()
    assert body["imported"] is False
    assert body["free_addresses"] is None
    assert body["shortages"] == []
    assert body["range_size"] == 11
    assert body["free_min"] == 2
    assert client.get("/segments/seg9/pool").status_code == 404


def test_pool_count_includes_unnamed_leases_and_reports_shortage(client):
    # seg1 range 10.10.1.100-110 (11), floor 2. Ten leases -> free 1.
    body = "\n".join(
        pool_lease(f"10.10.1.{100 + i}", mac=f"00:1b:3b:aa:02:{i:02x}", host="*" if i % 2 else "h")
        for i in range(10)
    )
    client.put("/segments/seg1/leases", content=body)
    status = client.get("/segments/seg1/pool").json()
    assert status["free_addresses"] == 1
    assert status["active_leases_in_range"] == 10
    assert status["shortage"] is True
    assert len(status["shortages"]) == 1
    assert status["shortages"][0]["ended_at"] is None


def test_pool_recovery_closes_episode_and_failed_import_keeps_timing(client):
    body = "\n".join(
        pool_lease(f"10.10.1.{100 + i}", mac=f"00:1b:3b:aa:03:{i:02x}") for i in range(10)
    )
    t0 = time.time()
    client.put("/segments/seg1/leases", content=body)
    started = client.get("/segments/seg1/pool").json()["shortages"][0]["started_at"]
    assert started >= t0

    # A rejected upload must not change the snapshot or the shortage timing.
    bad = pool_lease("10.10.2.99")
    assert client.put("/segments/seg1/leases", content=bad).status_code == 400
    assert client.get("/segments/seg1/pool").json()["shortages"][0]["started_at"] == started

    # Recovery import: nine leases -> free 2 == floor, episode closes.
    recovered = "\n".join(
        pool_lease(f"10.10.1.{100 + i}", mac=f"00:1b:3b:aa:03:{i:02x}") for i in range(9)
    )
    client.put("/segments/seg1/leases", content=recovered)
    status = client.get("/segments/seg1/pool").json()
    assert status["shortage"] is False
    assert status["free_addresses"] == 2
    assert len(status["shortages"]) == 1
    episode = status["shortages"][0]
    assert episode["started_at"] == started
    assert episode["ended_at"] is not None and episode["ended_at"] >= started


def test_pool_expiry_end_time_is_observed_on_later_query(client):
    # All 11 addresses occupied; one short lease frees an address to reach floor 2...
    # free 0 -> one expiry gives free 1 (still short); use two short leases so
    # free reaches 2 at the shared expiry instant.
    lines = [
        pool_lease("10.10.1.100", seconds=2, mac="00:1b:3b:aa:04:00"),
        pool_lease("10.10.1.101", seconds=2, mac="00:1b:3b:aa:04:01"),
    ] + [
        pool_lease(f"10.10.1.{102 + i}", seconds=900, mac=f"00:1b:3b:aa:04:{i + 2:02x}")
        for i in range(9)
    ]
    client.put("/segments/seg1/leases", content="\n".join(lines))
    assert client.get("/segments/seg1/pool").json()["shortage"] is True

    time.sleep(2.3)
    status = client.get("/segments/seg1/pool").json()
    assert status["shortage"] is False
    assert status["free_addresses"] == 2
    ended_at = status["shortages"][0]["ended_at"]
    # End time is the lease expiry instant, not the later query time.
    assert ended_at <= time.time()


def test_pool_status_also_embedded_in_segment_listing(client):
    client.put("/segments/seg1/leases", content=pool_lease("10.10.1.100"))
    listing = client.get("/segments").json()
    seg1 = next(s for s in listing["segments"] if s["segment"] == "seg1")
    assert seg1["pool"]["imported"] is True
    assert seg1["pool"]["free_addresses"] == 10


def test_pool_history_survives_tracker_restart(settings, client):
    # Drive one full episode through the HTTP API.
    body = "\n".join(
        pool_lease(f"10.10.1.{100 + i}", mac=f"00:1b:3b:aa:05:{i:02x}") for i in range(10)
    )
    client.put("/segments/seg1/leases", content=body)
    started = client.get("/segments/seg1/pool").json()["shortages"][0]["started_at"]
    recovered = "\n".join(
        pool_lease(f"10.10.1.{100 + i}", mac=f"00:1b:3b:aa:05:{i:02x}") for i in range(9)
    )
    client.put("/segments/seg1/leases", content=recovered)
    assert client.get("/segments/seg1/pool").json()["shortages"][0]["ended_at"] is not None

    # Simulate an API process restart: a new tracker over the same data dir.
    from app.pool import ShortageTracker as RestartedTracker

    restarted = RestartedTracker(settings, api.STORE)
    payload = restarted.get_status("seg1", time.time())
    assert payload["imported"] is True
    assert len(payload["shortages"]) == 1
    assert payload["shortages"][0]["started_at"] == started
    assert payload["shortages"][0]["ended_at"] is not None
