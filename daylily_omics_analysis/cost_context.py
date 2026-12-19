"""Resolve and verify the canonical DYEC cost context for DayOA.

DYEC owns cluster and cost-center resolution.  DayOA only consumes the
canonical values handed to it at the execution boundary and verifies the
deterministic binding before a remote Slurm submission.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import warnings
from collections.abc import Mapping
from dataclasses import dataclass


COST_CONTEXT_SCHEMA_VERSION = "dyec.cost_context.v1"
_COST_CENTER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@+-]{0,127}$")


class CostContextError(ValueError):
    """Raised when the execution cost context is missing or inconsistent."""


def _required_text(value: object, field: str) -> str:
    text = str(value or "")
    if not text:
        raise CostContextError(f"{field} is required")
    if text != text.strip():
        raise CostContextError(f"{field} must not contain surrounding whitespace")
    return text


def _validate_cost_center(value: object) -> str:
    text = _required_text(value, "cost center")
    if not _COST_CENTER_RE.fullmatch(text) or any(ch.isspace() for ch in text):
        raise CostContextError(
            "cost center must start with a letter or number and contain only "
            "letters, numbers, '.', '_', ':', '@', '+', or '-'."
        )
    if text == "idle":
        raise CostContextError("'idle' is a reserved system cost center")
    return text


@dataclass(frozen=True)
class CostContext:
    """The identities and hash bound to one DayOA execution."""

    cluster: str
    cluster_budget: str
    cost_center: str
    context_sha256: str
    legacy_aliases_used: tuple[str, ...] = ()

    def canonical_payload(self) -> dict[str, str]:
        return {
            "schema_version": COST_CONTEXT_SCHEMA_VERSION,
            "cluster": self.cluster,
            "cluster_budget": self.cluster_budget,
            "cost_center": self.cost_center,
        }

    def to_dict(self) -> dict[str, str]:
        return {
            **self.canonical_payload(),
            "context_sha256": self.context_sha256,
        }


def context_sha256(payload: Mapping[str, str]) -> str:
    """Hash the canonical identity payload exactly as DYEC does."""

    canonical = {
        "schema_version": payload["schema_version"],
        "cluster": payload["cluster"],
        "cluster_budget": payload["cluster_budget"],
        "cost_center": payload["cost_center"],
    }
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _warn_alias(name: str) -> None:
    warnings.warn(
        f"{name} is deprecated; use DYEC_COST_CENTER_NAME",
        DeprecationWarning,
        stacklevel=3,
    )


def resolve_cost_context(
    environ: Mapping[str, str] | None = None,
    *,
    cluster_budget_name: str | None = None,
    cost_center: str | None = None,
    execution: str | None = None,
    expected_hash: str | None = None,
) -> CostContext | None:
    """Resolve canonical identities from explicit values and the environment.

    ``DAY_PROJECT`` and ``DAYLILY_COST_CENTER`` are deliberately narrow,
    deprecated aliases for the cost-center value at the DayOA boundary.  They
    never provide the cluster budget name.  A remote Slurm execution must have
    both canonical identities.
    """

    env = os.environ if environ is None else environ
    canonical_budget_raw = (
        cluster_budget_name
        if cluster_budget_name is not None
        else env.get("DYEC_CLUSTER_BUDGET_NAME")
    )
    canonical_cost_raw = (
        cost_center if cost_center is not None else env.get("DYEC_COST_CENTER_NAME")
    )

    aliases: list[tuple[str, str]] = []
    for name in ("DAY_PROJECT", "DAYLILY_COST_CENTER"):
        value = env.get(name)
        if value is not None and value != "":
            alias = _validate_cost_center(value)
            _warn_alias(name)
            aliases.append((name, alias))

    alias_values = {value for _name, value in aliases}
    if len(alias_values) > 1:
        details = ", ".join(f"{name}={value!r}" for name, value in aliases)
        raise CostContextError(
            "deprecated cost-center aliases disagree; remove the aliases or make "
            f"them identical ({details})"
        )
    alias_value = next(iter(alias_values), None)
    if canonical_cost_raw not in (None, "") and alias_value is not None:
        canonical_cost = _validate_cost_center(canonical_cost_raw)
        if canonical_cost != alias_value:
            raise CostContextError(
                "DYEC_COST_CENTER_NAME conflicts with deprecated cost-center alias"
            )
    elif canonical_cost_raw not in (None, ""):
        canonical_cost = _validate_cost_center(canonical_cost_raw)
    else:
        canonical_cost = alias_value

    budget = None
    if canonical_budget_raw not in (None, ""):
        budget = _required_text(canonical_budget_raw, "DYEC_CLUSTER_BUDGET_NAME")

    if execution == "slurm" and (budget is None or canonical_cost is None):
        missing = []
        if budget is None:
            missing.append("DYEC_CLUSTER_BUDGET_NAME")
        if canonical_cost is None:
            missing.append("DYEC_COST_CENTER_NAME")
        raise CostContextError(
            "remote Slurm execution requires " + " and ".join(missing)
        )
    if budget is None or canonical_cost is None:
        return None

    context = {
        "schema_version": COST_CONTEXT_SCHEMA_VERSION,
        "cluster": budget,
        "cluster_budget": budget,
        "cost_center": canonical_cost,
    }
    digest = context_sha256(context)
    supplied_hash = expected_hash or env.get("DYEC_COST_CONTEXT_SHA256")
    if supplied_hash not in (None, "") and supplied_hash != digest:
        raise CostContextError(
            "DYEC_COST_CONTEXT_SHA256 does not match the canonical cost context"
        )
    return CostContext(
        cluster=budget,
        cluster_budget=budget,
        cost_center=canonical_cost,
        context_sha256=digest,
        legacy_aliases_used=tuple(name for name, _value in aliases),
    )


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--execution",
        choices=("local", "slurm"),
        default="local",
        help="require both canonical identities for slurm",
    )
    args = parser.parse_args(argv)
    try:
        context = resolve_cost_context(execution=args.execution)
    except CostContextError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if context is not None:
        print(json.dumps(context.to_dict(), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
