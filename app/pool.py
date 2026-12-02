"""Free-address accounting and shortage tracking per DHCP segment.

A segment's *dynamic range* (:class:`~app.config.PoolConfig`) contains a
fixed set of addresses.  Every **active** lease whose address falls inside
the range occupies one address, including leases without a hostname, so::

    free = range_size - active_leases_inside_range

A shortage episode starts the moment the free count is **below** the
configured minimum (``free_min``) and ends the moment it is back **at or
above** it.  The rules required by operations are encoded here:

* renewal while still short keeps the original start time;
* when lease expiries bring the free count back to the floor between two
  imports, the episode ends at the *actual* expiry timestamp, not at the
  next import;
* state is persisted after every transition, so even if the service was
  stopped, the next import keeps the previously recorded end time;
* an import that fails validation never reaches this module, so timing
  simply continues against the previous snapshot.

All state lives in one JSON file per segment (``pool-<seg>.json``) written
atomically (temp file + fsync + rename), next to the lease snapshots.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .config import PoolConfig, Settings
from .leases import Lease

LOGGER = logging.getLogger("pool.tracker")

STATE_VERSION = 1
# Keep enough closed episodes on disk that "latest ten" always has history;
# the API itself only returns the most recent ten.
HISTORY_LIMIT = 200


class PoolStateError(RuntimeError):
    """Persisted pool state cannot be read or is structurally invalid."""


@dataclass(frozen=True)
class Shortage:
    """One shortage episode; ``ended_at`` is ``None`` while it is ongoing."""

    started_at: float
    ended_at: float | None

    def to_dict(self) -> dict[str, object]:
        return {"started_at": self.started_at, "ended_at": self.ended_at}

    @classmethod
    def from_dict(cls, payload: object) -> "Shortage":
        if not isinstance(payload, dict):
            raise PoolStateError("shortage entry must be an object")
        started_at = payload.get("started_at")
        ended_at = payload.get("ended_at")
        if not isinstance(started_at, (int, float)):
            raise PoolStateError("shortage entry lacks a numeric started_at")
        if ended_at is not None and not isinstance(ended_at, (int, float)):
            raise PoolStateError("shortage entry has a non-numeric ended_at")
        return cls(started_at=float(started_at), ended_at=None if ended_at is None else float(ended_at))


@dataclass
class SegmentPoolState:
    """Everything persisted about one segment's shortage history."""

    segment: str
    # Snapshot sha256 whose leases the in-memory view was derived from.
    source_sha256: str = ""
    # Wall-clock time of the last state-machine evaluation; expiry replay is
    # only allowed strictly after this instant.
    evaluated_at: float = 0.0
    active: Shortage | None = None
    history: list[Shortage] = field(default_factory=list)
    version: int = STATE_VERSION

    def to_json(self) -> str:
        payload = {
            "version": self.version,
            "segment": self.segment,
            "source_sha256": self.source_sha256,
            "evaluated_at": self.evaluated_at,
            "active": self.active.to_dict() if self.active is not None else None,
            "history": [episode.to_dict() for episode in self.history],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)

    @classmethod
    def from_json(cls, segment: str, text: str) -> "SegmentPoolState":
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise PoolStateError(f"pool state for {segment} is not valid JSON") from exc
        if not isinstance(payload, dict) or payload.get("version") != STATE_VERSION:
            raise PoolStateError(f"unsupported pool state version for {segment}")
        if payload.get("segment") != segment:
            raise PoolStateError(
                f"pool state segment mismatch: {payload.get('segment')!r} != {segment!r}"
            )
        active_payload = payload.get("active")
        history_payload = payload.get("history", [])
        if not isinstance(history_payload, list):
            raise PoolStateError(f"pool state history for {segment} must be a list")
        evaluated_at = payload.get("evaluated_at", 0.0)
        if not isinstance(evaluated_at, (int, float)):
            raise PoolStateError(f"pool state evaluated_at for {segment} must be numeric")
        return cls(
            segment=segment,
            source_sha256=str(payload.get("source_sha256", "")),
            evaluated_at=float(evaluated_at),
            active=None if active_payload is None else Shortage.from_dict(active_payload),
            history=[Shortage.from_dict(item) for item in history_payload],
            version=STATE_VERSION,
        )


def active_leases_in_range(leases: list[Lease], pool: PoolConfig, now: float) -> list[Lease]:
    """Active leases occupying an address inside the dynamic range.

    Leases without a hostname count just like named ones; expired leases do
    not occupy anything.
    """
    return [
        lease
        for lease in leases
        if lease.is_active(now) and pool.contains(lease.ip)
    ]


def free_addresses(leases: list[Lease], pool: PoolConfig, now: float) -> int:
    """Free addresses in the dynamic range at ``now``."""
    return pool.size - len(active_leases_in_range(leases, pool, now))


def is_shortage(free: int, pool: PoolConfig) -> bool:
    """Below the floor means shortage; reaching the floor ends it."""
    return free < pool.free_min


def _next_expiry(leases: list[Lease], after: float) -> float | None:
    """Smallest expiry strictly later than ``after`` among the given leases."""
    candidates = [
        lease.expiry
        for lease in leases
        if lease.expiry != 0 and lease.expiry > after
    ]
    return min(candidates) if candidates else None


def advance_expiries(
    leases: list[Lease],
    pool: PoolConfig,
    state: SegmentPoolState,
    now: float,
) -> SegmentPoolState:
    """Replay lease expiries strictly after the last evaluation up to ``now``.

    Two operations are distinguished:

    * **ending** an active shortage: if, while an episode is open, some
      expiries bring the free count back to the floor, the episode closes at
      that exact expiry timestamp -- even if nobody queried the API until
      much later;
    * **advancing the clock**: expiries always move the evaluation cursor up
      to ``now``.  A shortage can never *start* from an expiry (new episodes
      are born at import/observation time), but the cursor must keep moving
      so the next snapshot's own expiries are not replayed against the
      previous lease set.

    Leases sharing an expiry timestamp expire together, matching dnsmasq.
    Nothing is persisted here; the caller decides that.
    """
    tracked = [lease for lease in leases if pool.contains(lease.ip)]
    cursor = state.evaluated_at
    current = state.active
    history = list(state.history)
    changed = False

    while True:
        expiry = _next_expiry(tracked, cursor)
        if expiry is None or expiry > now:
            break
        changed = True
        # Evaluate the count *at* the expiry instant: is_active uses a strict
        # comparison, so leases expiring at this instant no longer count.
        free = free_addresses(tracked, pool, expiry)
        if current is not None and not is_shortage(free, pool):
            history.append(
                Shortage(started_at=current.started_at, ended_at=float(expiry))
            )
            history = history[-HISTORY_LIMIT:]
            current = None
        cursor = float(expiry)

    if not changed and current is state.active:
        # No expiry fell inside the window and no episode transitioned, but
        # the evaluation clock still moves to ``now``: this is what keeps the
        # next snapshot's own expiries out of the previous snapshot's replay
        # window during an import.
        if state.evaluated_at == now:
            return state
        return SegmentPoolState(
            segment=state.segment,
            source_sha256=state.source_sha256,
            evaluated_at=float(now),
            active=current,
            history=state.history,
            version=STATE_VERSION,
        )
    return SegmentPoolState(
        segment=state.segment,
        source_sha256=state.source_sha256,
        evaluated_at=float(now),
        active=current,
        history=history,
        version=STATE_VERSION,
    )


def evaluate_snapshot(
    leases: list[Lease],
    pool: PoolConfig,
    state: SegmentPoolState,
    source_sha256: str,
    now: float,
) -> SegmentPoolState:
    """Apply a freshly imported snapshot to the shortage state machine.

    Call order matters: the caller must first run :func:`advance_expiries`
    against the *previous* snapshot so an expiry-driven recovery is not
    overwritten by the new import.
    """
    free = free_addresses(leases, pool, now)
    active = state.active
    history = list(state.history)

    if is_shortage(free, pool):
        if active is None:
            # First time below the floor for this episode.
            active = Shortage(started_at=float(now), ended_at=None)
        # Still short (e.g. a renewal): keep the original started_at.
    elif active is not None:
        # Free count at/above the floor: close the episode at the import
        # instant unless an earlier expiry already closed it (handled by
        # advance_expiries, which leaves active == None in that case).
        history.append(Shortage(started_at=active.started_at, ended_at=float(now)))
        history = history[-HISTORY_LIMIT:]
        active = None

    return SegmentPoolState(
        segment=state.segment,
        source_sha256=source_sha256,
        evaluated_at=float(now),
        active=active,
        history=history,
        version=STATE_VERSION,
    )


class ShortageTracker:
    """File-backed, thread-safe shortage state for every segment.

    The tracker keeps the leases of the snapshot each state was derived from
    in memory, so query-time expiry replay works without touching the lease
    files.  On process restart the in-memory view is rebuilt from the
    persisted snapshot when its sha256 still matches.
    """

    def __init__(self, settings: Settings, store) -> None:
        self._settings = settings
        self._store = store
        self._dir = Path(settings.data_dir)
        self._segments = tuple(settings.segments)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._locks = {segment: threading.RLock() for segment in self._segments}
        self._states: dict[str, SegmentPoolState] = {}
        self._leases: dict[str, list[Lease]] = {}

    def path_for(self, segment: str) -> Path:
        if segment not in self._segments:
            raise KeyError(f"unknown segment {segment!r}")
        return self._dir / f"pool-{segment}.json"

    def _load_state(self, segment: str) -> SegmentPoolState:
        path = self.path_for(segment)
        try:
            return SegmentPoolState.from_json(segment, path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return SegmentPoolState(segment=segment)
        except PoolStateError:
            # A corrupt state file must never take the query API down: log it
            # and restart bookkeeping from the current snapshot on next access.
            LOGGER.exception("unreadable pool state for %s; starting fresh", segment)
            return SegmentPoolState(segment=segment)

    def _persist(self, state: SegmentPoolState) -> None:
        target = self.path_for(state.segment)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(self._dir)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(state.to_json())
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            raise

    def _materialize(self, segment: str) -> tuple[SegmentPoolState, list[Lease] | None]:
        """Load persisted state and reattach the matching snapshot on startup."""
        state = self._load_state(segment)
        snapshot = self._store.load_segment(segment)
        leases: list[Lease] | None = None
        if snapshot is not None and snapshot.source_sha256 == state.source_sha256 and state.source_sha256:
            leases = list(snapshot.leases)
        return state, leases

    def _ensure_loaded(self, segment: str) -> None:
        if segment not in self._states:
            state, leases = self._materialize(segment)
            self._states[segment] = state
            self._leases[segment] = leases if leases is not None else []

    def on_import(self, segment: str, leases: list[Lease], source_sha256: str, now: float) -> None:
        """Atomically fold one validated, already-persisted snapshot in."""
        pool = self._settings.pool_for(segment)
        with self._locks[segment]:
            self._ensure_loaded(segment)
            state = self._states[segment]
            previous = self._leases.get(segment) or []

            # 1) Replay the PREVIOUS snapshot's expiries up to the import
            #    instant: an expiry-driven recovery closes at its real time.
            state = advance_expiries(previous, pool, state, now)
            # 2) Apply the new snapshot; a still-ongoing shortage keeps its
            #    original start, and a new one begins at the import instant.
            state = evaluate_snapshot(leases, pool, state, source_sha256, now)

            self._persist(state)
            self._states[segment] = state
            self._leases[segment] = list(leases)

    def ingest(self, snapshot, now: float) -> None:
        """Persist a validated snapshot and update shortage state atomically.

        The lease snapshot file and the pool-state file are replaced under
        one per-segment lock, so a concurrent query can never observe the new
        snapshot with the old shortage state (or vice versa).  Validation
        happens before this method is called, so a rejected import never
        reaches here and timing continues against the previous snapshot.
        """
        segment = snapshot.segment
        with self._locks[segment]:
            self._store.save_snapshot(snapshot)
            self.on_import(segment, snapshot.leases, snapshot.source_sha256, now)

    def _unknown_payload(self, segment: str, pool: PoolConfig) -> dict[str, object]:
        return {
            "segment": segment,
            "imported": False,
            "range_start": str(pool.range_start),
            "range_end": str(pool.range_end),
            "range_size": pool.size,
            "free_min": pool.free_min,
            "free_addresses": None,
            "shortage": False,
            "shortages": [],
        }

    def get_status(self, segment: str, now: float) -> dict[str, object]:
        """Return the API payload for one segment's pool."""
        pool = self._settings.pool_for(segment)
        with self._locks[segment]:
            snapshot = self._store.load_segment(segment)
            if snapshot is None:
                # Nothing successfully imported yet: the count is unknown.
                return self._unknown_payload(segment, pool)

            self._ensure_loaded(segment)
            state = self._states[segment]

            if state.source_sha256 != snapshot.source_sha256:
                # State missing/corrupt/stale relative to the snapshot on
                # disk: restart bookkeeping from the current snapshot.
                leases = list(snapshot.leases)
                state = evaluate_snapshot(
                    leases,
                    pool,
                    SegmentPoolState(segment=segment),
                    snapshot.source_sha256,
                    now,
                )
                self._states[segment] = state
                self._leases[segment] = leases
                self._persist(state)
            else:
                if self._leases.get(segment) is None:
                    # Process restart: rebuild the in-memory lease view from
                    # the snapshot whose sha256 the persisted state refers to.
                    self._leases[segment] = list(snapshot.leases)
                leases = self._leases[segment]
                # Replay expiries since the last evaluation so the current
                # count and any expiry-driven episode end stay accurate.
                state = advance_expiries(leases, pool, state, now)
                self._states[segment] = state
                self._persist(state)

            free = free_addresses(leases, pool, now)
            episodes = list(state.history)
            if state.active is not None:
                episodes.append(state.active)
            latest = episodes[-10:]
            return {
                "segment": segment,
                "imported": True,
                "range_start": str(pool.range_start),
                "range_end": str(pool.range_end),
                "range_size": pool.size,
                "free_min": pool.free_min,
                "free_addresses": free,
                "active_leases_in_range": pool.size - free,
                "shortage": state.active is not None,
                "shortages": [episode.to_dict() for episode in latest],
            }
