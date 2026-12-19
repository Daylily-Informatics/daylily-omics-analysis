from __future__ import annotations

import json
from pathlib import Path

from daylily_omics_analysis import hiomr2_truvari_component_status as status
from daylily_omics_analysis.truvari_profiles import STRICT


def test_success_receipt_authorizes_complete_nonvcf_benchmark_evidence(
    tmp_path: Path,
) -> None:
    root = tmp_path / "query" / STRICT.name
    provenance = {
        "assessment": {"assessment_id": "assessment-v1-" + "a" * 64},
        "profile": STRICT.name, "parameters": STRICT.parameters(),
        "runtime_versions": {"truvari": "Truvari v5.4.0", "bcftools": "bcftools 1.23.1", "python": "3.11.15"},
    }
    (root / "truvari").mkdir(parents=True)
    (root / "terminal_receipt.json").write_text(
        json.dumps(
            {
                "status": "SUCCESS",
                **provenance,
                "query_name": "sniffles2",
                "query_sample": "AU-1",
                "attempted_command": ["truvari", "bench", *STRICT.arguments()],
                "exit_code": 0,
            }
        ),
        encoding="utf-8",
    )
    (root / "parameters.json").write_text(
        json.dumps({"query_sample": "AU-1", "sample_id": "HG002", **provenance}),
        encoding="utf-8",
    )
    (root / "truvari.log").write_text("return_code=0\n", encoding="utf-8")
    (root / "truvari" / "summary.json").write_text("{}\n", encoding="utf-8")
    (root / "truvari" / "log.txt").write_text("Stats:\n{}\n", encoding="utf-8")
    (root / "benchmark_exclusions.tsv").write_text(
        "reason\tcount\nnone\t0\n", encoding="utf-8"
    )

    receipt = status.create_receipt(
        query_root=root,
        output=tmp_path / "receipt.json",
        analysis_unit_uid="AU-1",
        sample_id="HG002",
        query_name="sniffles2",
    )

    assert receipt["status"] == "PASS"
    assert {artifact["role"] for artifact in receipt["artifacts"]} == {
        "terminal_receipt",
        "parameters",
        "execution_log",
        "summary",
        "native_log",
        "benchmark_exclusions",
    }
