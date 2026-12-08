"""Headline incident: global catalog lock released but caches stay unavailable.

The authoritative ``locks`` snapshot is empty (the global lock owner has
committed), while two DDL transactions in different databases still replay a
``cache_locked`` event for ``global``. Their wait edges then look like waits
on a phantom blocker and would block DDL forever. The analyzer must classify
these as ``stale_cache``, mark the transactions continuable and emit
``REFRESH_CACHE`` actions with a suggested unlock event; applying that event
closes the loop to ``grantable`` + ``RETRY_WAIT``.
"""

import copy
import unittest

from catalog_lock_validator import (
    CacheEvent,
    CatalogLockAnalyzer,
    Database,
    EdgeKind,
    EventType,
    LockMode,
    Relation,
    Scenario,
    Target,
    Transaction,
    WaitEdge,
    analyze_dict,
)


def build_stale_global_scenario(later_unlock_for_orders: bool = False) -> Scenario:
    cache_events = [
        CacheEvent(
            "cache-global-locked-orders",
            "tx_ddl_orders",
            Target.global_catalog(),
            EventType.CACHE_LOCKED,
            seq=1,
        ),
        CacheEvent(
            "cache-global-locked-billing",
            "tx_ddl_invoices",
            Target.global_catalog(),
            EventType.CACHE_LOCKED,
            seq=1,
        ),
        CacheEvent(
            "cache-orders-relation-ok",
            "tx_ddl_orders",
            Target.relation_catalog("db_orders", "rel_orders"),
            EventType.CACHE_UNLOCKED,
            seq=5,
        ),
    ]
    if later_unlock_for_orders:
        cache_events.append(
            CacheEvent(
                "cache-global-unlocked-orders",
                "tx_ddl_orders",
                Target.global_catalog(),
                EventType.CACHE_UNLOCKED,
                seq=6,
            )
        )

    return Scenario(
        description="global lock released but per-tx caches are stale",
        databases=[
            Database("db_orders", "orders"),
            Database("db_billing", "billing"),
        ],
        relations=[
            Relation("rel_orders", "db_orders", "orders"),
            Relation("rel_invoices", "db_billing", "invoices"),
        ],
        transactions=[
            Transaction("tx_maint_global", database_id="db_orders",
                        priority=50, started_seq=0, state="committed"),
            Transaction("tx_ddl_orders", database_id="db_orders",
                        priority=100, started_seq=10),
            Transaction("tx_ddl_invoices", database_id="db_billing",
                        priority=100, started_seq=11),
        ],
        locks=[],  # the global catalog lock was released
        wait_edges=[
            WaitEdge(
                "wait-orders",
                "tx_ddl_orders",
                Target.global_catalog(),
                LockMode.ACCESS_EXCLUSIVE,
                blocker="tx_maint_global",
                kind=EdgeKind.WAIT,
                seq=20,
            ),
            WaitEdge(
                "wait-billing",
                "tx_ddl_invoices",
                Target.global_catalog(),
                LockMode.ACCESS_EXCLUSIVE,
                blocker="tx_maint_global",
                kind=EdgeKind.WAIT,
                seq=21,
            ),
        ],
        cache_events=cache_events,
    )


class StaleGlobalCacheTests(unittest.TestCase):
    def setUp(self):
        self.report = CatalogLockAnalyzer(
            build_stale_global_scenario()
        ).analyze()

    def test_real_global_owner_is_empty(self):
        ownership = next(
            item
            for item in self.report.target_owners
            if item.target_key == "global"
        )
        self.assertEqual(ownership.owners, [])
        self.assertEqual(ownership.real_owner_count, 0)

    def test_edges_classified_as_stale_cache_with_unsupported_observed_blocker(self):
        by_id = {edge.edge_id: edge for edge in self.report.wait_edges}
        for edge_id in ("wait-orders", "wait-billing"):
            edge = by_id[edge_id]
            self.assertEqual(edge.resolution, "stale_cache")
            self.assertTrue(edge.cache_stale)
            self.assertEqual(edge.cache_status, "unavailable")
            self.assertEqual(edge.blockers, [])
            self.assertFalse(edge.observed_blocker_supported)

    def test_ddl_transactions_are_continuable_but_not_ready(self):
        for tx_id in ("tx_ddl_orders", "tx_ddl_invoices"):
            self.assertIn(tx_id, self.report.continuable_transactions)
            tx = next(
                item for item in self.report.transactions if item.tx_id == tx_id
            )
            self.assertEqual(tx.status, "cache_stale")
            self.assertTrue(tx.continuable)
            self.assertFalse(tx.ready_now)
            self.assertEqual(tx.stale_cache_targets, ["global"])
            self.assertEqual(tx.real_blockers, [])
            self.assertEqual(tx.grantable_edge_ids, [])

    def test_refresh_cache_actions_are_emitted_with_suggested_event(self):
        actions = [
            action
            for action in self.report.recovery_actions
            if action.action_type == "REFRESH_CACHE"
        ]
        self.assertEqual(
            {(action.target_tx, action.target_key) for action in actions},
            {
                ("tx_ddl_orders", "global"),
                ("tx_ddl_invoices", "global"),
            },
        )
        orders_action = next(
            action
            for action in actions
            if action.target_tx == "tx_ddl_orders"
        )
        self.assertEqual(orders_action.priority, 20)
        suggested = orders_action.detail["suggested_cache_event"]
        self.assertEqual(suggested["tx_id"], "tx_ddl_orders")
        self.assertEqual(suggested["target"], "global")
        self.assertEqual(suggested["event_type"], "cache_unlocked")
        self.assertEqual(suggested["seq"], 6)  # max event seq 5 + 1
        self.assertEqual(
            orders_action.detail["real_conflicting_owner_count"], 0
        )
        self.assertTrue(orders_action.detail["simulated"])

    def test_no_deadlock_or_abort_for_phantom_wait(self):
        self.assertEqual(self.report.deadlock_candidates, [])
        self.assertFalse(
            any(
                action.action_type == "ABORT_TRANSACTION"
                for action in self.report.recovery_actions
            )
        )
        self.assertEqual(self.report.blocked_transactions, [])
        self.assertEqual(self.report.summary["stale_cache_waits"], 2)
        self.assertEqual(self.report.summary["deadlock_candidates"], 0)

    def test_stale_observed_blocker_is_reported_as_warning(self):
        self.assertTrue(
            any("wait-orders" in warning and "stale" in warning
                for warning in self.report.warnings)
        )

    def test_later_unlock_event_wins_and_makes_edge_grantable(self):
        report = CatalogLockAnalyzer(
            build_stale_global_scenario(later_unlock_for_orders=True)
        ).analyze()
        orders_edge = next(
            edge
            for edge in report.wait_edges
            if edge.edge_id == "wait-orders"
        )
        billing_edge = next(
            edge
            for edge in report.wait_edges
            if edge.edge_id == "wait-billing"
        )
        self.assertEqual(orders_edge.cache_status, "available")
        self.assertEqual(orders_edge.resolution, "grantable")
        self.assertEqual(billing_edge.cache_status, "unavailable")
        self.assertEqual(billing_edge.resolution, "stale_cache")

        orders_tx = next(
            tx for tx in report.transactions if tx.tx_id == "tx_ddl_orders"
        )
        self.assertEqual(orders_tx.status, "grantable")
        self.assertTrue(orders_tx.ready_now)

    def test_applying_suggested_refresh_closes_the_incident(self):
        data = build_stale_global_scenario().to_dict()
        first = analyze_dict(copy.deepcopy(data))
        refresh = next(
            action
            for action in first.recovery_actions
            if action.action_type == "REFRESH_CACHE"
            and action.target_tx == "tx_ddl_orders"
        )
        data["cache_events"].append(refresh.detail["suggested_cache_event"])

        second = analyze_dict(data)
        orders_edge = next(
            edge
            for edge in second.wait_edges
            if edge.edge_id == "wait-orders"
        )
        self.assertEqual(orders_edge.resolution, "grantable")
        self.assertEqual(orders_edge.cache_status, "available")
        self.assertFalse(
            any(
                action.action_type == "REFRESH_CACHE"
                and action.target_tx == "tx_ddl_orders"
                for action in second.recovery_actions
            )
        )
        retry = [
            action
            for action in second.recovery_actions
            if action.action_type == "RETRY_WAIT"
            and action.target_tx == "tx_ddl_orders"
        ]
        self.assertEqual(len(retry), 1)
        # Billing still needs its own cache refresh.
        self.assertTrue(
            any(
                action.action_type == "REFRESH_CACHE"
                and action.target_tx == "tx_ddl_invoices"
                for action in second.recovery_actions
            )
        )

    def test_json_report_carries_simulation_notice(self):
        payload = self.report.to_dict()
        self.assertIn("simulated", payload["simulation_notice"].lower())
        encoded = self.report.to_json()
        self.assertIn("stale_cache", encoded)


if __name__ == "__main__":
    unittest.main()
