"""Input domain model for the simulated catalog lock validator.

The six offline input families from the task are represented here:

* :class:`Lock`        - currently held catalog locks (authoritative snapshot)
* :class:`Database`     - databases sharing the global catalog
* :class:`Relation`     - relations living inside a database
* :class:`Transaction`  - transactions that hold locks or wait
* :class:`WaitEdge`     - observed wait-for / lock-escalation requests
* :class:`CacheEvent`    - per-transaction catalog cache mutations

The module targets Python 3.8.2: only ``typing`` imports and dataclasses are
used (no PEP 604 ``X | Y`` annotations and no 3.9+ standard-library APIs).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Union


class LockScope(str, Enum):
    """Hierarchy level of a catalog target."""

    GLOBAL = "global"
    DATABASE = "database"
    RELATION = "relation"


class LockMode(str, Enum):
    """PostgreSQL-style catalog lock modes, ordered weakest to strongest."""

    ACCESS_SHARE = "access_share"
    ROW_SHARE = "row_share"
    ROW_EXCLUSIVE = "row_exclusive"
    SHARE_UPDATE_EXCLUSIVE = "share_update_exclusive"
    SHARE = "share"
    SHARE_ROW_EXCLUSIVE = "share_row_exclusive"
    EXCLUSIVE = "exclusive"
    ACCESS_EXCLUSIVE = "access_exclusive"


class EdgeKind(str, Enum):
    """A wait edge is either a plain request or an in-place escalation."""

    WAIT = "wait"
    ESCALATION = "escalation"


class CacheStatus(str, Enum):
    """Replayed cache view for one transaction/target pair."""

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


class EventType(str, Enum):
    """Catalog cache event kinds.

    ``cache_locked`` marks an entry unavailable (the cache believes a lock is
    held). ``cache_unlocked`` marks it available again. ``cache_invalidate``
    drops the cached state and replays as ``unknown``.
    """

    CACHE_LOCKED = "cache_locked"
    CACHE_UNLOCKED = "cache_unlocked"
    CACHE_INVALIDATE = "cache_invalidate"


def coerce_enum(value: Any, enum_type: type, default: Optional[Enum] = None) -> Optional[Enum]:
    """Coerce a string/Enum to ``enum_type`` with an optional fallback."""
    if value is None:
        return default
    if isinstance(value, enum_type):
        return value
    try:
        return enum_type(str(value))
    except ValueError:
        if default is not None:
            return default
        raise


@dataclass(frozen=True)
class Target:
    """A catalog node in the ``global -> database -> relation`` tree."""

    scope: LockScope
    database_id: Optional[str] = None
    relation_id: Optional[str] = None

    @property
    def key(self) -> str:
        """Stable string key used in reports and cache keys."""
        if self.scope is LockScope.GLOBAL:
            return "global"
        if self.scope is LockScope.DATABASE:
            return "database:{0}".format(self.database_id)
        return "relation:{0}:{1}".format(self.database_id, self.relation_id)

    @property
    def label(self) -> str:
        return self.key

    @property
    def database(self) -> Optional[str]:
        """Owning database; ``None`` for the shared global catalog."""
        return self.database_id

    @classmethod
    def global_catalog(cls) -> "Target":
        return cls(scope=LockScope.GLOBAL)

    @classmethod
    def database_catalog(cls, database_id: str) -> "Target":
        return cls(scope=LockScope.DATABASE, database_id=str(database_id))

    @classmethod
    def relation_catalog(cls, database_id: str, relation_id: str) -> "Target":
        return cls(
            scope=LockScope.RELATION,
            database_id=str(database_id),
            relation_id=str(relation_id),
        )

    @classmethod
    def parse(cls, raw: Union["Target", str, Dict[str, Any]]) -> "Target":
        """Parse a target from a :class:`Target`, a dict or a string key."""
        if isinstance(raw, Target):
            return raw
        if isinstance(raw, dict):
            scope = coerce_enum(raw.get("scope"), LockScope)
            if scope is None:
                raise ValueError("Target dict requires a 'scope' field: {0!r}".format(raw))
            return cls(
                scope=scope,  # type: ignore[arg-type]
                database_id=raw.get("database_id") or raw.get("db"),
                relation_id=raw.get("relation_id") or raw.get("relation"),
            )

        text = str(raw).strip()
        if text.startswith("catalog:"):
            text = text[len("catalog:"):]
        if text in ("global", "catalog"):
            return cls.global_catalog()

        parts = text.split(":")
        if parts[0] == "database" and len(parts) >= 2 and parts[1]:
            return cls.database_catalog(parts[1])
        if parts[0] == "relation" and len(parts) >= 3 and parts[1] and parts[2]:
            return cls.relation_catalog(parts[1], parts[2])
        raise ValueError("Cannot parse catalog target: {0!r}".format(raw))

    def is_ancestor_of(self, other: "Target") -> bool:
        """True when this target is a strict ancestor catalog node."""
        if self.key == other.key:
            return False
        if self.scope is LockScope.GLOBAL and other.scope is not LockScope.GLOBAL:
            return True
        if (
            self.scope is LockScope.DATABASE
            and other.scope is LockScope.RELATION
            and self.database_id == other.database_id
        ):
            return True
        return False

    def overlaps(self, other: "Target") -> bool:
        """Two targets interact when their catalog subtrees intersect.

        A lock on a coarse catalog node covers every node beneath it, and a
        coarse request conflicts with fine-grained locks held beneath it.
        Disjoint database subtrees never overlap; only the global catalog
        couples different databases.
        """
        if self.key == other.key:
            return True
        return self.is_ancestor_of(other) or other.is_ancestor_of(self)

    def overlap_kind(self, other: "Target") -> str:
        """Structural relation of ``self`` to ``other``."""
        if self.key == other.key:
            return "same"
        if self.is_ancestor_of(other):
            return "ancestor"
        if other.is_ancestor_of(self):
            return "descendant"
        return "disjoint"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scope": self.scope.value,
            "key": self.key,
            "database_id": self.database_id,
            "relation_id": self.relation_id,
        }


@dataclass
class Database:
    database_id: str
    name: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Database":
        return cls(database_id=str(data["database_id"]), name=data.get("name"))

    def to_dict(self) -> Dict[str, Any]:
        return {"database_id": self.database_id, "name": self.name}


@dataclass
class Relation:
    relation_id: str
    database_id: str
    name: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Relation":
        return cls(
            relation_id=str(data["relation_id"]),
            database_id=str(data["database_id"]),
            name=data.get("name"),
        )

    def target(self) -> Target:
        return Target.relation_catalog(self.database_id, self.relation_id)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "relation_id": self.relation_id,
            "database_id": self.database_id,
            "name": self.name,
        }


@dataclass
class Transaction:
    tx_id: str
    database_id: Optional[str] = None
    #: Lower priority value means "less important" and preferred victim.
    priority: int = 100
    #: Monotonic start order; larger means younger.
    started_seq: int = 0
    state: str = "active"

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Transaction":
        return cls(
            tx_id=str(data["tx_id"]),
            database_id=data.get("database_id"),
            priority=int(data.get("priority", 100)),
            started_seq=int(data.get("started_seq", 0)),
            state=str(data.get("state", "active")),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tx_id": self.tx_id,
            "database_id": self.database_id,
            "priority": self.priority,
            "started_seq": self.started_seq,
            "state": self.state,
        }


@dataclass
class Lock:
    lock_id: str
    target: Target
    mode: LockMode
    owner: str
    acquired_seq: int = 0

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Lock":
        mode = coerce_enum(data.get("mode", LockMode.ACCESS_SHARE.value), LockMode)
        return cls(
            lock_id=str(data["lock_id"]),
            target=Target.parse(data["target"]),
            mode=mode,  # type: ignore[arg-type]
            owner=str(data["owner"]),
            acquired_seq=int(data.get("acquired_seq", 0)),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "lock_id": self.lock_id,
            "target": self.target.to_dict(),
            "mode": self.mode.value,
            "owner": self.owner,
            "acquired_seq": self.acquired_seq,
        }


@dataclass
class WaitEdge:
    """One observed pending request / wait-for edge.

    ``blocker`` is the lock manager's observed guess at the blocker and may be
    stale (for example after a global lock was released). The analyzer always
    re-derives the real blockers from the authoritative :class:`Lock` rows.
    """

    edge_id: str
    waiter: str
    target: Target
    mode: LockMode
    blocker: Optional[str] = None
    kind: EdgeKind = EdgeKind.WAIT
    from_mode: Optional[LockMode] = None
    seq: int = 0

    @classmethod
    def from_dict(cls, data: Dict[str, Any], index: int = 0) -> "WaitEdge":
        kind = coerce_enum(data.get("kind", EdgeKind.WAIT.value), EdgeKind)
        from_mode = None
        if data.get("from_mode") is not None:
            from_mode = coerce_enum(data["from_mode"], LockMode)
        mode = coerce_enum(
            data.get("mode", LockMode.ACCESS_EXCLUSIVE.value), LockMode
        )
        return cls(
            edge_id=str(data.get("edge_id") or "edge-{0}".format(index + 1)),
            waiter=str(data["waiter"]),
            target=Target.parse(data["target"]),
            mode=mode,  # type: ignore[arg-type]
            blocker=data.get("blocker"),
            kind=kind,  # type: ignore[arg-type]
            from_mode=from_mode,  # type: ignore[arg-type]
            seq=int(data.get("seq", index)),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "edge_id": self.edge_id,
            "waiter": self.waiter,
            "blocker": self.blocker,
            "target": self.target.to_dict(),
            "mode": self.mode.value,
            "kind": self.kind.value,
            "from_mode": self.from_mode.value if self.from_mode else None,
            "seq": self.seq,
        }


@dataclass
class CacheEvent:
    event_id: Optional[str]
    tx_id: str
    target: Target
    event_type: EventType
    seq: int = 0

    @classmethod
    def from_dict(cls, data: Dict[str, Any], index: int = 0) -> "CacheEvent":
        event_type = coerce_enum(
            data.get("event_type", EventType.CACHE_LOCKED.value), EventType
        )
        return cls(
            event_id=data.get("event_id") or "cache-event-{0}".format(index + 1),
            tx_id=str(data["tx_id"]),
            target=Target.parse(data["target"]),
            event_type=event_type,  # type: ignore[arg-type]
            seq=int(data.get("seq", index)),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "tx_id": self.tx_id,
            "target": self.target.to_dict(),
            "event_type": self.event_type.value,
            "seq": self.seq,
        }


@dataclass
class Scenario:
    """Complete simulated snapshot fed to the analyzer."""

    databases: List[Database] = field(default_factory=list)
    relations: List[Relation] = field(default_factory=list)
    transactions: List[Transaction] = field(default_factory=list)
    locks: List[Lock] = field(default_factory=list)
    wait_edges: List[WaitEdge] = field(default_factory=list)
    cache_events: List[CacheEvent] = field(default_factory=list)
    victim_policy: str = "lowest_priority_youngest"
    description: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Scenario":
        if not isinstance(data, dict):
            raise ValueError("Scenario must be a JSON object")
        return cls(
            databases=[Database.from_dict(item) for item in data.get("databases", [])],
            relations=[Relation.from_dict(item) for item in data.get("relations", [])],
            transactions=[
                Transaction.from_dict(item) for item in data.get("transactions", [])
            ],
            locks=[Lock.from_dict(item) for item in data.get("locks", [])],
            wait_edges=[
                WaitEdge.from_dict(item, index)
                for index, item in enumerate(data.get("wait_edges", []))
            ],
            cache_events=[
                CacheEvent.from_dict(item, index)
                for index, item in enumerate(data.get("cache_events", []))
            ],
            victim_policy=str(data.get("victim_policy", "lowest_priority_youngest")),
            description=data.get("description"),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "description": self.description,
            "victim_policy": self.victim_policy,
            "databases": [item.to_dict() for item in self.databases],
            "relations": [item.to_dict() for item in self.relations],
            "transactions": [item.to_dict() for item in self.transactions],
            "locks": [item.to_dict() for item in self.locks],
            "wait_edges": [item.to_dict() for item in self.wait_edges],
            "cache_events": [item.to_dict() for item in self.cache_events],
        }
