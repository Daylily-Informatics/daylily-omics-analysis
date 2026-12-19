#!/usr/bin/env python3
"""Materialize a receipt-validated gate for HIOMR2 realigned-SR QC.

The Hybrid caller may legally terminate without an RSR CRAM.  Generic CRAM QC
therefore cannot statically require that CRAM: doing so converts a recorded
component outcome into a misleading Snakemake missing-input failure.  This
small checkpoint payload makes the distinction explicit.  A PASS gate proves
that the receipt authorizes the exact published CRAM and CRAI; a non-PASS gate
is still a valid, reportable terminal state.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from daylily_omics_analysis.hiomr2_component_status import (
    Hiomr2ComponentStatusError,
    load_component_receipt,
)


class RsrQcGateError(ValueError):
    """Raised when an RSR receipt cannot safely authorize generic QC."""


def _artifact_paths(receipt: dict[str, object]) -> dict[str, Path]:
    artifacts = receipt.get("artifacts")
    if not isinstance(artifacts, list):
        raise RsrQcGateError("validated component receipt has no artifact list")
    paths: dict[str, Path] = {}
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            raise RsrQcGateError("validated component receipt has a non-object artifact")
        role = str(artifact.get("role") or "")
        path = Path(str(artifact.get("path") or ""))
        if not role or not path.is_absolute():
            raise RsrQcGateError("validated component receipt has an invalid artifact")
        paths[role] = path
    return paths


def build_gate(
    *,
    receipt_path: Path,
    analysis_unit: str,
    sample_id: str,
    cram: Path,
    crai: Path,
) -> dict[str, object]:
    try:
        receipt = load_component_receipt(
            receipt_path,
            validate_artifacts=True,
            expected_analysis_unit_uid=analysis_unit,
            expected_sample_id=sample_id,
            expected_component_id="hybrid_rsr",
        )
    except Hiomr2ComponentStatusError as exc:
        raise RsrQcGateError(f"invalid hybrid_rsr receipt: {exc}") from exc

    status = str(receipt["status"])
    payload: dict[str, object] = {
        "schema": "dayoa.hiomr2_rsr_qc_gate/1.0",
        "analysis_unit_uid": analysis_unit,
        "sample_id": sample_id,
        "component_id": "hybrid_rsr",
        "component_status": status,
        "receipt_path": str(receipt_path.resolve()),
        "qc_status": "NOT_APPLICABLE",
    }
    if status != "PASS":
        payload["reason_code"] = str(
            dict(receipt["reason"]).get("code", "UNAVAILABLE")
        )
        payload["reason_message"] = str(
            dict(receipt["reason"]).get("message", "RSR is unavailable")
        )
        return payload

    artifacts = _artifact_paths(receipt)
    expected = {
        # The terminal `hybrid_rsr` publication receipt owns its independent
        # copy as rsr_cram/rsr_cram_index.  The upstream hybrid-core receipt
        # uses the realigned_short_read_* roles; accepting those here would
        # accidentally authorize the wrong publication boundary.
        "rsr_cram": cram.resolve(),
        "rsr_cram_index": crai.resolve(),
    }
    for role, expected_path in expected.items():
        observed_path = artifacts.get(role)
        if observed_path is None:
            raise RsrQcGateError(
                f"PASS hybrid_rsr receipt does not authorize {role!r}"
            )
        if observed_path.resolve() != expected_path:
            raise RsrQcGateError(
                f"PASS hybrid_rsr receipt authorizes {role} at {observed_path}, "
                f"not the requested QC path {expected_path}"
            )
        if not expected_path.is_file() or expected_path.stat().st_size <= 0:
            raise RsrQcGateError(
                f"PASS hybrid_rsr receipt authorizes a missing or empty {role}: "
                f"{expected_path}"
            )

    payload.update(
        {
            "qc_status": "PASS",
            "cram": str(expected["rsr_cram"]),
            "crai": str(expected["rsr_cram_index"]),
        }
    )
    return payload


def write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as handle:
        json.dump(payload, handle, sort_keys=True, indent=2)
        handle.write("\n")
        temporary_path = Path(handle.name)
    os.replace(temporary_path, path)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--analysis-unit", required=True)
    parser.add_argument("--sample-id", required=True)
    parser.add_argument("--cram", required=True, type=Path)
    parser.add_argument("--crai", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        payload = build_gate(
            receipt_path=args.receipt,
            analysis_unit=args.analysis_unit,
            sample_id=args.sample_id,
            cram=args.cram,
            crai=args.crai,
        )
        write_json(args.output, payload)
    except RsrQcGateError as exc:
        raise SystemExit(f"hiomr2-rsr-qc-gate: error: {exc}") from exc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
