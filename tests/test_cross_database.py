"""Cross-database wait chains mediated by the shared global catalog.

Coverage required by the task:

* a global catalog lock as an ancestor covering relations in two databases
  produces legitimate cross-database waits whose chain root is the holder
  (no false deadlock);
* a cycle spanning the global/database/relation hierarchy and two databases
  combined with lock escalation is detected with the right links, victim and
  recovery action.
"""

import json
import unittest
from pathlib import Path

from catalog_lock_validator import (
    CatalogLockAnalyzer,
    Database,
    Lock,
    LockMode,
    Relation,
    Scenario,
    Target,
    Transaction,
    WaitEdge,
    analyze_dict,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def legitimate_cross_database_wait() -> Scenario:
    return Scenario(
        description="global AE lock blocks DDL in two databases",
        databases=[
            Database("db_alpha", "alpha"),
            Database("db_beta", "beta"),
        ],
        relations=[
            Relation("rel_alpha", "db_alpha", "alpha_table"),
            Relation("rel_beta", "db_beta", "beta_table"),
        ],
        transactions=[
            Transaction("tx_global_owner", database_id="db_alpha",
                       priority=100, started_seq=1),
            Transaction("tx_ddl_alpha", database_id="db_alpha",
                       priority=100, started_seq=2),
            Transaction("tx_ddl_beta", database_id="db_beta",
                       priority=100, started_seq=3),
        ],
        locks=[
            Lock(
                "lock_global_ae",
                Target.global_catalog(),
                LockMode.ACCESS_EXCLUSIVE,
                owner="tx_global_owner",
                acquired_seq=1,
            ),
        ],
        wait_edges=[
            WaitEdge(
                "wait-alpha",
                "tx_ddl_alpha",
                Target.relation_catalog("db_alpha", "rel_alpha"),
                LockMode.ACCESS_EXCLUSIVE,
                seq=10,
            ),
            WaitEdge(
                "wait-beta",
                "tx_ddl_beta",
                Target.relation_catalog("db_beta", "rel_beta"),
                LockMode.ACCESS_EXCLUSIVE,
                seq=11,
            ),
        ],
    )


class LegitimateCrossDatabaseWaitTests(unittest.TestCase):
    def setUp(self):
        self.report = CatalogLockAnalyzer(
            legitimate_cross_database_wait()
        ).analyze()

    def test_global_lock_is_real_owner_of_both_database_relations(self):
        for relation_key in (
            "relation:db_alpha:rel_alpha",
            "relation:db_beta:rel_beta",
        ):
            ownership = next(
                item
                for item in self.report.target_owners
                if item.target_key == relation_key
            )
            self.assertEqual(ownership.real_owner_count, 1)
            owner = ownership.owners[0]
            self.assertEqual(owner.lock_id, "lock_global_ae")
            self.assertEqual(owner.owner, "tx_global_owner")
            self.assertEqual(owner.overlap, "ancestor_coverage")
            self.assertTrue(owner.cross_database)
            self.assertIsNone(owner.lock_database_id)

    def test_beta_wait_is_cross_database_via_global_catalog(self):
        beta_edge = next(
            edge for edge in self.report.wait_edges if edge.edge_id == "wait-beta"
        )
        self.assertEqual(beta_edge.resolution, "real_wait")
        self.assertTrue(beta_edge.cross_database)
        self.assertEqual(len(beta_edge.blockers), 1)
        blocker = beta_edge.blockers[0]
        self.assertEqual(blocker.owner, "tx_global_owner")
        self.assertEqual(blocker.lock_id, "lock_global_ae")
        self.assertEqual(blocker.cross_scope, "global_catalog")
        self.assertEqual(blocker.overlap, "lock_ancestor_of_request")
        self.assertIsNone(blocker.lock_database_id)
        self.assertEqual(blocker.waiter_database_id, "db_beta")
        self.assertEqual(blocker.waiter_home_database_id, "db_beta")

    def test_alpha_wait_also_cross_database_even_owner_home_matches(self):
        alpha_edge = next(
            edge for edge in self.report.wait_edges if edge.edge_id == "wait-alpha"
        )
        self.assertTrue(alpha_edge.cross_database)
        self.assertEqual(alpha_edge.blockers[0].owner, "tx_global_owner")
        self.assertEqual(alpha_edge.blockers[0].cross_scope, "global_catalog")

    def test_chain_roots_at_holder_and_no_deadlock_or_actions(self):
        beta_tx = next(
            tx for tx in self.report.transactions if tx.tx_id == "tx_ddl_beta"
        )
        self.assertEqual(beta_tx.status, "blocked")
        self.assertEqual(beta_tx.real_blockers, ["tx_global_owner"])
        self.assertEqual(beta_tx.chain_roots, ["tx_global_owner"])
        self.assertFalse(beta_tx.in_deadlock)
        self.assertFalse(beta_tx.reaches_deadlock)
        self.assertFalse(beta_tx.continuable)

        owner_tx = next(
            tx for tx in self.report.transactions if tx.tx_id == "tx_global_owner"
        )
        self.assertEqual(owner_tx.status, "runnable")
        self.assertTrue(owner_tx.continuable)
        self.assertEqual(owner_tx.chain_roots, [])

        self.assertEqual(self.report.deadlock_candidates, [])
        self.assertEqual(self.report.recovery_actions, [])
        self.assertEqual(
            self.report.blocked_transactions,
            ["tx_ddl_alpha", "tx_ddl_beta"],
        )
        self.assertEqual(self.report.summary["cross_database_edges"], 2)
        self.assertEqual(self.report.summary["deadlock_candidates"], 0)

    def test_wait_graph_shape(self):
        self.assertEqual(
            self.report.wait_graph["tx_ddl_alpha"], ["tx_global_owner"]
        )
        self.assertEqual(
            self.report.wait_graph["tx_ddl_beta"], ["tx_global_owner"]
        )
        self.assertEqual(self.report.wait_graph["tx_global_owner"], [])


CROSS_DB_ESCALATION_CYCLE = {
    "description": "cross-database escalation cycle across hierarchy levels",
    "victim_policy": "lowest_priority_youngest",
    "databases": [
        {"database_id": "db_alpha", "name": "alpha"},
        {"database_id": "db_beta", "name": "beta"},
    ],
    "relations": [
        {"relation_id": "rel_alpha_catalog", "database_id": "db_alpha"},
        {"relation_id": "rel_beta_catalog", "database_id": "db_beta"},
    ],
    "transactions": [
        {"tx_id": "tx_alpha", "database_id": "db_alpha",
         "priority": 100, "started_seq": 1},
        {"tx_id": "tx_beta", "database_id": "db_beta",
         "priority": 100, "started_seq": 2},
    ],
    "locks": [
        {"lock_id": "lock_alpha_rel_share",
         "target": "relation:db_alpha:rel_alpha_catalog",
         "mode": "share", "owner": "tx_alpha", "acquired_seq": 10},
        {"lock_id": "lock_global_share",
         "target": "global",
         "mode": "share", "owner": "tx_beta", "acquired_seq": 11},
    ],
    "wait_edges": [
        {"edge_id": "escalate-alpha", "waiter": "tx_alpha",
         "target": "relation:db_alpha:rel_alpha_catalog",
         "mode": "exclusive", "kind": "escalation", "from_mode": "share",
         "seq": 20},
        {"edge_id": "request-beta-db-alpha", "waiter": "tx_beta",
         "target": "database:db_alpha",
         "mode": "exclusive", "kind": "wait", "seq": 21},
    ],
    "cache_events": [],
}


class CrossDatabaseEscalationCycleTests(unittest.TestCase):
    def setUp(self):
        self.report = analyze_dict(CROSS_DB_ESCALATION_CYCLE)

    def test_exactly_one_cycle_spanning_levels_and_databases(self):
        self.assertEqual(len(self.report.deadlock_candidates), 1)
        candidate = self.report.deadlock_candidates[0]
        self.assertEqual(candidate.candidate_id, "DL-001")
        self.assertEqual(candidate.cycle, ["tx_alpha", "tx_beta"])
        self.assertEqual(len(candidate.cycle), 2)
        self.assertTrue(candidate.cross_database)
        self.assertTrue(candidate.escalation_involved)

    def test_cycle_links_carry_target_modes_and_lock_ids(self):
        candidate = self.report.deadlock_candidates[0]
        links = {(link.waiter, link.blocker): link for link in candidate.links}

        alpha_to_beta = links[("tx_alpha", "tx_beta")]
        self.assertEqual(alpha_to_beta.kind, "escalation")
        self.assertEqual(alpha_to_beta.from_mode, "share")
        self.assertEqual(alpha_to_beta.requested_mode, "exclusive")
        self.assertTrue(alpha_to_beta.cross_database)
        self.assertEqual(
            alpha_to_beta.target_key,
            "relation:db_alpha:rel_alpha_catalog",
        )
        self.assertEqual(alpha_to_beta.lock_ids, ["lock_global_share"])

        beta_to_alpha = links[("tx_beta", "tx_alpha")]
        self.assertEqual(beta_to_alpha.kind, "wait")
        self.assertIsNone(beta_to_alpha.from_mode)
        self.assertTrue(beta_to_alpha.cross_database)
        self.assertEqual(beta_to_alpha.target_key, "database:db_alpha")
        self.assertEqual(beta_to_alpha.lock_ids, ["lock_alpha_rel_share"])

    def test_database_level_cross_scope_is_database_boundary(self):
        beta_edge = next(
            edge
            for edge in self.report.wait_edges
            if edge.edge_id == "request-beta-db-alpha"
        )
        blocker = beta_edge.blockers[0]
        self.assertEqual(blocker.owner, "tx_alpha")
        self.assertEqual(blocker.cross_scope, "database")
        self.assertEqual(blocker.overlap, "lock_descendant_of_request")

    def test_default_victim_is_younger_tx_beta_with_abort_action(self):
        candidate = self.report.deadlock_candidates[0]
        self.assertEqual(candidate.victim, "tx_beta")
        self.assertIn("lowest_priority_youngest", candidate.victim_reason)

        aborts = [
            action
            for action in self.report.recovery_actions
            if action.action_type == "ABORT_TRANSACTION"
        ]
        self.assertEqual(len(aborts), 1)
        action = aborts[0]
        self.assertEqual(action.action_id, "ACT-001")
        self.assertEqual(action.target_tx, "tx_beta")
        self.assertEqual(action.priority, 10)
        self.assertTrue(action.detail["breaks_cycle"])
        self.assertTrue(action.detail["cross_database"])
        self.assertTrue(action.detail["escalation_involved"])
        self.assertTrue(action.detail["simulated"])
        self.assertEqual(action.detail["alternative_victims"], ["tx_alpha"])

    def test_both_transactions_deadlocked_none_continuable(self):
        self.assertEqual(self.report.wait_graph["tx_alpha"], ["tx_beta"])
        self.assertEqual(self.report.wait_graph["tx_beta"], ["tx_alpha"])
        statuses = {tx.tx_id: tx.status for tx in self.report.transactions}
        self.assertEqual(statuses["tx_alpha"], "deadlocked")
        self.assertEqual(statuses["tx_beta"], "deadlocked")
        self.assertEqual(self.report.blocked_transactions, [])
        self.assertEqual(self.report.continuable_transactions, [])
        self.assertEqual(self.report.summary["deadlocked_transactions"], 2)

    def test_example_json_file_matches_contract(self):
        data = json.loads(
            (REPO_ROOT / "examples" / "cross_db_escalation_deadlock.json")
            .read_text(encoding="utf-8")
        )
        report = analyze_dict(data)
        self.assertEqual(report.summary["deadlock_candidates"], 1)
        self.assertEqual(report.deadlock_candidates[0].victim, "tx_beta")
        payload = report.to_dict()
        self.assertIn("simulated", payload["simulation_notice"].lower())


if __name__ == "__main__":
    unittest.main()
