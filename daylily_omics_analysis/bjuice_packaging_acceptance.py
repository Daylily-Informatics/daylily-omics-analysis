"""Evaluate Bjuice v1 analytical-packaging terminal receipts.

This is an explicit catalog completion gate.  Terminal package rules retain
receipt-first behavior so the DAG can finish and report every AU outcome.  The
catalog selects this checker as its final target; it returns nonzero unless all
required packaging receipts are PASS.
"""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from daylily_omics_analysis.terminal_branch import SCHEMA


class PackagingAcceptanceError(RuntimeError):
    """A package completion receipt cannot authorize catalog success."""


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def evaluate(receipts: Sequence[Path]) -> dict[str, object]:
    """Return a durable pass/fail decision for the supplied package receipts."""
    if not receipts:
        raise PackagingAcceptanceError("at least one packaging terminal receipt is required")

    observed: list[dict[str, str]] = []
    seen: set[Path] = set()
    for receipt_path in receipts:
        resolved = receipt_path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        try:
            payload = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise PackagingAcceptanceError(
                f"cannot read packaging terminal receipt {resolved}: {error}"
            ) from error
        if payload.get("schema") != SCHEMA:
            raise PackagingAcceptanceError(f"unsupported packaging terminal receipt: {resolved}")
        status = payload.get("status")
        if status not in {"PASS", "FAIL", "NO_CALL", "NOT_CONFIGURED"}:
            raise PackagingAcceptanceError(f"invalid packaging receipt status in {resolved}: {status!r}")
        observed.append(
            {
                "path": str(resolved),
                "branch": str(payload.get("branch", "")),
                "status": status,
                "reason": str(payload.get("reason", "")),
            }
        )

    failures = [receipt for receipt in observed if receipt["status"] != "PASS"]
    return {
        "schema": "dayoa.bjuice_packaging_acceptance/1.0",
        "status": "PASS" if not failures else "FAIL",
        "reason": "ALL_PACKAGING_RECEIPTS_PASS" if not failures else "PACKAGING_RECEIPTS_NOT_PASS",
        "evaluated_at_utc": datetime.now(timezone.utc).isoformat(),
        "receipts": observed,
        "failures": failures,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipts", nargs="+", type=Path, required=True)
    parser.add_argument("--decision", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        decision = evaluate(args.receipts)
    except PackagingAcceptanceError as error:
        decision = {
            "schema": "dayoa.bjuice_packaging_acceptance/1.0",
            "status": "FAIL",
            "reason": "PACKAGING_RECEIPT_INVALID",
            "evaluated_at_utc": datetime.now(timezone.utc).isoformat(),
            "error": str(error),
            "receipts": [],
            "failures": [],
        }
    _write_json(args.decision, decision)
    return 0 if decision["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
