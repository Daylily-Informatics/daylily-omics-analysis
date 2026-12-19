from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from daylily_omics_analysis.cost_context import (
    COST_CONTEXT_SCHEMA_VERSION,
    CostContextError,
    context_sha256,
    resolve_cost_context,
)


def test_canonical_context_matches_dyec_hash_payload() -> None:
    env = {
        "DYEC_CLUSTER_BUDGET_NAME": "pclu-19074",
        "DYEC_COST_CENTER_NAME": "pclu-19074-ccenter",
    }
    context = resolve_cost_context(env, execution="slurm")
    assert context is not None
    payload = {
        "schema_version": COST_CONTEXT_SCHEMA_VERSION,
        "cluster": "pclu-19074",
        "cluster_budget": "pclu-19074",
        "cost_center": "pclu-19074-ccenter",
    }
    expected = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert context.canonical_payload() == payload
    assert context.context_sha256 == expected
    assert context_sha256(payload) == expected
    assert context.to_dict() == {**payload, "context_sha256": expected}


def test_deprecated_cost_center_alias_warns_and_maps_only_cost_center() -> None:
    with pytest.warns(DeprecationWarning, match="DAY_PROJECT"):
        context = resolve_cost_context(
            {
                "DYEC_CLUSTER_BUDGET_NAME": "pclu-19074",
                "DAY_PROJECT": "pclu-19074-ccenter",
            },
            execution="slurm",
        )
    assert context is not None
    assert context.cluster_budget == "pclu-19074"
    assert context.cost_center == "pclu-19074-ccenter"


def test_matching_aliases_warn_but_conflicting_aliases_fail() -> None:
    with pytest.warns(DeprecationWarning):
        context = resolve_cost_context(
            {
                "DYEC_CLUSTER_BUDGET_NAME": "pclu-19074",
                "DYEC_COST_CENTER_NAME": "pclu-19074-ccenter",
                "DAY_PROJECT": "pclu-19074-ccenter",
                "DAYLILY_COST_CENTER": "pclu-19074-ccenter",
            },
            execution="slurm",
        )
    assert context is not None
    with pytest.raises(CostContextError, match="aliases disagree"):
        resolve_cost_context(
            {
                "DYEC_CLUSTER_BUDGET_NAME": "pclu-19074",
                "DAY_PROJECT": "first-ccenter",
                "DAYLILY_COST_CENTER": "second-ccenter",
            },
            execution="slurm",
        )


def test_remote_slurm_requires_both_canonical_identities() -> None:
    with pytest.raises(CostContextError, match="DYEC_CLUSTER_BUDGET_NAME"):
        resolve_cost_context(
            {"DYEC_COST_CENTER_NAME": "pclu-19074-ccenter"}, execution="slurm"
        )
    with pytest.raises(CostContextError, match="DYEC_COST_CENTER_NAME"):
        resolve_cost_context(
            {"DYEC_CLUSTER_BUDGET_NAME": "pclu-19074"}, execution="slurm"
        )


def test_generic_budget_variables_are_not_an_implicit_contract() -> None:
    with pytest.raises(CostContextError, match="DYEC_CLUSTER_BUDGET_NAME"):
        resolve_cost_context(
            {
                "PROJECT": "pclu-19074",
                "TOTAL_BUDGET": "1",
                "USED_BUDGET": "0",
                "PERCENT_USED": "0",
            },
            execution="slurm",
        )


def test_context_hash_drift_fails_before_submission() -> None:
    with pytest.raises(CostContextError, match="does not match"):
        resolve_cost_context(
            {
                "DYEC_CLUSTER_BUDGET_NAME": "pclu-19074",
                "DYEC_COST_CENTER_NAME": "pclu-19074-ccenter",
                "DYEC_COST_CONTEXT_SHA256": "0" * 64,
            },
            execution="slurm",
        )


def test_packaged_slurm_profile_payloads_remain_byte_identical() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    for relative_path in (
        "templates/profile_env.bash",
        "templates/status-scontrols.sh",
    ):
        source = repo_root / "config/day_profiles/slurm" / relative_path
        packaged = repo_root / "config/day_profiles/slurm_rhel" / relative_path
        assert source.read_bytes() == packaged.read_bytes(), relative_path
