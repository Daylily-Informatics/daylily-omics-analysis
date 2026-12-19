"""Optional native AWS budget telemetry; never an admission decision."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
import shlex
import subprocess
import sys


FIELDS = {
    "limit_amount": "DYEC_CLUSTER_BUDGET_LIMIT",
    "spent_amount": "DYEC_CLUSTER_BUDGET_USED",
    "percent_used": "DYEC_CLUSTER_BUDGET_PERCENT_USED",
    "currency": "DYEC_CLUSTER_BUDGET_CURRENCY",
    "observed_at": "DYEC_CLUSTER_BUDGET_OBSERVED_AT",
}


def budget_context() -> dict:
    """Project the observed environment, including explicit missing telemetry."""
    result = {"name": os.environ.get("DYEC_CLUSTER_BUDGET_NAME")}
    for key, variable in FIELDS.items():
        value = os.environ.get(variable)
        result[key] = None if value in (None, "", "NA") else value
    result["observation_status"] = os.environ.get("DYEC_CLUSTER_BUDGET_OBSERVATION_STATUS")
    result["observation_error"] = os.environ.get("DYEC_CLUSTER_BUDGET_OBSERVATION_ERROR") or None
    return result


def observe(name: str, region: str, *, local: bool = False) -> dict:
    receipt = {"name": name, "region": region, "status": "unavailable",
               **dict.fromkeys(FIELDS), "error": None}
    if local:
        receipt["status"] = "not_applicable"
        return receipt
    try:
        retained = os.environ.get("DYEC_CLUSTER_BUDGET_OBSERVATION_JSON")
        if retained:
            previous = json.loads(retained)
            if (previous["name"], previous["region"], previous["status"]) == (name, region, "observed"):
                return previous
        account = subprocess.run(
            ["aws", "sts", "get-caller-identity", "--query", "Account", "--output", "text"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        response = subprocess.run(
            ["aws", "budgets", "describe-budget", "--account-id", account,
             "--budget-name", name, "--region", region, "--output", "json"],
            check=True, capture_output=True, text=True,
        )
        budget = json.loads(response.stdout)["Budget"]
        limit = budget["BudgetLimit"]["Amount"]
        spent = budget["CalculatedSpend"]["ActualSpend"]["Amount"]
        receipt.update(status="observed", limit_amount=limit, spent_amount=spent,
                       percent_used=str((Decimal(spent) / Decimal(limit) * 100).quantize(Decimal("0.01"))),
                       currency=budget["BudgetLimit"]["Unit"],
                       observed_at=datetime.now(timezone.utc).isoformat())
    except (subprocess.CalledProcessError, OSError, ValueError, KeyError, ArithmeticError) as exc:
        receipt["error"] = (exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError)
                            else str(exc))
    return receipt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--local", action="store_true")
    args = parser.parse_args()
    receipt = observe(args.name, args.region, local=args.local)
    exports = {"DYEC_CLUSTER_BUDGET_OBSERVATION_JSON": json.dumps(receipt),
               "DYEC_CLUSTER_BUDGET_OBSERVATION_STATUS": receipt["status"],
               "DYEC_CLUSTER_BUDGET_OBSERVATION_ERROR": receipt["error"] or ""}
    for key, variable in FIELDS.items():
        # Existing textual headers use NA for absent amounts; JSON uses null.
        exports[variable] = str(receipt[key]) if receipt[key] is not None else (
            "NA" if key in {"limit_amount", "spent_amount", "percent_used"} else "")
    for variable, value in exports.items():
        print(f"export {variable}={shlex.quote(value)}")
    if receipt["error"]:
        print(f"Warning: optional cluster-budget observation unavailable: {receipt['error']}", file=sys.stderr)


if __name__ == "__main__":
    main()
