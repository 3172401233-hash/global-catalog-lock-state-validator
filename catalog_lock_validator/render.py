"""Plain-text rendering of an :class:`~catalog_lock_validator.report.AnalysisReport`."""

from typing import List

from .report import AnalysisReport


def _rule(char: str = "=", width: int = 78) -> str:
    return char * width


def render_report(report: AnalysisReport) -> str:
    out: List[str] = []
    out.append(_rule())
    out.append("CATALOG LOCK WAIT-CHAIN VALIDATOR  (simulation only)")
    out.append(_rule())
    out.append(
        "NOTICE: all catalog/lock/cache state is simulated offline data; "
        "no database is contacted."
    )
    if report.description:
        out.append("Scenario: {0}".format(report.description))
    out.append("Victim policy: {0}".format(report.victim_policy))
    out.append("")

    out.append("[1] Overview")
    for key, value in report.summary.items():
        out.append("    - {0}: {1}".format(key, value))
    out.append("")

    out.append("[2] Real catalog lock owners (authoritative locks snapshot)")
    for target in report.target_owners:
        if not target.owners:
            out.append(
                "    {target:<30} owners=NONE (no real conflicting owner)".format(
                    target=target.target_key
                )
            )
            continue
        out.append(
            "    {target:<30} owners={count}".format(
                target=target.target_key, count=target.real_owner_count
            )
        )
        for owner in target.owners:
            out.append(
                "        * {owner} [{mode}] on {lock_target} "
                "lock={lock_id} overlap={overlap}{cross}".format(
                    owner=owner.owner,
                    mode=owner.mode,
                    lock_target=owner.lock_target_key,
                    lock_id=owner.lock_id,
                    overlap=owner.overlap,
                    cross=" CROSS-DATABASE" if owner.cross_database else "",
                )
            )
    out.append("")

    out.append("[3] Resolved wait edges")
    if not report.wait_edges:
        out.append("    (no wait edges)")
    for edge in report.wait_edges:
        out.append(
            "    {edge_id} {waiter} -> {target} mode={mode} kind={kind} "
            "resolution={resolution} cache={cache}".format(
                edge_id=edge.edge_id,
                waiter=edge.waiter,
                target=edge.target_key,
                mode=edge.requested_mode,
                kind=edge.kind,
                resolution=edge.resolution,
                cache=edge.cache_status,
            )
        )
        if edge.observed_blocker is not None:
            out.append(
                "        observed blocker: {blocker} (supported={supported})".format(
                    blocker=edge.observed_blocker,
                    supported=edge.observed_blocker_supported,
                )
            )
        for blocker in edge.blockers:
            out.append(
                "        real blocker: {owner} via {lock_id} {mode} on "
                "{lock_target} [{overlap}]{cross}".format(
                    owner=blocker.owner,
                    lock_id=blocker.lock_id,
                    mode=blocker.mode,
                    lock_target=blocker.lock_target_key,
                    overlap=blocker.overlap,
                    cross=(
                        "  CROSS-DATABASE ({0})".format(blocker.cross_scope)
                        if blocker.cross_database
                        else ""
                    ),
                )
            )
        if edge.cache_stale:
            out.append(
                "        STALE CACHE: cache says unavailable but no real "
                "conflicting owner exists"
            )
    out.append("")

    out.append("[4] Authoritative wait-for graph")
    for tx_id in sorted(report.wait_graph):
        successors = report.wait_graph[tx_id]
        out.append(
            "    {0} -> {1}".format(
                tx_id, ", ".join(successors) if successors else "(no wait)"
            )
        )
    out.append("")

    out.append("[5] Deadlock candidates")
    if not report.deadlock_candidates:
        out.append("    (no cycle in the authoritative wait graph)")
    for candidate in report.deadlock_candidates:
        flags = []
        if candidate.cross_database:
            flags.append("cross-database")
        if candidate.escalation_involved:
            flags.append("escalation race")
        cycle_text = " -> ".join(candidate.cycle) + " -> " + candidate.cycle[0]
        out.append(
            "    {cid}: cycle = {cycle} [{flags}]".format(
                cid=candidate.candidate_id,
                cycle=cycle_text,
                flags=", ".join(flags) if flags else "local",
            )
        )
        for link in candidate.links:
            out.append(
                "        link {waiter} -> {blocker} on {target} "
                "({mode}{from_mode} via {locks}){cross}".format(
                    waiter=link.waiter,
                    blocker=link.blocker,
                    target=link.target_key,
                    mode=link.requested_mode,
                    from_mode=(
                        " from " + link.from_mode if link.from_mode else ""
                    ),
                    locks=", ".join(link.lock_ids) if link.lock_ids else "derived",
                    cross=" CROSS-DB" if link.cross_database else "",
                )
            )
        out.append("        victim: {0}".format(candidate.victim))
        out.append("        reason: {0}".format(candidate.victim_reason))
    out.append("")

    out.append("[6] Transaction conclusions")
    for tx in report.transactions:
        extra: List[str] = []
        if tx.real_blockers:
            extra.append("blocked_by={0}".format(", ".join(tx.real_blockers)))
        if tx.chain_roots:
            extra.append("chain_roots={0}".format(", ".join(tx.chain_roots)))
        if tx.stale_cache_targets:
            extra.append(
                "stale_cache={0}".format(", ".join(tx.stale_cache_targets))
            )
        if tx.grantable_edge_ids:
            extra.append(
                "grantable_edges={0}".format(", ".join(tx.grantable_edge_ids))
            )
        out.append(
            "    {tx:<18} status={status:<13} continuable={cont!s:<5} "
            "ready_now={ready!s:<5} db={db} {extra}".format(
                tx=tx.tx_id,
                status=tx.status,
                cont=tx.continuable,
                ready=tx.ready_now,
                db=tx.database_id or "-",
                extra="; ".join(extra),
            )
        )
    out.append("")
    out.append(
        "    continuable transactions: {0}".format(
            ", ".join(report.continuable_transactions) or "(none)"
        )
    )
    out.append(
        "    genuinely blocked transactions: {0}".format(
            ", ".join(report.blocked_transactions) or "(none)"
        )
    )
    out.append("")

    out.append("[7] Recovery actions (ordered)")
    if not report.recovery_actions:
        out.append("    (no recovery action required)")
    for action in report.recovery_actions:
        out.append(
            "    {aid} [priority={priority}] {atype} tx={tx} target={target}".format(
                aid=action.action_id,
                priority=action.priority,
                atype=action.action_type,
                tx=action.target_tx or "-",
                target=action.target_key or "-",
            )
        )
        out.append("        {0}".format(action.reason))
    out.append("")

    if report.warnings:
        out.append("[8] Warnings")
        for warning in report.warnings:
            out.append("    ! {0}".format(warning))
        out.append("")

    out.append(_rule())
    out.append(
        "NOTE: every catalog/lock/cache state above is simulated input; "
        "this report is a rule-based diagnosis, not a live database verdict."
    )
    out.append(_rule())
    return "\n".join(out)
