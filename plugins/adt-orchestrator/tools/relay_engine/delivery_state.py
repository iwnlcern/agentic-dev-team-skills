"""Per-service claims and doorbell observations, independent of the ledger."""
from collections.abc import Callable
from dataclasses import dataclass, field, replace
import threading
from time import monotonic_ns
from typing import Literal


DOORBELL_POLL_INTERVAL_S = 5.0
NOT_HEARD_AFTER_S = 2 * DOORBELL_POLL_INTERVAL_S
CLAIM_LEASE_MS = 30_000
ACK_KEEP_MS = 30_000


@dataclass(frozen=True, slots=True)
class Claim:
    relay_id: str
    seat_id: str
    session_id: str
    generation: int
    holder_id: str
    holder_kind: Literal['doorbell', 'list', 'drain']
    connection_id: str
    claimed_at_ms: int
    acknowledged_at_ms: int | None


class ClaimHeld(Exception):
    pass


class ClaimNotHeld(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Heard:
    current_instance: str | None
    armed_at_ms: int | None
    armed_reason: str | None
    last_beat_ms: int | None


_UNHEARD = Heard(None, None, None, None)


@dataclass(slots=True)
class _Reports:
    versions: dict[str, int] = field(default_factory=dict)
    highest_armed: tuple[int, str] | None = None
    heard: Heard = _UNHEARD
    ended: bool = False
    first_wait: bool = False
    last_ring_ms: int | None = None
    overflow: bool = False


def _monotonic_ms() -> int:
    return monotonic_ns() // 1_000_000


class DeliveryState:
    def __init__(self, clock: Callable[[], int], connection_open: Callable[[str], bool],
                 *, mono: Callable[[], int] = _monotonic_ms):
        self._clock = clock
        self._mono = mono
        self._connection_open = connection_open
        self._lock = threading.Lock()
        self._claims: dict[tuple[str, str, str], Claim] = {}
        self._reports: dict[tuple[str, str], _Reports] = {}
        self._conditions: dict[str, threading.Condition] = {}
        self._version = 0

    def _live(self, claim: Claim, session_id: str, generation: int, now: int) -> bool:
        if (claim.session_id, claim.generation) != (session_id, generation):
            return False
        if claim.acknowledged_at_ms is not None:
            return now - claim.acknowledged_at_ms < ACK_KEEP_MS
        return claim.holder_kind == 'doorbell' or (
            now - claim.claimed_at_ms < CLAIM_LEASE_MS
            and self._connection_open(claim.connection_id))

    def take(self, project_id: str, claim: Claim) -> None:
        key = (project_id, claim.seat_id, claim.relay_id)
        with self._lock:
            current = self._claims.get(key)
            if current is not None and self._live(
                    current, claim.session_id, claim.generation, self._clock()):
                if current.holder_id != claim.holder_id:
                    raise ClaimHeld
                return
            self._claims[key] = claim

    def excluded(self, project_id: str, seat_id: str, session_id: str,
                 generation: int, holder_id: str | None) -> frozenset[str]:
        with self._lock:
            now = self._clock()
            return frozenset(
                relay for (project, seat, relay), claim in self._claims.items()
                if project == project_id and seat == seat_id and claim.holder_id != holder_id
                and self._live(claim, session_id, generation, now))

    def require_holder(self, project_id: str, seat_id: str, relay_id: str, session_id: str,
                       generation: int, holder_id: str) -> Claim:
        with self._lock:
            claim = self._claims.get((project_id, seat_id, relay_id))
            if (claim is None or claim.holder_id != holder_id
                    or not self._live(claim, session_id, generation, self._clock())):
                raise ClaimNotHeld
            return claim

    def mark_acknowledged(self, project_id: str, seat_id: str, relay_id: str,
                          holder_id: str, at_ms: int) -> None:
        key = (project_id, seat_id, relay_id)
        with self._lock:
            claim = self._claims.get(key)
            if claim is not None and claim.holder_id == holder_id and claim.acknowledged_at_ms is None:
                self._claims[key] = replace(claim, acknowledged_at_ms=at_ms)

    def next_version(self) -> int:
        with self._lock:
            self._version += 1
            return self._version

    def publish_report(self, project_id: str, session_id: str, version: int, state: str,
                       reason: str | None, instance_id: str, at_ms: int) -> bool:
        with self._lock:
            record = self._reports.setdefault((project_id, session_id), _Reports())
            previous = record.versions.get(instance_id)
            if record.ended or (previous is not None and version <= previous):
                return False
            record.versions[instance_id] = version
            current = record.heard.current_instance
            if state != 'armed':
                if current == instance_id:
                    record.heard = _UNHEARD
                    record.first_wait = False
                return True
            if record.highest_armed is None or version > record.highest_armed[0]:
                record.highest_armed = version, instance_id
                if current != instance_id:
                    record.first_wait = True
                    stale = [key for key, claim in self._claims.items()
                             if key[0] == project_id and claim.session_id == session_id
                             and claim.holder_kind == 'doorbell' and claim.holder_id != instance_id]
                    for key in stale:
                        del self._claims[key]
                beat = record.heard.last_beat_ms if current == instance_id else None
                record.heard = Heard(instance_id, at_ms, reason, beat)
            return True

    def beat(self, project_id: str, session_id: str, instance_id: str, at_ms: int) -> None:
        with self._lock:
            record = self._reports.get((project_id, session_id))
            if record is not None and not record.ended and record.heard.current_instance == instance_id:
                last = record.heard.last_beat_ms
                if last is None or at_ms > last:
                    record.heard = replace(record.heard, last_beat_ms=at_ms)

    def heard(self, project_id: str, session_id: str) -> Heard:
        with self._lock:
            record = self._reports.get((project_id, session_id))
            return _UNHEARD if record is None else record.heard

    def take_first_wait(self, project_id: str, session_id: str, instance_id: str) -> bool:
        with self._lock:
            record = self._reports.get((project_id, session_id))
            if (record is None or record.ended or not record.first_wait
                    or record.heard.current_instance != instance_id):
                return False
            record.first_wait = False
            return True

    def in_interval(self, project_id: str, session_id: str, interval_ms: int) -> int:
        with self._lock:
            record = self._reports.get((project_id, session_id))
            if interval_ms <= 0 or record is None or record.overflow or record.last_ring_ms is None:
                return 0
            return max(0, interval_ms - (self._mono() - record.last_ring_ms))

    def rang(self, project_id: str, session_id: str, *, more: bool,
             instance_id: str | None = None) -> None:
        with self._lock:
            key = project_id, session_id
            if instance_id is None:
                record = self._reports.setdefault(key, _Reports())
            else:
                record = self._reports.get(key)
                if record is None or record.heard.current_instance != instance_id:
                    return
            if not record.ended:
                record.overflow = more
                record.last_ring_ms = None if more else self._mono()

    def session_ended(self, project_id: str, session_id: str) -> None:
        with self._lock:
            record = self._reports.setdefault((project_id, session_id), _Reports())
            record.ended = True
            record.first_wait = False
            record.last_ring_ms = None
            record.overflow = False
            condition = self._conditions.get(project_id)
        if condition is not None:
            with condition:
                condition.notify_all()

    def condition(self, project_id: str) -> threading.Condition:
        with self._lock:
            condition = self._conditions.get(project_id)
            if condition is None:
                condition = self._conditions[project_id] = threading.Condition()
            return condition

    def relay_admitted(self, project_id: str) -> None:
        with self._lock:
            condition = self._conditions.get(project_id)
        if condition is not None:
            with condition:
                condition.notify_all()


def heard_state(stored_state: str | None, stored_reason: str | None, stored_at_ms: int | None,
                heard: Heard, now_ms: int) -> tuple[str | None, str | None, int | None]:
    stored = stored_state, stored_reason, stored_at_ms
    if stored == (None, None, None):
        return stored
    last = None
    if heard.current_instance is not None:
        times = (t for t in (heard.last_beat_ms, heard.armed_at_ms) if t is not None)
        last = max(times, default=None)
    if (stored_state in ('armed', 'unavailable') and last is not None
            and now_ms - last < NOT_HEARD_AFTER_S * 1000):
        return 'armed', heard.armed_reason, heard.armed_at_ms
    if stored_state == 'armed':
        return 'off', 'not-heard', stored_at_ms if last is None else last
    return stored


_registry_lock = threading.Lock()
_states: dict[str, DeliveryState] = {}


def install_state(store_id: str, state: DeliveryState) -> None:
    with _registry_lock:
        if store_id in _states:
            raise RuntimeError('delivery state already installed')
        _states[store_id] = state


def remove_state(store_id: str) -> None:
    with _registry_lock:
        _states.pop(store_id, None)


def state_for(store_id: str) -> DeliveryState | None:
    with _registry_lock:
        return _states.get(store_id)


def notify_admitted(store_id: str, project_id: str) -> None:
    state = state_for(store_id)
    if state is not None:
        state.relay_admitted(project_id)


def notify_session_ended(store_id: str, project_id: str, session_id: str) -> None:
    state = state_for(store_id)
    if state is not None:
        state.session_ended(project_id, session_id)
