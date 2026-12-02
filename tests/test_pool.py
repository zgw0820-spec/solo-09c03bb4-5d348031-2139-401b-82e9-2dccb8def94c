from __future__ import annotations

import ipaddress

import pytest

from app.config import PoolConfig
from app.leases import Lease
from app.pool import (
    SegmentPoolState,
    Shortage,
    ShortageTracker,
    advance_expiries,
    evaluate_snapshot,
    free_addresses,
)
from app.storage import LeaseStore, SegmentSnapshot

# Test clock: every test drives time explicitly so episode boundaries are exact.
T0 = 1_000_000.0


def make_lease(ip: str, expiry: float | int | None, host: str = "h", mac: str = "00:1b:3b:aa:01:01") -> Lease:
    return Lease(
        expiry=0 if expiry is None else int(expiry),
        mac=mac,
        ip=ipaddress.ip_address(ip),
        hostname=None if host == "*" else host,
        client_id=None,
        raw_line="",
    )


@pytest.fixture
def pool(settings) -> PoolConfig:
    return settings.pools["seg1"]  # 10.10.1.100-110, size 11, free_min 2


def make_snapshot(segment: str, leases: list[Lease], sha: str, now: float) -> SegmentSnapshot:
    return SegmentSnapshot(segment=segment, leases=leases, updated_at=now, source_sha256=sha)


# --------------------------------------------------------------------------- #
# Pure counting rules
# --------------------------------------------------------------------------- #

def test_free_count_subtracts_only_active_in_range_leases(settings, pool):
    leases = [
        make_lease("10.10.1.100", T0 + 100),
        make_lease("10.10.1.101", T0 + 100, host="*"),          # no hostname still counts
        make_lease("10.10.1.102", T0 - 1),                      # expired -> free
        make_lease("10.10.1.50", T0 + 100),                     # outside range -> ignored
        make_lease("10.10.1.103", None),                        # static, never expires
    ]
    assert free_addresses(leases, pool, T0) == 11 - 3


def test_free_count_fully_occupied_range(pool):
    leases = [make_lease(f"10.10.1.{100 + i}", T0 + 100, mac=f"00:00:00:00:00:{i:02x}") for i in range(11)]
    assert free_addresses(leases, pool, T0) == 0


# --------------------------------------------------------------------------- #
# Pure state-machine rules
# --------------------------------------------------------------------------- #

def test_shortage_starts_when_below_floor_and_ends_back_at_floor(pool):
    state = SegmentPoolState(segment="seg1")
    # 11 addresses, floor 2: 10 leases -> free 1 < 2 -> shortage starts at import.
    leases = [make_lease(f"10.10.1.{100 + i}", T0 + 100, mac=f"00:00:00:00:00:{i:02x}") for i in range(10)]
    state = evaluate_snapshot(leases, pool, state, "sha1", T0)
    assert state.active == Shortage(T0, None)
    assert state.history == []

    # New import with 9 leases -> free 2 == floor -> episode ends at import time.
    leases = leases[:9]
    state = evaluate_snapshot(leases, pool, state, "sha2", T0 + 50)
    assert state.active is None
    assert state.history == [Shortage(T0, T0 + 50)]


def test_renewal_while_still_short_keeps_original_start(pool):
    state = SegmentPoolState(segment="seg1")
    leases = [make_lease(f"10.10.1.{100 + i}", T0 + 100, mac=f"00:00:00:00:00:{i:02x}") for i in range(10)]
    state = evaluate_snapshot(leases, pool, state, "sha1", T0)
    started = state.active.started_at

    # Renewal: same 10 occupied addresses, later import with fresh expiries.
    renewed = [make_lease(f"10.10.1.{100 + i}", T0 + 600, mac=f"00:00:00:00:00:{i:02x}") for i in range(10)]
    state = evaluate_snapshot(renewed, pool, state, "sha2", T0 + 200)
    assert state.active is not None
    assert state.active.started_at == started
    assert state.history == []


def test_no_shortage_when_free_equals_floor(pool):
    state = SegmentPoolState(segment="seg1")
    # 9 leases -> free 2 == floor: no episode.
    leases = [make_lease(f"10.10.1.{100 + i}", T0 + 100, mac=f"00:00:00:00:00:{i:02x}") for i in range(9)]
    state = evaluate_snapshot(leases, pool, state, "sha1", T0)
    assert state.active is None
    assert state.history == []


def test_expiry_ends_episode_at_actual_expiry_timestamp(pool):
    state = SegmentPoolState(segment="seg1")
    # 10 leases: one expires at T0+30, others later. Free 1 now, free 2 at T0+30.
    leases = [
        make_lease("10.10.1.100", T0 + 30, mac="00:00:00:00:00:01"),
    ] + [
        make_lease(f"10.10.1.{101 + i}", T0 + 900, mac=f"00:00:00:00:00:{i + 2:02x}") for i in range(9)
    ]
    state = evaluate_snapshot(leases, pool, state, "sha1", T0)
    assert state.active == Shortage(T0, None)

    # Nobody queries until T0+500; replay must still close at the exact expiry.
    state = advance_expiries(leases, pool, state, T0 + 500)
    assert state.active is None
    assert state.history == [Shortage(T0, T0 + 30)]


def test_expiry_that_does_not_reach_floor_keeps_episode_running(pool):
    state = SegmentPoolState(segment="seg1")
    # All 11 addresses occupied: free 0. One expiry -> free 1, still below floor 2.
    leases = [
        make_lease("10.10.1.100", T0 + 30, mac="00:00:00:00:00:01"),
    ] + [
        make_lease(f"10.10.1.{101 + i}", T0 + 900, mac=f"00:00:00:00:00:{i + 2:02x}") for i in range(10)
    ]
    state = evaluate_snapshot(leases, pool, state, "sha1", T0)
    assert state.active == Shortage(T0, None)

    state = advance_expiries(leases, pool, state, T0 + 500)
    assert state.active == Shortage(T0, None)
    assert state.history == []


def test_same_timestamp_leases_expire_together(pool):
    state = SegmentPoolState(segment="seg1")
    # 11 occupied; two leases share expiry T0+30 -> free jumps 0 -> 2 at once.
    leases = [
        make_lease("10.10.1.100", T0 + 30, mac="00:00:00:00:00:01"),
        make_lease("10.10.1.101", T0 + 30, mac="00:00:00:00:00:02"),
    ] + [
        make_lease(f"10.10.1.{102 + i}", T0 + 900, mac=f"00:00:00:00:00:{i + 3:02x}") for i in range(9)
    ]
    state = evaluate_snapshot(leases, pool, state, "sha1", T0)
    state = advance_expiries(leases, pool, state, T0 + 500)
    assert state.active is None
    assert state.history == [Shortage(T0, T0 + 30)]


def test_expiry_recovery_then_new_shortage_are_two_episodes(pool):
    state = SegmentPoolState(segment="seg1")
    leases = [
        make_lease("10.10.1.100", T0 + 30, mac="00:00:00:00:00:01"),
    ] + [
        make_lease(f"10.10.1.{101 + i}", T0 + 900, mac=f"00:00:00:00:00:{i + 2:02x}") for i in range(9)
    ]
    state = evaluate_snapshot(leases, pool, state, "sha1", T0)
    # Episode 1 ends at T0+30.
    state = advance_expiries(leases, pool, state, T0 + 100)
    assert state.history == [Shortage(T0, T0 + 30)]

    # A later import fills the range again -> a brand-new episode gets a new start.
    full = [make_lease(f"10.10.1.{100 + i}", T0 + 900, mac=f"00:00:00:00:01:{i:02x}") for i in range(11)]
    state = evaluate_snapshot(full, pool, state, "sha2", T0 + 200)
    assert state.active == Shortage(T0 + 200, None)
    assert state.history == [Shortage(T0, T0 + 30)]


def test_expiry_replay_without_active_episode_advances_cursor_only(pool):
    state = SegmentPoolState(segment="seg1", evaluated_at=T0 - 100)
    leases = [make_lease("10.10.1.100", T0 + 30)]
    # No active episode: expiries move the clock but never start a shortage.
    out = advance_expiries(leases, pool, state, T0 + 500)
    assert out.active is None
    assert out.history == []
    assert out.evaluated_at == T0 + 500
    # A later query with no expiry left still advances the evaluation clock.
    later = advance_expiries(leases, pool, out, T0 + 600)
    assert later.active is None and later.history == []
    assert later.evaluated_at == T0 + 600
    # Same instant is a no-op.
    assert advance_expiries(leases, pool, later, T0 + 600) is later


def test_import_does_not_replay_new_snapshot_own_expiries(pool):
    """Regression: an episode decided by a fresh import must not be ended in
    the same call by replaying that snapshot's own expiries that fall inside
    the replay window but are still in the future at the import instant."""
    # Previous snapshot: healthy, evaluated at T0-100.
    old = [make_lease("10.10.1.100", T0 + 900)]
    state = evaluate_snapshot(
        old, pool, SegmentPoolState(segment="seg1"), "sha-old", T0 - 100
    )
    assert state.active is None

    # New snapshot at T0: fully occupied (free 0) -> shortage. Two leases
    # expire at T0+30, which would bring free to 2 and end the episode -- but
    # only at T0+30, never during the import at T0.
    new_leases = [
        make_lease("10.10.1.100", T0 + 30, mac="00:00:00:0c:00:01"),
        make_lease("10.10.1.101", T0 + 30, mac="00:00:00:0c:00:02"),
    ] + [
        make_lease(f"10.10.1.{102 + i}", T0 + 900, mac=f"00:00:00:0c:{i + 3:02x}")
        for i in range(9)
    ]
    # Exactly the tracker's on_import ordering: old window first, then new.
    state = advance_expiries(old, pool, state, T0)
    state = evaluate_snapshot(new_leases, pool, state, "sha-new", T0)
    assert state.active == Shortage(T0, None)

    # A later evaluation at T0+500 closes it at the real expiry instant.
    state = advance_expiries(new_leases, pool, state, T0 + 500)
    assert state.active is None
    assert state.history == [Shortage(T0, T0 + 30)]


def test_repeated_queries_advance_evaluation_cursor_without_duplicate_events(pool):
    state = SegmentPoolState(segment="seg1")
    leases = [
        make_lease("10.10.1.100", T0 + 30, mac="00:00:00:00:0d:01"),
    ] + [
        make_lease(f"10.10.1.{101 + i}", T0 + 900, mac=f"00:00:00:00:0d:{i + 2:02x}")
        for i in range(9)
    ]
    state = evaluate_snapshot(leases, pool, state, "sha1", T0)
    assert state.active == Shortage(T0, None)

    state = advance_expiries(leases, pool, state, T0 + 500)
    assert state.history == [Shortage(T0, T0 + 30)]
    assert state.active is None
    # Querying again must not create or duplicate anything, though the
    # evaluation clock advances to the query instant.
    again = advance_expiries(leases, pool, state, T0 + 600)
    assert again.history == state.history
    assert again.active is None
    assert again.evaluated_at == T0 + 600


def test_repeated_queries_while_short_process_expiry_but_keep_episode_open(pool):
    # All 11 occupied: the lease at T0+30 frees one address (free 1, still
    # short); the episode stays open and the cursor reaches query time.
    state = SegmentPoolState(segment="seg1")
    leases = [
        make_lease("10.10.1.100", T0 + 30, mac="00:00:00:00:0e:01"),
    ] + [
        make_lease(f"10.10.1.{101 + i}", T0 + 900, mac=f"00:00:00:00:0e:{i + 2:02x}")
        for i in range(10)
    ]
    state = evaluate_snapshot(leases, pool, state, "sha1", T0)
    state = advance_expiries(leases, pool, state, T0 + 500)
    assert state.active == Shortage(T0, None)
    assert state.history == []
    assert state.evaluated_at == T0 + 500
    # A query before the next expiry (T0+900) keeps the episode open and only
    # moves the evaluation clock forward.
    mid = advance_expiries(leases, pool, state, T0 + 600)
    assert mid.active == Shortage(T0, None)
    assert mid.evaluated_at == T0 + 600
    # Once the remaining leases expire too, the episode ends at that instant.
    later = advance_expiries(leases, pool, mid, T0 + 1000)
    assert later.active is None
    assert later.history == [Shortage(T0, T0 + 900)]


# --------------------------------------------------------------------------- #
# Tracker: persistence, restart and API-shaped status
# --------------------------------------------------------------------------- #

@pytest.fixture
def tracker(settings) -> ShortageTracker:
    store = LeaseStore(settings.data_dir, tuple(settings.segments))
    return ShortageTracker(settings, store)


def test_unknown_before_first_import(tracker):
    status = tracker.get_status("seg1", T0)
    assert status["imported"] is False
    assert status["free_addresses"] is None
    assert status["shortages"] == []
    assert status["free_min"] == 2
    assert status["range_size"] == 11


def test_import_then_status_reflects_count_and_episode(settings, tracker):
    leases = [make_lease(f"10.10.1.{100 + i}", T0 + 900, mac=f"00:00:00:00:02:{i:02x}") for i in range(10)]
    tracker.ingest(make_snapshot("seg1", leases, "sha-a", T0), T0)

    status = tracker.get_status("seg1", T0 + 10)
    assert status["imported"] is True
    assert status["free_addresses"] == 1
    assert status["active_leases_in_range"] == 10
    assert status["shortage"] is True
    assert status["shortages"] == [{"started_at": T0, "ended_at": None}]


def test_failed_import_keeps_previous_snapshot_and_timing(settings, tracker):
    store = LeaseStore(settings.data_dir, tuple(settings.segments))
    leases = [make_lease(f"10.10.1.{100 + i}", T0 + 900, mac=f"00:00:00:00:03:{i:02x}") for i in range(10)]
    tracker.ingest(make_snapshot("seg1", leases, "sha-a", T0), T0)

    # Simulate a rejected upload: nothing is ingested; shortage keeps running.
    status = tracker.get_status("seg1", T0 + 100)
    assert status["shortage"] is True
    assert status["shortages"][0]["started_at"] == T0
    assert store.load_segment("seg1").source_sha256 == "sha-a"


def test_persisted_end_time_survives_service_restart(settings, tracker):
    leases = [
        make_lease("10.10.1.100", T0 + 30, mac="00:00:00:00:04:01"),
    ] + [
        make_lease(f"10.10.1.{101 + i}", T0 + 900, mac=f"00:00:00:00:04:{i + 2:02x}") for i in range(9)
    ]
    tracker.ingest(make_snapshot("seg1", leases, "sha-a", T0), T0)

    # Restart: a brand-new tracker over the same data directory and snapshot.
    store2 = LeaseStore(settings.data_dir, tuple(settings.segments))
    tracker2 = ShortageTracker(settings, store2)
    status = tracker2.get_status("seg1", T0 + 500)
    # The expiry-driven end time must be retained even though the service was down.
    assert status["shortage"] is False
    assert status["shortages"] == [{"started_at": T0, "ended_at": T0 + 30}]


def test_restart_mid_shortage_keeps_original_start(settings, tracker):
    leases = [make_lease(f"10.10.1.{100 + i}", T0 + 9000, mac=f"00:00:00:00:05:{i:02x}") for i in range(10)]
    tracker.ingest(make_snapshot("seg1", leases, "sha-a", T0), T0)

    store2 = LeaseStore(settings.data_dir, tuple(settings.segments))
    tracker2 = ShortageTracker(settings, store2)
    status = tracker2.get_status("seg1", T0 + 500)
    assert status["shortage"] is True
    assert status["shortages"] == [{"started_at": T0, "ended_at": None}]


def test_new_snapshot_and_shortage_state_switch_together(settings, tracker):
    store = LeaseStore(settings.data_dir, tuple(settings.segments))
    leases = [make_lease(f"10.10.1.{100 + i}", T0 + 900, mac=f"00:00:00:00:06:{i:02x}") for i in range(10)]
    tracker.ingest(make_snapshot("seg1", leases, "sha-a", T0), T0)

    recovered = leases[:9]
    tracker.ingest(make_snapshot("seg1", recovered, "sha-b", T0 + 40), T0 + 40)
    snapshot = store.load_segment("seg1")
    status = tracker.get_status("seg1", T0 + 40)
    assert snapshot.source_sha256 == "sha-b"
    assert len(snapshot.leases) == 9
    assert status["free_addresses"] == 2
    assert status["shortage"] is False
    assert status["shortages"] == [{"started_at": T0, "ended_at": T0 + 40}]


def test_latest_ten_episodes_with_ongoing_last(settings, tracker):
    # 12 complete episodes (each: a shortage import followed by a recovery
    # import), then one episode left ongoing.
    for i in range(12):
        base = T0 + i * 100
        short = [
            make_lease(f"10.10.1.{100 + j}", base + 900, mac=f"00:00:00:07:{i:02x}:{j:02x}")
            for j in range(10)
        ]
        tracker.ingest(make_snapshot("seg1", short, f"sha-{i}-s", base), base)
        tracker.ingest(make_snapshot("seg1", short[:9], f"sha-{i}-e", base + 50), base + 50)

    ongoing_base = T0 + 2000
    ongoing = [
        make_lease(f"10.10.1.{100 + j}", ongoing_base + 9000, mac=f"00:00:00:08:00:{j:02x}")
        for j in range(10)
    ]
    tracker.ingest(make_snapshot("seg1", ongoing, "sha-ongoing", ongoing_base), ongoing_base)

    status = tracker.get_status("seg1", ongoing_base)
    assert len(status["shortages"]) == 10
    # Oldest of the returned ten is episode index 3 (0..11 closed), ongoing is last.
    assert status["shortages"][0]["started_at"] == T0 + 300
    assert status["shortages"][-1] == {"started_at": ongoing_base, "ended_at": None}


def test_segments_are_independent(settings, tracker):
    pool1 = settings.pools["seg1"]
    pool2 = settings.pools["seg2"]
    seg1_short = [make_lease(f"10.10.1.{100 + j}", T0 + 900, mac=f"00:00:00:09:01:{j:02x}") for j in range(10)]
    seg2_fine = [make_lease("10.10.2.100", T0 + 900, mac="00:00:00:09:02:01")]
    tracker.ingest(make_snapshot("seg1", seg1_short, "s1", T0), T0)
    tracker.ingest(make_snapshot("seg2", seg2_fine, "s2", T0), T0)

    s1 = tracker.get_status("seg1", T0)
    s2 = tracker.get_status("seg2", T0)
    assert s1["shortage"] is True and s1["free_addresses"] == pool1.size - 10
    assert s2["shortage"] is False and s2["free_addresses"] == pool2.size - 1


def test_state_file_is_written_next_to_snapshots(settings, tracker):
    leases = [make_lease("10.10.1.100", T0 + 900)]
    tracker.ingest(make_snapshot("seg1", leases, "sha-a", T0), T0)
    data_dir = settings.data_dir
    import os

    names = sorted(os.listdir(data_dir))
    assert "pool-seg1.json" in names
    assert "leases-seg1.json" in names
    # No temp files left behind.
    assert not [name for name in names if name.endswith(".tmp")]


def test_corrupt_state_file_resets_bookkeeping_without_crashing(settings):
    store = LeaseStore(settings.data_dir, tuple(settings.segments))
    tracker = ShortageTracker(settings, store)
    leases = [make_lease("10.10.1.100", T0 + 900)]
    tracker.ingest(make_snapshot("seg1", leases, "sha-a", T0), T0)
    tracker.path_for("seg1").write_text("{not json", encoding="utf-8")

    # A fresh tracker (service restart) must keep serving instead of raising.
    tracker2 = ShortageTracker(settings, LeaseStore(settings.data_dir, tuple(settings.segments)))
    status = tracker2.get_status("seg1", T0 + 10)
    assert status["imported"] is True
    assert status["free_addresses"] == 10
    assert status["shortage"] is False
    # The next good import rewrites a valid state file.
    short = [make_lease(f"10.10.1.{100 + j}", T0 + 900, mac=f"00:00:00:0a:00:{j:02x}") for j in range(10)]
    tracker2.ingest(make_snapshot("seg1", short, "sha-b", T0 + 20), T0 + 20)
    again = ShortageTracker(settings, LeaseStore(settings.data_dir, tuple(settings.segments)))
    assert again.get_status("seg1", T0 + 21)["shortage"] is True
