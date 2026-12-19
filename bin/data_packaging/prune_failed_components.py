#!/usr/bin/env python3
"""Plan or execute recoverable receipt- and rule-scoped quarantine."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from daylily_omics_analysis.component_pruning import (  # noqa: E402
    execute_component_prune,
    parse_rule_csv,
    plan_component_prune,
)
from daylily_omics_analysis.failed_component_pruning import (  # noqa: E402
    FailedComponentPruningError,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analysis-root", type=Path, required=True)
    parser.add_argument(
        "--include-status", action="append", choices=("FAIL", "NO_CALL"), default=[]
    )
    parser.add_argument("--zero-rules-csv")
    parser.add_argument("--snakemake-summary", type=Path)
    parser.add_argument("--expected-failure-count", type=int)
    parser.add_argument("--expected-no-call-count", type=int)
    parser.add_argument("--expected-plan-sha256")
    parser.add_argument("--plan-only", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        rules = parse_rule_csv(args.zero_rules_csv) if args.zero_rules_csv else ()
        common = {
            "receipt_statuses": args.include_status,
            "zero_rules": rules,
            "snakemake_summary": args.snakemake_summary,
            "expected_failure_count": args.expected_failure_count,
            "expected_no_call_count": args.expected_no_call_count,
        }
        if args.plan_only:
            payload = plan_component_prune(args.analysis_root, **common)
        else:
            if not args.expected_plan_sha256:
                raise FailedComponentPruningError(
                    "live component pruning requires DAYOA_EXPECTED_PRUNE_PLAN_SHA256"
                )
            payload = execute_component_prune(
                args.analysis_root,
                expected_plan_sha256=args.expected_plan_sha256,
                **common,
            )
    except (FailedComponentPruningError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
