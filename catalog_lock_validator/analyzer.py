"""Core analysis engine for simulated shared-catalog lock snapshots.

The analyzer reconciles three views of the same offline snapshot:

1. the authoritative ``locks`` table (real current owners);
2. the observed ``wait_edges`` (what the lock manager / DDL path reported);
3. the replayed ``cache_events`` (what each transaction's cache believes).

It derives the real catalog-lock owners across the
``global -> database -> relation`` hierarchy, builds the authoritative
wait-for graph, enumerates deadlock candidates (including cross-database
cycles and escalation races), classifies every transaction and emits an
ordered recovery plan.

All state is simulated; no database is contacted.
"""

from typing import Any, Dict, List, Optional, Tuple

from .cache import CacheView
from .compatibility import is_escalation, modes_conflict
from .models import (
    CacheStatus,
    EdgeKind,
    EventType,
    Scenario,
    Target,
    Transaction,
    WaitEdge,
)
from .report import (
    PRIORITY_ABORT,
    PRIORITY_RETRY_WAIT,
    PRIORITY_REFRESH_CACHE,
    AnalysisReport,
    BlockerRecord,
    CycleLinkRecord,
    DeadlockCandidateRecord,
    OwnerRecord,
    RecoveryActionRecord,
    ResolvedEdgeRecord,
    TargetOwnership,
    TransactionRecord,
)

POLICIES: Tuple[str, ...] = (
    "lowest_priority_youngest",
    "lowest_priority",
    "youngest",
    "oldest",
)
DEFAULT_POLICY = POLICIES[0]


def classify_cross_database(
    waiter_database: Optional[str], lock_database: Optional[str]
) -> Tuple[bool, Optional[str]]:
    """Classify a blocker interaction across database boundaries."""
    if lock_database is None and waiter_database is not None:
        return True, "global_catalog"
    if waiter_database is None and lock_database is not None:
        return True, "global_catalog"
    if (
        waiter_database is not None
        and lock_database is not None
        and waiter_database != lock_database
    ):
        return True, "database"
    return False, None


def classify_edge_cross(
    target_database: Optional[str],
    home_database: Optional[str],
    lock_database: Optional[str],
) -> Tuple[bool, Optional[str]]:
    """Cross-database signal combining request target and tx home db."""
    if lock_database is None:
        if target_database is not None or home_database is not None:
            return True, "global_catalog"
        return False, None
    for waiter_database in (target_database, home_database):
        if waiter_database is not None and waiter_database != lock_database:
            return True, "database"
    return False, None


class CatalogLockAnalyzer:
    """Analyze one :class:`Scenario` snapshot."""

    def __init__(
        self, scenario: Scenario, victim_policy: Optional[str] = None
    ) -> None:
        self.scenario = scenario
        requested_policy = (
            victim_policy
            if victim_policy is not None
            else scenario.victim_policy
        )
        self.policy = (
            requested_policy if requested_policy in POLICIES else DEFAULT_POLICY
        )
        self.cache = CacheView(scenario.cache_events)
        self.db_by_id = {db.database_id: db for db in scenario.databases}
        self.rel_by_id = {rel.relation_id: rel for rel in scenario.relations}
        self.tx_by_id = {tx.tx_id: tx for tx in scenario.transactions}
        self.warnings: List[str] = []
        self._validate_references()

    # ------------------------------------------------------------- validation

    def _warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def _validate_references(self) -> None:
        for relation in self.scenario.relations:
            if relation.database_id not in self.db_by_id:
                self._warn(
                    "relation {0!r} references unknown database {1!r}".format(
                        relation.relation_id, relation.database_id
                    )
                )
        for lock in self.scenario.locks:
            if lock.owner not in self.tx_by_id:
                self._warn(
                    "lock {0!r} owner {1!r} is not listed in transactions".format(
                        lock.lock_id, lock.owner
                    )
                )
        for edge in self.scenario.wait_edges:
            if edge.waiter not in self.tx_by_id:
                self._warn(
                    "wait edge {0!r} waiter {1!r} is not listed in transactions".format(
                        edge.edge_id, edge.waiter
                    )
                )
            if edge.blocker is not None and edge.blocker not in self.tx_by_id:
                self._warn(
                    "wait edge {0!r} observed blocker {1!r} is not listed in "
                    "transactions (the lock may already be released)".format(
                        edge.edge_id, edge.blocker
                    )
                )
            if edge.kind is EdgeKind.ESCALATION and edge.from_mode is None:
                self._warn(
                    "escalation edge {0!r} has no from_mode; conflict is "
                    "evaluated with the requested mode only".format(edge.edge_id)
                )
            elif (
                edge.kind is EdgeKind.ESCALATION
                and edge.from_mode is not None
                and not is_escalation(edge.from_mode, edge.mode)
            ):
                self._warn(
                    "escalation edge {0!r} requests {1} from {2}, which is "
                    "not a strictly stronger mode".format(
                        edge.edge_id, edge.mode.value, edge.from_mode.value
                    )
                )

    def _ordered_locks(self):
        return sorted(
            self.scenario.locks, key=lambda lock: (lock.acquired_seq, lock.lock_id)
        )

    # ------------------------------------------------------------- ownership

    def _interest_targets(self) -> Dict[str, Target]:
        """All catalog targets that should appear in the ownership report."""
        targets: Dict[str, Target] = {}
        for database in self.scenario.databases:
            target = Target.database_catalog(database.database_id)
            targets[target.key] = target
        for relation in self.scenario.relations:
            target = relation.target()
            targets[target.key] = target
        for lock in self.scenario.locks:
            targets[lock.target.key] = lock.target
        for edge in self.scenario.wait_edges:
            targets[edge.target.key] = edge.target
        return targets

    def compute_target_owners(self) -> List[TargetOwnership]:
        result: List[TargetOwnership] = []
        locks = self._ordered_locks()
        interest = self._interest_targets()
        for target_key in sorted(interest):
            target = interest[target_key]
            owners: List[OwnerRecord] = []
            for lock in locks:
                relation = target.overlap_kind(lock.target)
                if relation == "disjoint":
                    continue
                if relation == "same":
                    overlap = "direct"
                elif relation == "ancestor":
                    # Reported target is a coarse ancestor; the lock sits on
                    # a finer descendant node.
                    overlap = "descendant_lock"
                else:
                    # The lock sits on a coarse ancestor that covers target.
                    overlap = "ancestor_coverage"
                cross, _ = classify_cross_database(
                    target.database_id, lock.target.database_id
                )
                owners.append(
                    OwnerRecord(
                        lock_id=lock.lock_id,
                        owner=lock.owner,
                        mode=lock.mode.value,
                        lock_target_key=lock.target.key,
                        overlap=overlap,
                        cross_database=cross,
                        lock_database_id=lock.target.database_id,
                    )
                )
            result.append(
                TargetOwnership(
                    target_key=target.key,
                    scope=target.scope.value,
                    database_id=target.database_id,
                    relation_id=target.relation_id,
                    owners=owners,
                )
            )
        return result

    # --------------------------------------------------------- edge resolution

    def _resolve_edge(self, edge: WaitEdge) -> ResolvedEdgeRecord:
        transaction = self.tx_by_id.get(edge.waiter)
        home_database = transaction.database_id if transaction is not None else None
        target_database = edge.target.database_id
        waiter_database = target_database or home_database

        blockers: List[BlockerRecord] = []
        for lock in self._ordered_locks():
            # A transaction never blocks itself; for an escalation its own
            # previous (weaker) lock is the one being replaced.
            if lock.owner == edge.waiter:
                continue
            if not edge.target.overlaps(lock.target):
                continue
            if not modes_conflict(edge.mode, lock.mode):
                continue

            relation = edge.target.overlap_kind(lock.target)
            overlap_label = {
                "same": "same",
                "ancestor": "lock_descendant_of_request",
                "descendant": "lock_ancestor_of_request",
                "disjoint": "disjoint",
            }[relation]
            cross, cross_scope = classify_edge_cross(
                target_database, home_database, lock.target.database_id
            )
            blockers.append(
                BlockerRecord(
                    lock_id=lock.lock_id,
                    owner=lock.owner,
                    mode=lock.mode.value,
                    lock_target_key=lock.target.key,
                    overlap=overlap_label,
                    cross_database=cross,
                    cross_scope=cross_scope,
                    lock_database_id=lock.target.database_id,
                    waiter_database_id=waiter_database,
                    waiter_home_database_id=home_database,
                )
            )

        cache_entry = self.cache.entry_for(edge.waiter, edge.target.key)
        cache_status = (
            cache_entry.status if cache_entry is not None else CacheStatus.UNKNOWN
        )
        cache_stale = cache_status is CacheStatus.UNAVAILABLE and not blockers

        if blockers:
            resolution = "real_wait"
        elif cache_stale:
            resolution = "stale_cache"
        else:
            resolution = "grantable"

        observed_supported = edge.blocker is None or any(
            blocker.owner == edge.blocker for blocker in blockers
        )
        if edge.blocker is not None and not observed_supported:
            self._warn(
                "edge {0!r}: observed blocker {1!r} holds no conflicting "
                "lock in the authoritative snapshot; the wait edge is stale".format(
                    edge.edge_id, edge.blocker
                )
            )

        return ResolvedEdgeRecord(
            edge_id=edge.edge_id,
            waiter=edge.waiter,
            observed_blocker=edge.blocker,
            observed_blocker_supported=observed_supported,
            target_key=edge.target.key,
            requested_mode=edge.mode.value,
            kind=edge.kind.value,
            from_mode=edge.from_mode.value if edge.from_mode else None,
            resolution=resolution,
            cache_status=cache_status.value,
            cache_stale=cache_stale,
            cross_database=any(blocker.cross_database for blocker in blockers),
            blockers=blockers,
        )

    # ------------------------------------------------------------- wait graph

    def _build_graph(
        self, resolved: List[ResolvedEdgeRecord]
    ) -> Tuple[Dict[str, List[str]], Dict[Tuple[str, str], List[ResolvedEdgeRecord]]]:
        graph: Dict[str, List[str]] = {
            tx.tx_id: [] for tx in self.scenario.transactions
        }
        for edge in self.scenario.wait_edges:
            graph.setdefault(edge.waiter, [])

        pair_edges: Dict[Tuple[str, str], List[ResolvedEdgeRecord]] = {}
        for record in resolved:
            graph.setdefault(record.waiter, [])
            seen_owners = set()
            for blocker in record.blockers:
                graph.setdefault(blocker.owner, [])
                if blocker.owner in seen_owners:
                    continue
                seen_owners.add(blocker.owner)
                if blocker.owner not in graph[record.waiter]:
                    graph[record.waiter].append(blocker.owner)
                pair_edges.setdefault((record.waiter, blocker.owner), []).append(record)

        for node in graph:
            graph[node] = sorted(set(graph[node]))
        return graph, pair_edges

    @staticmethod
    def find_cycles(graph: Dict[str, List[str]]) -> List[List[str]]:
        """Enumerate canonical elementary cycles.

        Each cycle is reported once, rotated so its lexicographically
        smallest node comes first; expanding only nodes ``>= start`` removes
        rotational duplicates.

        Cycles can only live inside one strongly connected component, so
        Tarjan SCCs are computed first and Johnson's ``circuit`` search runs
        on each non-trivial SCC. The result set is identical to a naive
        canonical DFS, but the cost is
        ``O((V + E) * (number_of_cycles + 1))`` instead of the exponential
        worst case of an unpruned search, which keeps large interleaved DDL
        snapshots well within the latency budget. Both Tarjan and Johnson are
        implemented iteratively to avoid recursion-limit failures on deep
        wait chains.
        """
        cycles: set = set()
        for component in CatalogLockAnalyzer._strong_components(graph):
            if len(component) < 2:
                continue
            CatalogLockAnalyzer._johnson_circuits(graph, component, cycles)
        return [
            list(cycle)
            for cycle in sorted(cycles, key=lambda item: (len(item), item))
        ]

    @staticmethod
    def _johnson_circuits(
        graph: Dict[str, List[str]],
        component: set,
        cycles: set,
    ) -> None:
        """Johnson's elementary-circuit search for one SCC (iterative).

        Nodes are peeled off in lexicographic order as the ``start`` vertex;
        every discovered circuit is rotated so its smallest node leads,
        matching the canonical ordering of the public :meth:`find_cycles`.
        """
        remaining = set(component)
        adjacency: Dict[str, List[str]] = {}
        for start in sorted(remaining):
            if start not in remaining:
                continue
            sub_components = CatalogLockAnalyzer._strong_components(
                {
                    node: [nxt for nxt in graph.get(node, []) if nxt in remaining]
                    for node in remaining
                }
            )
            active = next(
                (
                    group
                    for group in sub_components
                    if start in group and len(group) >= 2
                ),
                None,
            )
            if active is None:
                remaining.discard(start)
                continue
            for node in active:
                adjacency[node] = sorted(
                    nxt for nxt in graph.get(node, []) if nxt in active
                )
            blocked: set = {start}
            block_map: Dict[str, set] = {node: set() for node in active}
            path: List[str] = [start]
            work: List[Tuple[str, int]] = [(start, 0)]
            found_cycle = False
            while work:
                node, edge_pos = work[-1]
                successors = adjacency.get(node, [])
                if edge_pos < len(successors):
                    nxt = successors[edge_pos]
                    work[-1] = (node, edge_pos + 1)
                    if nxt == start:
                        found_cycle = True
                        cycle = tuple(path)
                        leader = min(cycle)
                        leader_at = cycle.index(leader)
                        cycles.add(cycle[leader_at:] + cycle[:leader_at])
                    elif nxt not in blocked:
                        blocked.add(nxt)
                        path.append(nxt)
                        work.append((nxt, 0))
                else:
                    if found_cycle:
                        CatalogLockAnalyzer._unblock_iterative(
                            node, blocked, block_map
                        )
                    else:
                        for nxt in successors:
                            block_map.setdefault(nxt, set()).add(node)
                    work.pop()
                    if path and path[-1] == node:
                        path.pop()
            remaining.discard(start)

    @staticmethod
    def _unblock_iterative(
        seed: str,
        blocked: set,
        block_map: Dict[str, set],
    ) -> None:
        """Iterative form of Johnson's ``unblock`` procedure."""
        stack = [seed]
        while stack:
            node = stack.pop()
            if node in blocked:
                blocked.discard(node)
                stack.extend(block_map.get(node, set()))
                block_map[node] = set()

    @staticmethod
    def _strong_components(graph: Dict[str, List[str]]) -> List[set]:
        """Return the strongly connected components (iterative Tarjan).

        Every node in ``graph`` appears in exactly one component. The
        implementation is iterative so deep wait chains cannot exhaust the
        Python recursion limit.
        """
        index_counter = 0
        indices: Dict[str, int] = {}
        lowlink: Dict[str, int] = {}
        on_stack: set = set()
        tarjan_stack: List[str] = []
        components: List[set] = []

        for root in sorted(graph):
            if root in indices:
                continue
            work: List[Tuple[str, int]] = [(root, 0)]
            while work:
                node, edge_pos = work[-1]
                if edge_pos == 0:
                    indices[node] = index_counter
                    lowlink[node] = index_counter
                    index_counter += 1
                    tarjan_stack.append(node)
                    on_stack.add(node)
                successors = graph.get(node, [])
                if edge_pos < len(successors):
                    nxt = successors[edge_pos]
                    work[-1] = (node, edge_pos + 1)
                    if nxt not in indices:
                        work.append((nxt, 0))
                    elif nxt in on_stack:
                        lowlink[node] = min(lowlink[node], indices[nxt])
                else:
                    if lowlink[node] == indices[node]:
                        component: set = set()
                        while True:
                            member = tarjan_stack.pop()
                            on_stack.discard(member)
                            component.add(member)
                            if member == node:
                                break
                        components.append(component)
                    work.pop()
                    if work:
                        parent = work[-1][0]
                        lowlink[parent] = min(lowlink[parent], lowlink[node])
        return components

    # ----------------------------------------------------------- deadlocks

    def _choose_victim(self, cycle: List[str]) -> Tuple[str, str]:
        def tx_of(tx_id: str) -> Optional[Transaction]:
            return self.tx_by_id.get(tx_id)

        if self.policy == "youngest":
            key = lambda tid: (  # noqa: E731
                -(tx_of(tid).started_seq if tx_of(tid) else 0),
                tx_of(tid).priority if tx_of(tid) else 100,
            )
            policy_text = "youngest started_seq first"
        elif self.policy == "oldest":
            key = lambda tid: (  # noqa: E731
                tx_of(tid).started_seq if tx_of(tid) else 0,
                tx_of(tid).priority if tx_of(tid) else 100,
            )
            policy_text = "oldest started_seq first"
        elif self.policy == "lowest_priority":
            key = lambda tid: (  # noqa: E731
                tx_of(tid).priority if tx_of(tid) else 100,
                -(tx_of(tid).started_seq if tx_of(tid) else 0),
            )
            policy_text = "lowest priority first"
        else:
            key = lambda tid: (  # noqa: E731
                tx_of(tid).priority if tx_of(tid) else 100,
                -(tx_of(tid).started_seq if tx_of(tid) else 0),
            )
            policy_text = "lowest priority then youngest"

        victim = min(cycle, key=key)
        victim_tx = tx_of(victim)
        attrs = (
            "priority={0}, started_seq={1}".format(
                victim_tx.priority, victim_tx.started_seq
            )
            if victim_tx is not None
            else "transaction not declared in transactions list"
        )
        reason = (
            "Victim policy {policy} selects {victim} ({attrs}); aborting it "
            "releases its catalog locks and breaks the cycle. "
            "牺牲者策略 {policy_cn} 选择 {victim}（{attrs}），中止该事务可"
            "释放其持有的 catalog 锁并打破等待环。".format(
                policy=self.policy,
                policy_cn=policy_text,
                victim=victim,
                attrs=attrs,
            )
        )
        return victim, reason

    def _build_candidates(
        self,
        cycles: List[List[str]],
        pair_edges: Dict[Tuple[str, str], List[ResolvedEdgeRecord]],
    ) -> List[DeadlockCandidateRecord]:
        candidates: List[DeadlockCandidateRecord] = []
        for index, cycle in enumerate(cycles, start=1):
            links: List[CycleLinkRecord] = []
            for position, waiter in enumerate(cycle):
                blocker = cycle[(position + 1) % len(cycle)]
                records = pair_edges.get((waiter, blocker), [])
                if not records:
                    links.append(
                        CycleLinkRecord(
                            waiter=waiter,
                            blocker=blocker,
                            target_key="unknown",
                            requested_mode="unknown",
                            kind=EdgeKind.WAIT.value,
                            from_mode=None,
                            cross_database=False,
                            lock_ids=[],
                        )
                    )
                    continue
                for record in records:
                    lock_ids = sorted(
                        {
                            blocker_info.lock_id
                            for blocker_info in record.blockers
                            if blocker_info.owner == blocker
                        }
                    )
                    links.append(
                        CycleLinkRecord(
                            waiter=waiter,
                            blocker=blocker,
                            target_key=record.target_key,
                            requested_mode=record.requested_mode,
                            kind=record.kind,
                            from_mode=record.from_mode,
                            cross_database=record.cross_database,
                            lock_ids=lock_ids,
                        )
                    )
            victim, reason = self._choose_victim(cycle)
            candidates.append(
                DeadlockCandidateRecord(
                    candidate_id="DL-{0:03d}".format(index),
                    cycle=list(cycle),
                    links=links,
                    cross_database=any(link.cross_database for link in links),
                    escalation_involved=any(
                        link.kind == EdgeKind.ESCALATION.value for link in links
                    ),
                    victim=victim,
                    victim_reason=reason,
                )
            )
        return candidates

    # --------------------------------------------------------- tx outcomes

    def _chain_roots(
        self, start: str, graph: Dict[str, List[str]], cycle_nodes: set
    ) -> Tuple[List[str], bool]:
        """Return terminal lock-holder nodes reachable from ``start``."""
        seen = set()
        roots: List[str] = []
        stack = [start]
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            successors = graph.get(node, [])
            if not successors and node != start:
                roots.append(node)
            for successor in successors:
                if successor not in seen:
                    stack.append(successor)
        reaches_cycle = bool(seen & cycle_nodes)
        return sorted(set(roots)), reaches_cycle

    def _build_transactions(
        self,
        resolved: List[ResolvedEdgeRecord],
        graph: Dict[str, List[str]],
        candidates: List[DeadlockCandidateRecord],
    ) -> List[TransactionRecord]:
        cycle_nodes = {tx_id for candidate in candidates for tx_id in candidate.cycle}
        records: List[TransactionRecord] = []
        for tx_id in sorted(graph):
            tx = self.tx_by_id.get(tx_id)
            edges = [record for record in resolved if record.waiter == tx_id]
            real_blockers = sorted(
                {
                    blocker.owner
                    for record in edges
                    for blocker in record.blockers
                }
            )
            stale_targets = sorted(
                {
                    record.target_key
                    for record in edges
                    if record.resolution == "stale_cache"
                }
            )
            grantable_edge_ids = [
                record.edge_id
                for record in edges
                if record.resolution == "grantable"
            ]
            in_deadlock = tx_id in cycle_nodes
            roots, reaches_cycle = self._chain_roots(tx_id, graph, cycle_nodes)

            if in_deadlock:
                status = "deadlocked"
            elif real_blockers:
                status = "blocked"
            elif stale_targets:
                status = "cache_stale"
            elif grantable_edge_ids:
                status = "grantable"
            elif edges:
                status = "waiting"
            else:
                status = "runnable"

            records.append(
                TransactionRecord(
                    tx_id=tx_id,
                    database_id=tx.database_id if tx is not None else None,
                    priority=tx.priority if tx is not None else 100,
                    started_seq=tx.started_seq if tx is not None else 0,
                    state=tx.state if tx is not None else "unknown",
                    status=status,
                    continuable=not real_blockers,
                    ready_now=(not real_blockers and not stale_targets),
                    in_deadlock=in_deadlock,
                    real_blockers=real_blockers,
                    chain_roots=roots,
                    reaches_deadlock=reaches_cycle,
                    stale_cache_targets=stale_targets,
                    grantable_edge_ids=grantable_edge_ids,
                )
            )
        return records

    # ------------------------------------------------------------- actions

    def _next_cache_seq(self) -> int:
        return max((event.seq for event in self.scenario.cache_events), default=0) + 1

    def _build_actions(
        self,
        resolved: List[ResolvedEdgeRecord],
        candidates: List[DeadlockCandidateRecord],
    ) -> List[RecoveryActionRecord]:
        raw: List[RecoveryActionRecord] = []

        seen_cache_keys = set()
        for record in resolved:
            if record.resolution != "stale_cache":
                continue
            dedupe_key = (record.waiter, record.target_key)
            if dedupe_key in seen_cache_keys:
                continue
            seen_cache_keys.add(dedupe_key)
            entry = self.cache.entry_for(record.waiter, record.target_key)
            raw.append(
                RecoveryActionRecord(
                    action_id="",
                    action_type="REFRESH_CACHE",
                    target_tx=record.waiter,
                    target_key=record.target_key,
                    priority=PRIORITY_REFRESH_CACHE,
                    reason=(
                        "权威 locks 快照中目标 {target} 已无冲突持有者，但事务 "
                        "{tx} 的 catalog 缓存仍为 unavailable（最后事件 "
                        "{event} seq={seq}）；全局/目录锁释放未同步到该缓存，"
                        "DDL 会在缓存层永久等待。应刷新/失效该缓存条目并重试 "
                        "DDL，无需中止任何事务。".format(
                            target=record.target_key,
                            tx=record.waiter,
                            event=entry.last_event_id if entry is not None else "?",
                            seq=entry.last_event_seq if entry is not None else "?",
                        )
                    ),
                    detail={
                        "cache_status": record.cache_status,
                        "last_event_seq": entry.last_event_seq
                        if entry is not None
                        else None,
                        "last_event_type": entry.last_event_type.value
                        if entry is not None
                        else None,
                        "real_conflicting_owner_count": 0,
                        "suggested_cache_event": {
                            "tx_id": record.waiter,
                            "target": record.target_key,
                            "event_type": EventType.CACHE_UNLOCKED.value,
                            "seq": self._next_cache_seq(),
                        },
                        "follow_up": (
                            "refresh/invalidate the catalog cache entry and "
                            "retry the pending DDL; no lock abort is needed"
                        ),
                        "simulated": True,
                    },
                )
            )

        for record in resolved:
            if record.resolution != "grantable":
                continue
            raw.append(
                RecoveryActionRecord(
                    action_id="",
                    action_type="RETRY_WAIT",
                    target_tx=record.waiter,
                    target_key=record.target_key,
                    priority=PRIORITY_RETRY_WAIT,
                    reason=(
                        "等待边 {edge} 指向 {target}，但当前 locks 快照中没有任何"
                        "冲突锁（观测 blocker={blocker}，缓存状态 "
                        "cache={cache}）；请求现在即可授予，应取消陈旧等待并"
                        "立即重试锁获取。".format(
                            edge=record.edge_id,
                            target=record.target_key,
                            blocker=record.observed_blocker or "none",
                            cache=record.cache_status,
                        )
                    ),
                    detail={
                        "edge_id": record.edge_id,
                        "observed_blocker": record.observed_blocker,
                        "cache_status": record.cache_status,
                        "grantable_now": True,
                        "simulated": True,
                    },
                )
            )

        for candidate in candidates:
            raw.append(
                RecoveryActionRecord(
                    action_id="",
                    action_type="ABORT_TRANSACTION",
                    target_tx=candidate.victim,
                    target_key=None,
                    priority=PRIORITY_ABORT,
                    reason=candidate.victim_reason,
                    detail={
                        "candidate_id": candidate.candidate_id,
                        "cycle": list(candidate.cycle),
                        "cross_database": candidate.cross_database,
                        "escalation_involved": candidate.escalation_involved,
                        "breaks_cycle": True,
                        "alternative_victims": [
                            tx_id
                            for tx_id in candidate.cycle
                            if tx_id != candidate.victim
                        ],
                        "simulated": True,
                    },
                )
            )

        raw.sort(
            key=lambda action: (
                action.priority,
                action.action_type,
                action.target_tx or "",
                action.target_key or "",
            )
        )
        for index, action in enumerate(raw, start=1):
            action.action_id = "ACT-{0:03d}".format(index)
        return raw

    # -------------------------------------------------------------- public

    def analyze(self) -> AnalysisReport:
        target_owners = self.compute_target_owners()
        resolved = [self._resolve_edge(edge) for edge in self.scenario.wait_edges]
        graph, pair_edges = self._build_graph(resolved)
        cycles = self.find_cycles(graph)
        candidates = self._build_candidates(cycles, pair_edges)
        transactions = self._build_transactions(resolved, graph, candidates)
        actions = self._build_actions(resolved, candidates)

        continuable = [tx.tx_id for tx in transactions if tx.continuable]
        blocked = [tx.tx_id for tx in transactions if tx.status == "blocked"]

        summary: Dict[str, int] = {
            "databases": len(self.scenario.databases),
            "relations": len(self.scenario.relations),
            "transactions": len(self.scenario.transactions),
            "locks": len(self.scenario.locks),
            "wait_edges": len(self.scenario.wait_edges),
            "cache_events": len(self.scenario.cache_events),
            "resolved_real_waits": sum(
                1 for edge in resolved if edge.resolution == "real_wait"
            ),
            "stale_cache_waits": sum(
                1 for edge in resolved if edge.resolution == "stale_cache"
            ),
            "grantable_waits": sum(
                1 for edge in resolved if edge.resolution == "grantable"
            ),
            "cross_database_edges": sum(1 for edge in resolved if edge.cross_database),
            "deadlock_candidates": len(candidates),
            "deadlocked_transactions": sum(
                1 for tx in transactions if tx.in_deadlock
            ),
            "continuable_transactions": len(continuable),
            "blocked_transactions": len(blocked),
            "recovery_actions": len(actions),
        }

        return AnalysisReport(
            description=self.scenario.description,
            victim_policy=self.policy,
            summary=summary,
            target_owners=target_owners,
            wait_edges=resolved,
            wait_graph=graph,
            deadlock_candidates=candidates,
            transactions=transactions,
            continuable_transactions=continuable,
            blocked_transactions=blocked,
            recovery_actions=actions,
            warnings=sorted(set(self.warnings)),
        )


def analyze_dict(
    data: Dict[str, Any], victim_policy: Optional[str] = None
) -> AnalysisReport:
    """Convenience entry point: raw JSON-like scenario dict -> report."""
    scenario = Scenario.from_dict(data)
    return CatalogLockAnalyzer(scenario, victim_policy=victim_policy).analyze()
