"""Replay of per-transaction catalog cache events.

The cache is only a *view* of catalog availability. The authoritative answer
comes from the current ``locks`` snapshot; this module reconstructs what each
transaction's cache believes by replaying events in sequence order.
"""

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .models import CacheEvent, CacheStatus, EventType


def apply_cache_event(status: CacheStatus, event_type: EventType) -> CacheStatus:
    """Fold one cache event into the previous cache status."""
    if event_type is EventType.CACHE_LOCKED:
        return CacheStatus.UNAVAILABLE
    if event_type is EventType.CACHE_UNLOCKED:
        return CacheStatus.AVAILABLE
    return CacheStatus.UNKNOWN


@dataclass(frozen=True)
class CacheEntryView:
    tx_id: str
    target_key: str
    status: CacheStatus
    last_event_seq: int
    last_event_type: EventType
    last_event_id: Optional[str]


class CacheView:
    """In-memory replay of cache events keyed by ``(tx_id, target_key)``."""

    def __init__(self, events: List[CacheEvent]) -> None:
        self._entries: Dict[Tuple[str, str], CacheEntryView] = {}
        # Replay by event sequence; ties fall back to input list order so the
        # result is deterministic for offline snapshots.
        ordered = sorted(
            enumerate(events),
            key=lambda pair: (pair[1].seq, pair[0]),
        )
        for original_index, event in ordered:
            key = (event.tx_id, event.target.key)
            previous = self._entries.get(key)
            current_status = apply_cache_event(
                previous.status if previous is not None else CacheStatus.UNKNOWN,
                event.event_type,
            )
            self._entries[key] = CacheEntryView(
                tx_id=event.tx_id,
                target_key=event.target.key,
                status=current_status,
                last_event_seq=event.seq,
                last_event_type=event.event_type,
                last_event_id=event.event_id
                or "cache-event-{0}".format(original_index + 1),
            )

    def status_for(self, tx_id: str, target_key: str) -> CacheStatus:
        entry = self._entries.get((tx_id, target_key))
        return entry.status if entry is not None else CacheStatus.UNKNOWN

    def entry_for(self, tx_id: str, target_key: str) -> Optional[CacheEntryView]:
        return self._entries.get((tx_id, target_key))

    def entries(self) -> List[CacheEntryView]:
        return [self._entries[key] for key in sorted(self._entries)]
