from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from daylily_omics_analysis import hiomr2_component_status as status


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "workflow/scripts/hiomr2_rsr_qc_gate.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("hiomr2_rsr_qc_gate", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _receipt(
    tmp_path: Path, *, artifact_roles: tuple[str, str], component_status: str
) -> tuple[Path, Path, Path]:
    cram = tmp_path / "AU-1-rsr.cram"
    crai = tmp_path / "AU-1-rsr.cram.crai"
    cram.write_bytes(b"realigned-short-read-cram\n")
    crai.write_bytes(b"realigned-short-read-crai\n")
    attempted = component_status != "FAIL"
    payload = status.make_component_receipt(
        analysis_unit_uid="AU-1",
        sample_id="AU-1",
        component_id="hybrid_rsr",
        status=component_status,
        outcome="called" if component_status == "PASS" else "not_attempted",
        execution_attempted=attempted,
        tool_name="fixture",
        tool_version="1",
        source_return_code=0 if attempted else None,
        reason_code="CALLED" if attempted else "UPSTREAM_COMPONENT_FAILED",
        reason_message="fixture receipt",
        upstream_component_ids=[] if attempted else ["hybrid_core"],
        command=["fixture"] if attempted else [],
        completion_kind="caller_exit" if attempted else "dependency_evaluation",
        completion_evidence=["exit=0"] if attempted else [],
        artifacts=(
            [
                status.artifact_record(artifact_roles[0], cram),
                status.artifact_record(artifact_roles[1], crai),
            ]
            if component_status == "PASS"
            else []
        ),
        generated_at_utc="2026-09-01T00:00:00Z",
    )
    receipt = tmp_path / "hybrid_rsr.component-status.json"
    status.write_component_receipt(receipt, payload)
    return receipt, cram, crai


def test_pass_gate_requires_the_terminal_rsr_artifact_roles(tmp_path: Path) -> None:
    module = _load_module()
    receipt, cram, crai = _receipt(
        tmp_path, artifact_roles=("rsr_cram", "rsr_cram_index"), component_status="PASS"
    )

    gate = module.build_gate(
        receipt_path=receipt, analysis_unit="AU-1", sample_id="AU-1", cram=cram, crai=crai
    )

    assert gate["component_status"] == "PASS"
    assert gate["qc_status"] == "PASS"
    assert gate["cram"] == str(cram.resolve())


def test_pass_gate_rejects_upstream_artifact_role_names(tmp_path: Path) -> None:
    module = _load_module()
    receipt, cram, crai = _receipt(
        tmp_path,
        artifact_roles=("realigned_short_read_cram", "realigned_short_read_cram_index"),
        component_status="PASS",
    )

    with pytest.raises(module.RsrQcGateError, match="rsr_cram"):
        module.build_gate(
            receipt_path=receipt, analysis_unit="AU-1", sample_id="AU-1", cram=cram, crai=crai
        )


def test_failed_rsr_is_a_valid_not_applicable_gate(tmp_path: Path) -> None:
    module = _load_module()
    receipt, cram, crai = _receipt(
        tmp_path, artifact_roles=("rsr_cram", "rsr_cram_index"), component_status="FAIL"
    )

    gate = module.build_gate(
        receipt_path=receipt, analysis_unit="AU-1", sample_id="AU-1", cram=cram, crai=crai
    )

    assert gate["component_status"] == "FAIL"
    assert gate["qc_status"] == "NOT_APPLICABLE"
