from __future__ import annotations

from pathlib import Path

from analysis_fixture import write_inputs

from daylily_omics_analysis.pipeline_reports import (
    RuleSummary,
    benchmark_stats,
    parse_rule_summaries,
    write_mermaid,
    write_snapshot,
)


def test_pipeline_details_and_mermaid_snapshot_are_written(tmp_path: Path) -> None:
    workflow = tmp_path / "workflow"
    rules = workflow / "rules"
    rules.mkdir(parents=True)
    (rules / "example.smk").write_text(
        """
rule align_reads:
    output:
        "out.bam"
    shell:
        "samtools view --version > {output}"
""",
        encoding="utf-8",
    )
    config = tmp_path / "config"
    config.mkdir()
    write_inputs(config / "controller_analysis_units_inputs.json", ["HG002", "HG003"])
    renderer = tmp_path / "mmdc"
    renderer.write_text(
        """#!/usr/bin/env bash
out=""
while [[ "$#" -gt 0 ]]; do
    case "$1" in
        -o) out="$2"; shift 2 ;;
        *) shift ;;
    esac
done
printf '%s\\n' '%PDF-1.4 test' > "$out"
""",
        encoding="utf-8",
    )
    renderer.chmod(0o755)

    mmd, pdf, details = write_snapshot(
        analysis_root=tmp_path,
        workflow_root=workflow,
        output_dir=tmp_path,
        genome_build="hg38",
        state="planned",
        command="bin/dy_run produce_alignstats",
        renderer=str(renderer),
        write_details=True,
    )

    assert details == tmp_path / "pipeline_details.md"
    assert "align_reads" in details.read_text(encoding="utf-8")
    assert "samtools" in details.read_text(encoding="utf-8")
    assert "samples: HG002, HG003" in mmd.read_text(encoding="utf-8")
    assert pdf.read_text(encoding="utf-8").startswith("%PDF")


def test_parse_rule_summaries_requires_rules_directory(tmp_path: Path) -> None:
    try:
        parse_rule_summaries(tmp_path / "missing")
    except Exception as exc:
        assert "Rules directory is missing" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected missing rules directory to fail")


def test_pipeline_benchmark_stats_accepts_normalized_global_rows(tmp_path: Path) -> None:
    summary = tmp_path / "results/day/hg38/reports/benchmarks_summary.tsv"
    summary.parent.mkdir(parents=True)
    summary.write_text(
        "sample\trule\ts\ttask_cost\n"
        "__global__\taggregate_report_components\t0.5\t0.125\n"
        "HG003\tsentdhiomr2.scope\t1.0\t0.001\n",
        encoding="utf-8",
    )

    assert benchmark_stats(tmp_path, "hg38") == {
        "aggregate_report_components": {"count": 1, "avg": 0.5, "min": 0.5, "max": 0.5},
        "sentdhiomr2.scope": {"count": 1, "avg": 1.0, "min": 1.0, "max": 1.0},
    }


def test_mermaid_snapshot_does_not_cap_rule_count(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    write_inputs(config / "controller_analysis_units_inputs.json", ["HG002"])
    output = tmp_path / "workflow.mmd"
    summaries = [
        RuleSummary(
            name=f"rule_{idx:03d}",
            command=f"tool_{idx:03d} --input sample",
            tool_names=(f"tool_{idx:03d}",),
            tool_versions={},
        )
        for idx in range(1, 66)
    ]

    write_mermaid(
        summaries=summaries,
        analysis_root=tmp_path,
        genome_build="hg38",
        state="planned",
        output_path=output,
    )

    text = output.read_text(encoding="utf-8")
    assert "rule_001" in text
    assert "rule_040" in text
    assert "rule_065" in text
    assert text.count(':::rule') == 65
