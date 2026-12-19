"""Bind an explicit runtime observation and its assets to one MultiQC report."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import runpy

import yaml

from daylily_omics_analysis.budget_observation import budget_context


def write_config(*, report_stem: str, output: Path, source_header: Path | None = None,
                 timeline_context: Path | None = None) -> dict:
    output.parent.mkdir(parents=True, exist_ok=True)
    asset_root = f"{report_stem}_files/runtime"
    if source_header is not None:
        header = yaml.safe_load(source_header.read_text())
        runtime = header["dayoa_runtime_context"]
        sources = [Path(member["source"]) for member in header["report_files"]]
    else:
        timeline = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                     "workflow/scripts/build_rule_timeline.py"))
        context_bytes = timeline_context.read_bytes()
        context = json.loads(context_bytes)
        log = Path(context["controller_log"])
        log_bytes = log.read_bytes()
        observed = datetime.now(timezone.utc)
        rows = timeline["runtime_rows"](context, [], log_bytes.decode(), observed)
        timeline["attach_costs"](rows, [], observed)
        sources = [output.parent / "DAY_rule_timeline.html", output.parent / "DAY_rule_timeline.json"]
        timeline["build_report"](
            rows, context["analysis_units"], observed, "Sequencing Run QC",
            [timeline["source"](timeline_context, context_bytes), timeline["source"](log, log_bytes)],
            sources[0], sources[1],
            ["Controller timing snapshot before this MultiQC render.",
             "No combined task benchmark/cost table was supplied for this run-level report; missing task measurements and costs remain absent.",
             "Controller declaration/finish intervals can include queue wait; no scheduler query is performed."],
        )
        runtime = {"schema_version": "dayoa.runtime_benchmark_cost.v1",
                   "report_generated_at": observed.isoformat(),
                   "cluster_name": os.environ.get("DYEC_CLUSTER_BUDGET_NAME"),
                   "cluster_budget": budget_context(),
                   "cost_center": {"name": os.environ.get("DYEC_COST_CENTER_NAME")},
                   "cost_basis": "Controller timing only; task benchmark costs are absent. Cluster budget spend is separate."}
        header = {}
    runtime["explorer"] = {"html": f"{asset_root}/DAY_rule_timeline.html",
                           "json": f"{asset_root}/DAY_rule_timeline.json"}
    header.update(dayoa_runtime_context=runtime,
                  report_files=[{"source": str(path.resolve()), "path": f"{asset_root}/{path.name}"} for path in sources],
                  report_links={"title": "Runtime / Benchmark / Cost", "items": [{
                      "label": "Interactive benchmark and cost explorer", "url": runtime["explorer"]["html"],
                      "description": "Recorded controller timing and available benchmark/cost evidence."}]})
    output.write_text(yaml.safe_dump(header, sort_keys=False))
    return header


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--source-header", type=Path)
    source.add_argument("--timeline-context", type=Path)
    parser.add_argument("--report-stem", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    write_config(**vars(args))


if __name__ == "__main__":
    main()
