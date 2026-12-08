"""Lock escalation races: mutual SHARE -> EXCLUSIVE upgrades deadlock.

The analyzer must evaluate an escalation against the *requested* stronger
mode, ignore the waiter's own previous lock, and select a victim according to
the configured policy.
"""

import unittest

from catalog_lock_validator import (
    CatalogLockAnalyzer,
    Database,
    EdgeKind,
    Lock,
    LockMode,
    Relation,
    Scenario,
    Target,
    Transaction,
    WaitEdge,
)

RELATION_TARGET = Target.relation_catalog("db_catalog", "rel_catalog")


def build_escalation_race(
    policy: str = "lowest_priority_youngest",
    alpha_priority: int = 100,
    beta_priority: int = 100,
    alpha_seq: int = 1,
    beta_seq: int = 2,
) -> Scenario:
    return Scenario(
        victim_policy=policy,
        databases=[Database("db_catalog", "catalog_db")],
        relations=[Relation("rel_catalog", "db_catalog", "catalog_entries")],
        transactions=[
            Transaction("tx_alpha", database_id="db_catalog",
                        priority=alpha_priority, started_seq=alpha_seq),
            Transaction("tx_beta", database_id="db_catalog",
                        priority=beta_priority, started_seq=beta_seq),
        ],
        locks=[
            Lock("lock_alpha_share", RELATION_TARGET, LockMode.SHARE,
                 owner="tx_alpha", acquired_seq=1),
            Lock("lock_beta_share", RELATION_TARGET, LockMode.SHARE,
                 owner="tx_beta", acquired_seq=2),
        ],
        wait_edges=[
            WaitEdge(
                "escalate-alpha",
                "tx_alpha",
                RELATION_TARGET,
                LockMode.EXCLUSIVE,
                kind=EdgeKind.ESCALATION,
                from_mode=LockMode.SHARE,
                seq=10,
            ),
            WaitEdge(
                "escalate-beta",
                "tx_beta",
                RELATION_TARGET,
                LockMode.EXCLUSIVE,
                kind=EdgeKind.ESCALATION,
                from_mode=LockMode.SHARE,
                seq=11,
            ),
        ],
    )


class EscalationRaceTests(unittest.TestCase):
    def setUp(self):
        self.report = CatalogLockAnalyzer(build_escalation_race()).analyze()

    def test_mutual_escalation_forms_two_node_cycle(self):
        self.assertEqual(self.report.wait_graph["tx_alpha"], ["tx_beta"])
        self.assertEqual(self.report.wait_graph["tx_beta"], ["tx_alpha"])

        alpha_edge = next(
            e for e in self.report.wait_edges if e.edge_id == "escalate-alpha"
        )
        beta_edge = next(
            e for e in self.report.wait_edges if e.edge_id == "escalate-beta"
        )

        self.assertEqual(alpha_edge.resolution, "real_wait")
        self.assertEqual(alpha_edge.kind, "escalation")
        self.assertEqual(alpha_edge.from_mode, "share")
        self.assertEqual([b.owner for b in alpha_edge.blockers], ["tx_beta"])
        self.assertEqual(alpha_edge.blockers[0].mode, "share")
        self.assertEqual(alpha_edge.blockers[0].overlap, "same")
        self.assertFalse(alpha_edge.cross_database)

        self.assertEqual(beta_edge.resolution, "real_wait")
        self.assertEqual([b.owner for b in beta_edge.blockers], ["tx_alpha"])

        self.assertEqual(len(self.report.deadlock_candidates), 1)
        candidate = self.report.deadlock_candidates[0]
        self.assertEqual(candidate.cycle, ["tx_alpha", "tx_beta"])
        self.assertTrue(candidate.escalation_involved)
        self.assertFalse(candidate.cross_database)

        statuses = {tx.tx_id: tx.status for tx in self.report.transactions}
        self.assertEqual(statuses["tx_alpha"], "deadlocked")
        self.assertEqual(statuses["tx_beta"], "deadlocked")
        self.assertEqual(self.report.summary["deadlocked_transactions"], 2)

    def test_default_policy_victim_is_younger_transaction(self):
        candidate = self.report.deadlock_candidates[0]
        self.assertEqual(candidate.victim, "tx_beta")  # started_seq 2 > 1
        abort = next(
            a
            for a in self.report.recovery_actions
            if a.action_type == "ABORT_TRANSACTION"
        )
        self.assertEqual(abort.target_tx, "tx_beta")
        self.assertEqual(abort.priority, 10)
        self.assertIn("youngest", candidate.victim_reason)

    def test_oldest_policy_victim_is_older_transaction(self):
        report = CatalogLockAnalyzer(
            build_escalation_race(policy="oldest")
        ).analyze()
        self.assertEqual(
            report.deadlock_candidates[0].victim, "tx_alpha"
        )

    def test_lowest_priority_policy_overrides_age(self):
        scenario = build_escalation_race(
            policy="lowest_priority",
            alpha_priority=10,   # alpha is less important -> preferred victim
            beta_priority=100,
            alpha_seq=2,         # alpha is also younger here
            beta_seq=1,
        )
        report = CatalogLockAnalyzer(scenario).analyze()
        self.assertEqual(
            report.deadlock_candidates[0].victim, "tx_alpha"
        )

    def test_youngest_policy_picks_largest_started_seq(self):
        scenario = build_escalation_race(
            policy="youngest",
            alpha_priority=100,
            beta_priority=10,     # lower priority must be ignored by this policy
            alpha_seq=5,
            beta_seq=2,
        )
        report = CatalogLockAnalyzer(scenario).analyze()
        self.assertEqual(
            report.deadlock_candidates[0].victim, "tx_alpha"
        )

    def test_lowest_priority_youngest_breaks_ties_by_age(self):
        scenario = build_escalation_race(
            policy="lowest_priority_youngest",
            alpha_priority=50,
            beta_priority=50,
            alpha_seq=1,
            beta_seq=9,
        )
        report = CatalogLockAnalyzer(scenario).analyze()
        self.assertEqual(
            report.deadlock_candidates[0].victim, "tx_beta"
        )

    def test_invalid_policy_falls_back_to_default(self):
        analyzer = CatalogLockAnalyzer(
            build_escalation_race(), victim_policy="not-a-real-policy"
        )
        self.assertEqual(analyzer.policy, "lowest_priority_youngest")
        report = analyzer.analyze()
        self.assertEqual(report.deadlock_candidates[0].victim, "tx_beta")

    def test_single_escalation_without_competitor_is_grantable(self):
        scenario = Scenario(
            databases=[Database("db_catalog")],
            relations=[Relation("rel_catalog", "db_catalog")],
            transactions=[
                Transaction("tx_alpha", database_id="db_catalog", started_seq=1)
            ],
            locks=[
                Lock(
                    "lock_alpha_share",
                    RELATION_TARGET,
                    LockMode.SHARE,
                    owner="tx_alpha",
                    acquired_seq=1,
                ),
            ],
            wait_edges=[
                WaitEdge(
                    "escalate-alpha",
                    "tx_alpha",
                    RELATION_TARGET,
                    LockMode.EXCLUSIVE,
                    kind=EdgeKind.ESCALATION,
                    from_mode=LockMode.SHARE,
                ),
            ],
        )
        report = CatalogLockAnalyzer(scenario).analyze()
        edge = report.wait_edges[0]
        self.assertEqual(edge.resolution, "grantable")
        self.assertEqual(edge.blockers, [])
        tx = report.transactions[0]
        self.assertEqual(tx.status, "grantable")
        self.assertTrue(tx.continuable)
        self.assertTrue(tx.ready_now)
        self.assertEqual(report.deadlock_candidates, [])
        retry = [
            a
            for a in report.recovery_actions
            if a.action_type == "RETRY_WAIT"
        ]
        self.assertEqual(len(retry), 1)

    def test_escalation_conflicts_with_other_weak_lock_but_not_own(self):
        # tx_alpha holds ACCESS_SHARE and upgrades to EXCLUSIVE; tx_beta holds
        # SHARE. The requested X conflicts with beta's SHARE; alpha's own
        # ACCESS_SHARE is excluded.
        scenario = Scenario(
            databases=[Database("db_catalog")],
            relations=[Relation("rel_catalog", "db_catalog")],
            transactions=[
                Transaction("tx_alpha", started_seq=1),
                Transaction("tx_beta", started_seq=2),
            ],
            locks=[
                Lock("la", RELATION_TARGET, LockMode.ACCESS_SHARE,
                     owner="tx_alpha"),
                Lock("lb", RELATION_TARGET, LockMode.SHARE,
                     owner="tx_beta"),
            ],
            wait_edges=[
                WaitEdge(
                    "ea",
                    "tx_alpha",
                    RELATION_TARGET,
                    LockMode.EXCLUSIVE,
                    kind=EdgeKind.ESCALATION,
                    from_mode=LockMode.ACCESS_SHARE,
                ),
            ],
        )
        report = CatalogLockAnalyzer(scenario).analyze()
        edge = report.wait_edges[0]
        self.assertEqual(edge.resolution, "real_wait")
        self.assertEqual([b.owner for b in edge.blockers], ["tx_beta"])

    def test_non_escalation_downgrade_is_flagged_as_warning(self):
        scenario = build_escalation_race()
        scenario.wait_edges[0].from_mode = LockMode.ACCESS_EXCLUSIVE
        analyzer = CatalogLockAnalyzer(scenario)
        analyzer.analyze()
        self.assertTrue(
            any("not a strictly stronger mode" in w for w in analyzer.warnings)
        )


if __name__ == "__main__":
    unittest.main()
