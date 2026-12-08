"""Command line entry point: ``python -m catalog_lock_validator scenario.json``."""

from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from .analyzer import POLICIES, CatalogLockAnalyzer
from .models import Scenario
from .render import render_report


def load_scenario(path: str) -> Scenario:
    """Load a scenario JSON file, or read JSON from stdin when path is ``-``."""
    if path == "-":
        data = json.load(sys.stdin)
    else:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    return Scenario.from_dict(data)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m catalog_lock_validator",
        description=(
            "Validate simulated shared-catalog lock wait chains, stale cache "
            "state and deadlock candidates."
        ),
    )
    parser.add_argument(
        "scenario",
        help="Path to a scenario JSON file (use '-' to read JSON from stdin).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the full structured report as JSON instead of text.",
    )
    parser.add_argument(
        "--policy",
        choices=list(POLICIES),
        default=None,
        help="Deadlock victim selection policy (overrides the scenario value).",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        scenario = load_scenario(args.scenario)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print("error: cannot load scenario: {0}".format(exc), file=sys.stderr)
        return 2

    report = CatalogLockAnalyzer(scenario, victim_policy=args.policy).analyze()
    if args.json:
        print(report.to_json())
    else:
        print(render_report(report))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
