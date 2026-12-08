"""Structured output records produced by the catalog lock analyzer."""

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

SIMULATION_NOTICE = (
    "All catalog, database, relation, lock, wait-edge and cache state is "
    "simulated offline input; no real database lock is inspected, held or "
    "modified and no DDL is executed."
)

# Recovery action priorities (lower number runs first).
PRIORITY_ABORT = 10
PRIORITY_REFRESH_CACHE = 20
PRIORITY_RETRY_WAIT = 30


@dataclass
class OwnerRecord:
    lock_id: str
    owner: str
    mode: str
    lock_target_key: str
    overlap: str
    cross_database: bool
    lock_database_id: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "lock_id": self.lock_id,
            "owner": self.owner,
            "mode": self.mode,
            "lock_target": self.lock_target_key,
            "overlap": self.overlap,
            "cross_database": self.cross_database,
            "lock_database_id": self.lock_database_id,
        }


@dataclass
class TargetOwnership:
    target_key: str
    scope: str
    database_id: Optional[str]
    relation_id: Optional[str]
    owners: List[OwnerRecord] = field(default_factory=list)

    @property
    def real_owner_count(self) -> int:
        return len({owner.owner for owner in self.owners})

    def to_dict(self) -> Dict[str, Any]:
        return {
            "target": self.target_key,
            "scope": self.scope,
            "database_id": self.database_id,
            "relation_id": self.relation_id,
            "real_owner_count": self.real_owner_count,
            "owners": [owner.to_dict() for owner in self.owners],
        }


@dataclass
class BlockerRecord:
    lock_id: str
    owner: str
    mode: str
    lock_target_key: str
    overlap: str
    cross_database: bool
    cross_scope: Optional[str]
    lock_database_id: Optional[str]
    waiter_database_id: Optional[str]
    waiter_home_database_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "lock_id": self.lock_id,
            "owner": self.owner,
            "mode": self.mode,
            "lock_target": self.lock_target_key,
            "overlap": self.overlap,
            "cross_database": self.cross_database,
            "cross_scope": self.cross_scope,
            "lock_database_id": self.lock_database_id,
            "waiter_database_id": self.waiter_database_id,
            "waiter_home_database_id": self.waiter_home_database_id,
        }


@dataclass
class ResolvedEdgeRecord:
    edge_id: str
    waiter: str
    observed_blocker: Optional[str]
    observed_blocker_supported: bool
    target_key: str
    requested_mode: str
    kind: str
    from_mode: Optional[str]
    resolution: str
    cache_status: str
    cache_stale: bool
    cross_database: bool
    blockers: List[BlockerRecord] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "edge_id": self.edge_id,
            "waiter": self.waiter,
            "observed_blocker": self.observed_blocker,
            "observed_blocker_supported": self.observed_blocker_supported,
            "target": self.target_key,
            "requested_mode": self.requested_mode,
            "kind": self.kind,
            "from_mode": self.from_mode,
            "resolution": self.resolution,
            "cache_status": self.cache_status,
            "cache_stale": self.cache_stale,
            "cross_database": self.cross_database,
            "blockers": [blocker.to_dict() for blocker in self.blockers],
        }


@dataclass
class CycleLinkRecord:
    waiter: str
    blocker: str
    target_key: str
    requested_mode: str
    kind: str
    from_mode: Optional[str]
    cross_database: bool
    lock_ids: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "waiter": self.waiter,
            "blocker": self.blocker,
            "target": self.target_key,
            "requested_mode": self.requested_mode,
            "kind": self.kind,
            "from_mode": self.from_mode,
            "cross_database": self.cross_database,
            "lock_ids": list(self.lock_ids),
        }


@dataclass
class DeadlockCandidateRecord:
    candidate_id: str
    cycle: List[str]
    links: List[CycleLinkRecord]
    cross_database: bool
    escalation_involved: bool
    victim: str
    victim_reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "cycle": list(self.cycle),
            "length": len(self.cycle),
            "cross_database": self.cross_database,
            "escalation_involved": self.escalation_involved,
            "victim": self.victim,
            "victim_reason": self.victim_reason,
            "links": [link.to_dict() for link in self.links],
        }


@dataclass
class RecoveryActionRecord:
    action_id: str
    action_type: str
    target_tx: Optional[str]
    target_key: Optional[str]
    priority: int
    reason: str
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action_id": self.action_id,
            "action_type": self.action_type,
            "target_tx": self.target_tx,
            "target": self.target_key,
            "priority": self.priority,
            "reason": self.reason,
            "detail": dict(self.detail),
        }


@dataclass
class TransactionRecord:
    tx_id: str
    database_id: Optional[str]
    priority: int
    started_seq: int
    state: str
    status: str
    continuable: bool
    ready_now: bool
    in_deadlock: bool
    real_blockers: List[str]
    chain_roots: List[str]
    reaches_deadlock: bool
    stale_cache_targets: List[str]
    grantable_edge_ids: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tx_id": self.tx_id,
            "database_id": self.database_id,
            "priority": self.priority,
            "started_seq": self.started_seq,
            "state": self.state,
            "status": self.status,
            "continuable": self.continuable,
            "ready_now": self.ready_now,
            "in_deadlock": self.in_deadlock,
            "real_blockers": list(self.real_blockers),
            "chain_roots": list(self.chain_roots),
            "reaches_deadlock": self.reaches_deadlock,
            "stale_cache_targets": list(self.stale_cache_targets),
            "grantable_edge_ids": list(self.grantable_edge_ids),
        }


@dataclass
class AnalysisReport:
    description: Optional[str]
    victim_policy: str
    summary: Dict[str, int]
    target_owners: List[TargetOwnership]
    wait_edges: List[ResolvedEdgeRecord]
    wait_graph: Dict[str, List[str]]
    deadlock_candidates: List[DeadlockCandidateRecord]
    transactions: List[TransactionRecord]
    continuable_transactions: List[str]
    blocked_transactions: List[str]
    recovery_actions: List[RecoveryActionRecord]
    warnings: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "simulation_notice": SIMULATION_NOTICE,
            "description": self.description,
            "victim_policy": self.victim_policy,
            "summary": dict(self.summary),
            "target_owners": [item.to_dict() for item in self.target_owners],
            "wait_edges": [item.to_dict() for item in self.wait_edges],
            "wait_graph": {key: list(value) for key, value in self.wait_graph.items()},
            "deadlock_candidates": [item.to_dict() for item in self.deadlock_candidates],
            "transactions": [item.to_dict() for item in self.transactions],
            "continuable_transactions": list(self.continuable_transactions),
            "blocked_transactions": list(self.blocked_transactions),
            "recovery_actions": [item.to_dict() for item in self.recovery_actions],
            "warnings": list(self.warnings),
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(
            self.to_dict(), ensure_ascii=False, indent=indent, sort_keys=False
        )
