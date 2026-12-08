"""Unit-level semantics: targets, cache replay, hierarchy, cycles, API."""

import io
import json
import sys
import unittest

from catalog_lock_validator import (
    CacheEvent,
    CacheStatus,
    CatalogLockAnalyzer,
    Database,
    EventType,
    Lock,
    LockMode,
    LockScope,
    Relation,
    Scenario,
    Target,
    Transaction,
    WaitEdge,
    analyze_dict,
)
from catalog_lock_validator.cache import CacheView
from catalog_lock_validator.cli import load_scenario


def run(scenario):
    return CatalogLockAnalyzer(scenario).analyze()


class TargetParsingTests(unittest.TestCase):
    def test_parse_string_target_keys(self):
        self.assertEqual(Target.parse("global").scope, LockScope.GLOBAL)
        self.assertEqual(Target.parse("catalog:global").key, "global")
        db_target = Target.parse("database:db1")
        self.assertEqual(db_target.scope, LockScope.DATABASE)
        self.assertEqual(db_target.database_id, "db1")
        rel_target = Target.parse("relation:db1:rel1")
        self.assertEqual(rel_target.scope, LockScope.RELATION)
        self.assertEqual(rel_target.database_id, "db1")
        self.assertEqual(rel_target.relation_id, "rel1")

    def test_parse_dict_target_with_aliases(self):
        self.assertEqual(Target.parse({"scope": "global"}).key, "global")
        rel = Target.parse(
            {"scope": "relation", "db": "db1", "relation": "rel1"}
        )
        self.assertEqual(rel.key, "relation:db1:rel1")

    def test_parse_unknown_string_raises(self):
        with self.assertRaises(ValueError):
            Target.parse("not-a-catalog-target")

    def test_overlap_tree_semantics(self):
        global_target = Target.global_catalog()
        db_target = Target.database_catalog("db1")
        rel_target = Target.relation_catalog("db1", "rel1")
        other_rel = Target.relation_catalog("db2", "rel2")
        self.assertTrue(global_target.overlaps(rel_target))
        self.assertTrue(db_target.overlaps(rel_target))
        self.assertTrue(rel_target.overlaps(global_target))
        self.assertFalse(db_target.overlaps(Target.database_catalog("db2")))
        self.assertFalse(rel_target.overlaps(other_rel))
        self.assertEqual(rel_target.overlap_kind(db_target), "descendant")
        self.assertEqual(db_target.overlap_kind(rel_target), "ancestor")
        self.assertEqual(rel_target.overlap_kind(other_rel), "disjoint")


class CacheReplayTests(unittest.TestCase):
    def test_invalidate_resets_to_unknown_and_edge_is_grantable(self):
        scenario = Scenario(
            databases=[Database("db1")],
            transactions=[Transaction("tx1")],
            locks=[],
            wait_edges=[
                WaitEdge(
                    "edge1", "tx1", Target.global_catalog(),
                    LockMode.ACCESS_EXCLUSIVE,
                )
            ],
            cache_events=[
                CacheEvent("c1", "tx1", Target.global_catalog(),
                           EventType.CACHE_LOCKED, seq=1),
                CacheEvent("c2", "tx1", Target.global_catalog(),
                           EventType.CACHE_INVALIDATE, seq=2),
            ],
        )
        report = run(scenario)
        edge = report.wait_edges[0]
        self.assertEqual(edge.cache_status, "unknown")
        self.assertFalse(edge.cache_stale)
        self.assertEqual(edge.resolution, "grantable")
        self.assertTrue(
            any(
                action.action_type == "RETRY_WAIT"
                for action in report.recovery_actions
            )
        )
        self.assertEqual(report.transactions[0].status, "grantable")
        self.assertTrue(report.transactions[0].ready_now)

    def test_events_replayed_by_seq_not_list_order(self):
        view = CacheView(
            [
                CacheEvent(
                    "late-lock", "tx1", Target.global_catalog(),
                    EventType.CACHE_LOCKED, seq=5,
                ),
                CacheEvent(
                    "early-unlock", "tx1", Target.global_catalog(),
                    EventType.CACHE_UNLOCKED, seq=1,
                ),
            ]
        )
        self.assertEqual(
            view.status_for("tx1", "global"), CacheStatus.UNAVAILABLE
        )

    def test_unlocked_then_locked_ends_unavailable(self):
        view = CacheView(
            [
                CacheEvent("u", "tx1", Target.global_catalog(),
                           EventType.CACHE_UNLOCKED, seq=1),
                CacheEvent("l", "tx1", Target.global_catalog(),
                           EventType.CACHE_LOCKED, seq=2),
            ]
        )
        self.assertEqual(
            view.status_for("tx1", "global"), CacheStatus.UNAVAILABLE
        )


class HierarchyAndGraphTests(unittest.TestCase):
    def test_database_lock_covers_relation_request_in_same_db(self):
        scenario = Scenario(
            databases=[Database("db1")],
            relations=[Relation("rel1", "db1")],
            transactions=[
                Transaction("holder", database_id="db1"),
                Transaction("waiter", database_id="db1"),
            ],
            locks=[
                Lock(
                    "ldb", Target.database_catalog("db1"), LockMode.SHARE,
                    owner="holder",
                ),
            ],
            wait_edges=[
                WaitEdge(
                    "e1", "waiter",
                    Target.relation_catalog("db1", "rel1"),
                    LockMode.EXCLUSIVE,
                )
            ],
        )
        edge = run(scenario).wait_edges[0]
        self.assertEqual(edge.resolution, "real_wait")
        self.assertEqual(len(edge.blockers), 1)
        blocker = edge.blockers[0]
        self.assertEqual(blocker.owner, "holder")
        self.assertEqual(blocker.overlap, "lock_ancestor_of_request")
        self.assertFalse(blocker.cross_database)
        self.assertIsNone(blocker.cross_scope)

    def test_disjoint_database_locks_do_not_block(self):
        scenario = Scenario(
            databases=[Database("db1"), Database("db2")],
            relations=[Relation("rel1", "db1"), Relation("rel2", "db2")],
            transactions=[
                Transaction("holder", database_id="db2"),
                Transaction("waiter", database_id="db1"),
            ],
            locks=[
                Lock(
                    "l2",
                    Target.relation_catalog("db2", "rel2"),
                    LockMode.ACCESS_EXCLUSIVE,
                    owner="holder",
                ),
            ],
            wait_edges=[
                WaitEdge(
                    "e1", "waiter",
                    Target.relation_catalog("db1", "rel1"),
                    LockMode.ACCESS_EXCLUSIVE,
                )
            ],
        )
        report = run(scenario)
        self.assertEqual(report.wait_edges[0].resolution, "grantable")
        self.assertEqual(report.wait_edges[0].blockers, [])
        self.assertEqual(report.wait_graph["waiter"], [])

    def test_multiple_locks_same_owner_dedupe_graph_edge(self):
        scenario = Scenario(
            databases=[Database("db1")],
            relations=[Relation("rel1", "db1")],
            transactions=[
                Transaction("holder", database_id="db1"),
                Transaction("waiter", database_id="db1"),
            ],
            locks=[
                Lock(
                    "l-rel",
                    Target.relation_catalog("db1", "rel1"),
                    LockMode.SHARE, owner="holder", acquired_seq=1,
                ),
                Lock(
                    "l-db",
                    Target.database_catalog("db1"),
                    LockMode.SHARE, owner="holder", acquired_seq=2,
                ),
            ],
            wait_edges=[
                WaitEdge(
                    "e1", "waiter",
                    Target.relation_catalog("db1", "rel1"),
                    LockMode.ACCESS_EXCLUSIVE,
                )
            ],
        )
        report = run(scenario)
        edge = report.wait_edges[0]
        self.assertEqual(len(edge.blockers), 2)
        self.assertEqual(report.wait_graph["waiter"], ["holder"])
        holder = next(tx for tx in report.transactions if tx.tx_id == "holder")
        self.assertEqual(holder.status, "runnable")
        self.assertTrue(holder.continuable)

    def test_unavailable_cache_with_real_blocker_is_not_stale(self):
        scenario = Scenario(
            databases=[Database("db1")],
            transactions=[
                Transaction("holder", database_id="db1"),
                Transaction("waiter", database_id="db1"),
            ],
            locks=[
                Lock(
                    "lg", Target.global_catalog(),
                    LockMode.ACCESS_EXCLUSIVE, owner="holder",
                ),
            ],
            wait_edges=[
                WaitEdge(
                    "e1", "waiter", Target.global_catalog(),
                    LockMode.ACCESS_EXCLUSIVE, blocker="holder",
                )
            ],
            cache_events=[
                CacheEvent(
                    "c1", "waiter", Target.global_catalog(),
                    EventType.CACHE_LOCKED, seq=1,
                ),
            ],
        )
        report = run(scenario)
        edge = report.wait_edges[0]
        self.assertEqual(edge.cache_status, "unavailable")
        self.assertFalse(edge.cache_stale)
        self.assertEqual(edge.resolution, "real_wait")
        self.assertTrue(edge.observed_blocker_supported)
        waiter = next(tx for tx in report.transactions if tx.tx_id == "waiter")
        self.assertEqual(waiter.status, "blocked")
        self.assertEqual(waiter.real_blockers, ["holder"])


def build_three_node_cycle():
    return Scenario(
        databases=[Database("db1")],
        relations=[
            Relation("r1", "db1"),
            Relation("r2", "db1"),
            Relation("r3", "db1"),
        ],
        transactions=[
            Transaction("tx_a", database_id="db1", started_seq=1),
            Transaction("tx_b", database_id="db1", started_seq=2),
            Transaction("tx_c", database_id="db1", started_seq=3),
        ],
        locks=[
            Lock("lock-b-r1", Target.relation_catalog("db1", "r1"),
                 LockMode.EXCLUSIVE, owner="tx_b", acquired_seq=1),
            Lock("lock-c-r2", Target.relation_catalog("db1", "r2"),
                 LockMode.EXCLUSIVE, owner="tx_c", acquired_seq=2),
            Lock("lock-a-r3", Target.relation_catalog("db1", "r3"),
                 LockMode.EXCLUSIVE, owner="tx_a", acquired_seq=3),
        ],
        wait_edges=[
            WaitEdge("ea", "tx_a", Target.relation_catalog("db1", "r1"),
                     LockMode.EXCLUSIVE, seq=10),
            WaitEdge("eb", "tx_b", Target.relation_catalog("db1", "r2"),
                     LockMode.EXCLUSIVE, seq=11),
            WaitEdge("ec", "tx_c", Target.relation_catalog("db1", "r3"),
                     LockMode.EXCLUSIVE, seq=12),
        ],
    )


class ThreeNodeCycleTests(unittest.TestCase):
    def test_canonical_cycle_and_youngest_victim(self):
        report = run(build_three_node_cycle())
        self.assertEqual(len(report.deadlock_candidates), 1)
        candidate = report.deadlock_candidates[0]
        self.assertEqual(candidate.cycle, ["tx_a", "tx_b", "tx_c"])
        self.assertFalse(candidate.cross_database)
        self.assertFalse(candidate.escalation_involved)
        self.assertEqual(candidate.victim, "tx_c")
        abort = [
            action
            for action in report.recovery_actions
            if action.action_type == "ABORT_TRANSACTION"
        ]
        self.assertEqual(len(abort), 1)
        self.assertEqual(abort[0].target_tx, "tx_c")
        self.assertEqual(report.continuable_transactions, [])
        self.assertEqual(report.blocked_transactions, [])
        for tx_id in ("tx_a", "tx_b", "tx_c"):
            tx = next(item for item in report.transactions if item.tx_id == tx_id)
            self.assertEqual(tx.status, "deadlocked")
            self.assertTrue(tx.in_deadlock)

    def test_independent_waiter_reaches_cycle(self):
        scenario = build_three_node_cycle()
        scenario.transactions.append(
            Transaction("tx_d", database_id="db1", started_seq=4)
        )
        # tx_d waits on r2, which is held by tx_c that belongs to the cycle.
        scenario.wait_edges.append(
            WaitEdge("ed", "tx_d", Target.relation_catalog("db1", "r2"),
                     LockMode.EXCLUSIVE, seq=13)
        )
        report = run(scenario)
        tx_d = next(tx for tx in report.transactions if tx.tx_id == "tx_d")
        self.assertEqual(tx_d.status, "blocked")
        self.assertEqual(tx_d.real_blockers, ["tx_c"])
        self.assertTrue(tx_d.reaches_deadlock)
        # The chain enters the cycle and has no terminal lock-holder root.
        self.assertEqual(tx_d.chain_roots, [])
        # The cycle candidate is unchanged.
        self.assertEqual(
            report.deadlock_candidates[0].cycle, ["tx_a", "tx_b", "tx_c"]
        )


class ReportAndApiTests(unittest.TestCase):
    def test_report_dict_is_json_serializable_with_notice(self):
        report = run(build_three_node_cycle())
        payload = report.to_dict()
        encoded = json.dumps(payload, ensure_ascii=False)
        self.assertIn("simulated", payload["simulation_notice"].lower())
        round_trip = json.loads(report.to_json())
        self.assertEqual(
            round_trip["deadlock_candidates"][0]["cycle"],
            ["tx_a", "tx_b", "tx_c"],
        )
        self.assertTrue(encoded)

    def test_analyze_dict_policy_override(self):
        data = {
            "databases": [{"database_id": "db1"}],
            "relations": [{"relation_id": "r1", "database_id": "db1"}],
            "transactions": [
                {"tx_id": "tx_a", "database_id": "db1",
                 "priority": 100, "started_seq": 1},
                {"tx_id": "tx_b", "database_id": "db1",
                 "priority": 100, "started_seq": 2},
            ],
            "locks": [
                {"lock_id": "la", "target": "relation:db1:r1",
                 "mode": "share", "owner": "tx_a"},
                {"lock_id": "lb", "target": "relation:db1:r1",
                 "mode": "share", "owner": "tx_b"},
            ],
            "wait_edges": [
                {"edge_id": "ea", "waiter": "tx_a",
                 "target": "relation:db1:r1", "mode": "exclusive",
                 "kind": "escalation", "from_mode": "share"},
                {"edge_id": "eb", "waiter": "tx_b",
                 "target": "relation:db1:r1", "mode": "exclusive",
                 "kind": "escalation", "from_mode": "share"},
            ],
        }
        oldest = analyze_dict(data, victim_policy="oldest")
        self.assertEqual(oldest.deadlock_candidates[0].victim, "tx_a")
        default = analyze_dict(data)
        self.assertEqual(default.deadlock_candidates[0].victim, "tx_b")

    def test_action_ids_sequential_and_priority_ordered(self):
        scenario = Scenario(
            databases=[Database("db1")],
            transactions=[
                Transaction("t1", started_seq=1),
                Transaction("t2", started_seq=2),
            ],
            locks=[],
            wait_edges=[
                WaitEdge("e1", "t1", Target.global_catalog(),
                         LockMode.ACCESS_EXCLUSIVE, seq=10),
                WaitEdge("e2", "t2", Target.global_catalog(),
                         LockMode.ACCESS_EXCLUSIVE, seq=11),
            ],
            cache_events=[
                CacheEvent("c1", "t1", Target.global_catalog(),
                           EventType.CACHE_LOCKED, seq=1),
                CacheEvent("c2", "t2", Target.global_catalog(),
                           EventType.CACHE_LOCKED, seq=1),
            ],
        )
        actions = run(scenario).recovery_actions
        self.assertEqual(
            [action.action_id for action in actions], ["ACT-001", "ACT-002"]
        )
        self.assertEqual(
            [action.target_tx for action in actions], ["t1", "t2"]
        )
        priorities = [action.priority for action in actions]
        self.assertEqual(priorities, sorted(priorities))
        self.assertTrue(
            all(
                action.action_type == "REFRESH_CACHE"
                for action in actions
            )
        )

    def test_load_scenario_from_stdin(self):
        payload = json.dumps(
            {
                "databases": [{"database_id": "db1"}],
                "transactions": [{"tx_id": "tx1"}],
                "wait_edges": [
                    {"waiter": "tx1", "target": "global",
                     "mode": "access_share"}
                ],
            }
        )
        original_stdin = sys.stdin
        sys.stdin = io.StringIO(payload)
        try:
            scenario = load_scenario("-")
        finally:
            sys.stdin = original_stdin
        self.assertEqual(len(scenario.wait_edges), 1)
        self.assertEqual(scenario.wait_edges[0].target.key, "global")
        self.assertEqual(scenario.wait_edges[0].mode, LockMode.ACCESS_SHARE)

    def test_unknown_reference_produces_warning(self):
        scenario = Scenario(
            databases=[Database("db1")],
            relations=[Relation("r1", "db_missing")],
            transactions=[Transaction("tx1")],
            locks=[
                Lock("l1", Target.global_catalog(), LockMode.ACCESS_SHARE,
                     owner="ghost_tx"),
            ],
        )
        analyzer = CatalogLockAnalyzer(scenario)
        report = analyzer.analyze()
        joined = "\n".join(report.warnings)
        self.assertIn("db_missing", joined)
        self.assertIn("ghost_tx", joined)


if __name__ == "__main__":
    unittest.main()
