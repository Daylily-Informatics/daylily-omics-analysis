"""Aggregate receipt-authorized Ganon2 SR/LR result directories."""

from __future__ import annotations

import argparse
import csv
import shutil
from pathlib import Path

from daylily_omics_analysis.hiomr2_component_status import load_component_receipt


class Ganon2ComponentResultError(RuntimeError):
    """Raised when a Ganon2 component result violates its receipt contract."""


ROLE_TO_FIELDS = {
    "legacy_summary": None,
    "read_outcomes": None,
    "top_hits": None,
    "sankey_edges": None,
}

TOP_HIT_DISPLAY_FIELDS = [
    "Sample",
    "AU",
    "aligner",
    "deduper",
    "read_set",
    "modality",
    "platform",
    "read_layout",
    "rank",
    "status",
    "hierarchy",
    "screening_layer",
    "taxonomy",
    "taxonomic_rank",
    "taxon",
    "target",
    "assigned_reads",
    "candidate_read_fraction",
    "candidate_read_pct",
]

OUTCOME_PLOT_FIELDS = [
    "Sample",
    "AnalysisUnitUID",
    "modality",
    "residual_host_qc_hit",
    "classified_unresolved_queries",
    "primary_biological_hit",
    "microbiome_rescue_hit",
    "no_ganon_hit",
    "entity_scope",
    "declared_grain",
]


def _read_tsv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        if not reader.fieldnames:
            raise Ganon2ComponentResultError(f"TSV has no header: {path}")
        return list(reader.fieldnames), [dict(row) for row in reader]


def _write_tsv(path: Path, fields: list[str], rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, delimiter="\t")
        writer.writeheader()
        writer.writerows(rows)


def _component_input_contract(
    receipt: dict[str, object],
) -> tuple[str, str, str, str, str, str, str]:
    artifacts = {
        str(artifact["role"]): Path(str(artifact["path"]))
        for artifact in receipt["artifacts"]
    }
    path = artifacts["input_contract"]
    fields, rows = _read_tsv(path)
    expected = [
        "modality",
        "platform",
        "read_layout",
        "input_mode",
        "max_candidate_mapq",
        "aligner",
        "deduper",
        "read_set",
    ]
    if fields != expected or len(rows) != 1:
        raise Ganon2ComponentResultError(
            f"Ganon2 component input contract is malformed: {path}"
        )
    row = rows[0]
    return (
        row["platform"],
        row["read_layout"],
        row["input_mode"],
        row["max_candidate_mapq"],
        row["aligner"],
        row["deduper"],
        row["read_set"],
    )


def aggregate_results(
    *,
    result_roots: list[Path],
    legacy_output: Path,
    outcomes_output: Path,
    outcome_plot_output: Path,
    top_hits_output: Path,
    sankey_output: Path,
    native_logs_dir: Path,
) -> dict[str, int]:
    if not result_roots:
        raise Ganon2ComponentResultError("at least one Ganon2 result root is required")
    by_role: dict[str, tuple[list[str] | None, list[dict[str, str]]]] = {
        role: (None, []) for role in ROLE_TO_FIELDS
    }
    seen_components: set[tuple[str, str, str, str, str]] = set()
    sample_id_by_analysis_unit: dict[str, str] = {}
    passed = 0
    failed = 0
    failed_receipts: list[dict[str, object]] = []
    native_logs_dir.mkdir(parents=True, exist_ok=True)
    for root_value in result_roots:
        root = root_value.resolve()
        receipt = load_component_receipt(
            root / "component-status.json", validate_artifacts=True
        )
        component_id = str(receipt["component_id"])
        analysis_unit_uid = str(receipt["analysis_unit_uid"])
        sample_id = str(receipt["sample_id"])
        previous_sample_id = sample_id_by_analysis_unit.setdefault(
            analysis_unit_uid, sample_id
        )
        if previous_sample_id != sample_id:
            raise Ganon2ComponentResultError(
                "Ganon2 SR/LR receipts map one analysis unit to multiple "
                f"sample IDs: {analysis_unit_uid!r}"
            )
        if component_id not in {"ganon2_sr", "ganon2_lr"}:
            raise Ganon2ComponentResultError(
                f"unexpected Ganon2 component ID: {component_id!r}"
            )
        aligner, deduper, read_set = _component_input_contract(receipt)[-3:]
        component_key = (analysis_unit_uid, component_id, aligner, deduper, read_set)
        log_stem = ".".join(component_key)
        if component_key in seen_components:
            raise Ganon2ComponentResultError(
                f"duplicate Ganon2 component result: {component_id!r}"
            )
        seen_components.add(component_key)
        if receipt["status"] != "PASS":
            failed += 1
            failed_receipts.append(receipt)
            failure_artifacts = {
                str(artifact["role"]): Path(str(artifact["path"]))
                for artifact in receipt["artifacts"]
            }
            if "failure_log" in failure_artifacts:
                shutil.copyfile(
                    failure_artifacts["failure_log"],
                    native_logs_dir
                    / f"{log_stem}.failure.log",
                )
            continue
        passed += 1
        artifacts = {
            str(artifact["role"]): Path(str(artifact["path"]))
            for artifact in receipt["artifacts"]
        }
        missing = sorted((set(ROLE_TO_FIELDS) | {"multiqc_log"}) - set(artifacts))
        if missing:
            raise Ganon2ComponentResultError(
                f"PASS {component_id} receipt lacks artifacts: {missing!r}"
            )
        for role in ROLE_TO_FIELDS:
            fields, rows = _read_tsv(artifacts[role])
            if role == "read_outcomes" and "host_compatible_taxon_queries" in fields:
                raise Ganon2ComponentResultError(
                    "Ganon2 outcomes retain the removed ancestry exclusion; "
                    "regenerate the component with the pinned DayOA release"
                )
            if role == "read_outcomes" and not {
                "classified_unresolved_queries",
                "non_host_assigned_queries",
            }.issubset(fields):
                raise Ganon2ComponentResultError(
                    "Ganon2 outcomes lack the query-accounting fields; "
                    "regenerate the component with the pinned DayOA release"
                )
            expected_fields, collected = by_role[role]
            if expected_fields is None:
                expected_fields = fields
            elif fields != expected_fields:
                raise Ganon2ComponentResultError(
                    f"Ganon2 {role} headers differ between SR/LR results"
                )
            collected.extend(rows)
            by_role[role] = (expected_fields, collected)
        shutil.copyfile(
            artifacts["multiqc_log"],
            native_logs_dir / f"{log_stem}.multiqc.log",
        )

    default_fields = {
        "legacy_summary": [
            "Sample", "base_sample", "aligner", "deduper", "modality", "platform", "read_layout", "input_mode", "classifier", "status"
        ],
        "read_outcomes": [
            "Sample", "base_sample", "aligner", "deduper", "modality", "platform", "read_layout", "input_mode", "read_set", "status", "ganon2_max_candidate_mapq"
        ],
        "top_hits": [
            "Sample", "AnalysisUnitUID", "base_sample", "aligner", "deduper", "modality", "platform", "read_layout", "read_set", "status", "rank",
            "screening_layer", "taxonomy", "taxonomic_rank", "taxon",
            "assigned_reads", "candidate_read_fraction", "candidate_read_pct",
        ],
        "sankey_edges": [
            "Sample", "base_sample", "aligner", "deduper", "modality", "platform", "read_layout", "read_set", "source", "target", "count", "status"
        ],
    }
    outputs = {
        "legacy_summary": legacy_output,
        "read_outcomes": outcomes_output,
        "top_hits": top_hits_output,
        "sankey_edges": sankey_output,
    }
    for role, output in outputs.items():
        fields, rows = by_role[role]
        fields = fields or default_fields[role]
        for receipt in failed_receipts:
            analysis_unit_uid = str(receipt["analysis_unit_uid"])
            component_id = str(receipt["component_id"])
            modality = component_id.rsplit("_", 1)[-1]
            reason = receipt["reason"]
            if not isinstance(reason, dict):
                raise Ganon2ComponentResultError(
                    f"validated {component_id} receipt has no reason mapping"
                )
            reason_code = str(reason["code"])
            (
                platform,
                read_layout,
                input_mode,
                max_candidate_mapq,
                aligner,
                deduper,
                read_set,
            ) = _component_input_contract(receipt)
            sample = f"{analysis_unit_uid}.{component_id}.{aligner}.{deduper}.{read_set}"
            if role == "legacy_summary":
                failure_row = {
                    "Sample": sample,
                    "base_sample": analysis_unit_uid,
                    "aligner": aligner,
                    "deduper": deduper,
                    "modality": modality,
                    "platform": platform,
                    "read_layout": read_layout,
                    "input_mode": input_mode,
                    "classifier": "ganon2",
                    "status": f"FAIL:{reason_code}",
                }
            elif role == "read_outcomes":
                failure_row = {
                    "Sample": sample,
                    "base_sample": analysis_unit_uid,
                    "aligner": aligner,
                    "deduper": deduper,
                    "modality": modality,
                    "platform": platform,
                    "read_layout": read_layout,
                    "input_mode": input_mode,
                    "read_set": read_set,
                    "status": f"FAIL:{reason_code}",
                    "ganon2_max_candidate_mapq": max_candidate_mapq,
                }
            elif role == "top_hits":
                failure_row = {
                    "Sample": sample,
                    "AnalysisUnitUID": analysis_unit_uid,
                    "base_sample": analysis_unit_uid,
                    "aligner": aligner,
                    "deduper": deduper,
                    "modality": modality,
                    "platform": platform,
                    "read_layout": read_layout,
                    "read_set": read_set,
                    "status": "component_failed",
                    "rank": "0",
                    "hierarchy": "NA",
                    "screening_layer": "COMPONENT_FAILED",
                    "taxonomy": "NA",
                    "taxonomic_rank": "NA",
                    "taxon": reason_code,
                    "target": "NA",
                    "assigned_reads": "0",
                    "candidate_read_fraction": "0.000000",
                    "candidate_read_pct": "0.0000",
                }
            else:
                failure_row = {
                    "Sample": sample,
                    "base_sample": analysis_unit_uid,
                    "aligner": aligner,
                    "deduper": deduper,
                    "modality": modality,
                    "platform": platform,
                    "read_layout": read_layout,
                    "read_set": read_set,
                    "source": "ganon_query",
                    "target": "component_failed",
                    "count": "NA",
                    "status": reason_code,
                }
            rows.append({field: failure_row.get(field, "") for field in fields})
        if role == "top_hits":
            projected = []
            for row in rows:
                zero_hit = row.get("status") == "no_non_host_hits"
                component_failed = row.get("status") == "component_failed"
                projected.append(
                    {
                        "Sample": row.get("Sample", ""),
                        "AU": row.get("AnalysisUnitUID", ""),
                        "aligner": row.get("aligner", ""),
                        "deduper": row.get("deduper", ""),
                        "read_set": row.get("read_set", ""),
                        "modality": row.get("modality", ""),
                        "platform": row.get("platform", ""),
                        "read_layout": row.get("read_layout", ""),
                        "rank": row.get("rank", ""),
                        "status": row.get("status", ""),
                        "hierarchy": row.get("hierarchy", ""),
                        "screening_layer": (
                            "COMPONENT_FAILED"
                            if component_failed
                            else
                            "NO_NON_HOST_HITS"
                            if zero_hit
                            else row.get("screening_layer", "")
                        ),
                        "taxonomy": row.get("taxonomy", ""),
                        "taxonomic_rank": row.get("taxonomic_rank", ""),
                        "taxon": (
                            row.get("taxon", "COMPONENT_FAILED")
                            if component_failed
                            else
                            "NO_NON_HOST_HITS"
                            if zero_hit
                            else row.get("taxon", "")
                        ),
                        "target": row.get("target", ""),
                        "assigned_reads": row.get("assigned_reads", ""),
                        "candidate_read_fraction": row.get(
                            "candidate_read_fraction", ""
                        ),
                        "candidate_read_pct": row.get("candidate_read_pct", ""),
                    }
                )
            fields = TOP_HIT_DISPLAY_FIELDS
            rows = projected
        _write_tsv(output, fields, rows)
    outcome_rows = by_role["read_outcomes"][1]
    plot_rows = [
        {
            "Sample": row.get("Sample", ""),
            "AnalysisUnitUID": row.get("base_sample", ""),
            "modality": row.get("modality", ""),
            "residual_host_qc_hit": row.get("residual_host_qc_hit", ""),
            "classified_unresolved_queries": row.get("classified_unresolved_queries", ""),
            "primary_biological_hit": row.get("primary_biological_hit", ""),
            "microbiome_rescue_hit": row.get("microbiome_rescue_hit", ""),
            "no_ganon_hit": row.get("no_ganon_hit", ""),
            "entity_scope": "analysis_unit_alignment",
            "declared_grain": "analysis_unit_ganon2_terminal_query_outcomes",
        }
        for row in outcome_rows
    ]
    _write_tsv(outcome_plot_output, OUTCOME_PLOT_FIELDS, plot_rows)
    return {"passed": passed, "failed": failed, "total": len(result_roots)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--result-root", action="append", required=True, type=Path)
    parser.add_argument("--legacy-output", required=True, type=Path)
    parser.add_argument("--outcomes-output", required=True, type=Path)
    parser.add_argument("--outcome-plot-output", required=True, type=Path)
    parser.add_argument("--top-hits-output", required=True, type=Path)
    parser.add_argument("--sankey-output", required=True, type=Path)
    parser.add_argument("--native-logs-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    aggregate_results(
        result_roots=args.result_root,
        legacy_output=args.legacy_output,
        outcomes_output=args.outcomes_output,
        outcome_plot_output=args.outcome_plot_output,
        top_hits_output=args.top_hits_output,
        sankey_output=args.sankey_output,
        native_logs_dir=args.native_logs_dir,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
