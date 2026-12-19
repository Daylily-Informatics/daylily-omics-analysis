"""Native RTG evaluation of an existing query and already-qualified GIAB truth."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys


def run(c):
    started = datetime.now(timezone.utc).isoformat()
    root = Path(c["output_root"])
    root.mkdir(parents=True, exist_ok=True)
    assessment = c["assessment"]
    result = root / "rtg"
    command = ["rtg", "vcfeval", "--decompose", "--squash-ploidy", "--ref-overlap",
               "-e", c["truth_bed"], "-b", c["truth_vcf"], "-c", c["query_vcf"],
               "-o", str(result), "-t", c["reference_sdf"], "--threads", str(c["threads"])]
    environment = dict(os.environ, RTG_MEM=f"{c['memory_gb']}G",
                       DAYLILY_BCFTOOLS_THREADS=str(c["threads"]))
    print(json.dumps({"command": command, "RTG_MEM": environment["RTG_MEM"]}), flush=True)
    if (result / "done").is_file():
        # RTG records its command before reading the inputs. Bind an existing
        # complete evaluation to this query, truth, BED and SDF before parsing.
        with (result / "vcfeval.log").open() as log:
            arguments = next((line.rstrip().partition(" sun.java.command = ")[2]
                              for line in log if " sun.java.command = " in line), "")
        if arguments.partition(" vcfeval ")[2] != " ".join(command[2:]):
            raise ValueError("Completed RTG evaluation was produced with different arguments")
    else:
        subprocess.run(command, check=True, env=environment)
    parser_command = [
        sys.executable, "-m", "bin.dayoa_parse_vcfeval_summary",
        str(result / "summary.txt"), c["analysis_unit_uid"], c["truth_bed"], assessment["region_binding"]["region_token"],
        c["truth_sample"], str(result / "legacy_summary.tsv"), "na",
        c["source_aligner"], c["source_deduper"], c["source_caller"],
        c["biological_sample_id"], json.dumps(assessment),
    ]
    subprocess.run(parser_command, check=True, env=environment)
    mqc = result / f"snv_{c['analysis_unit_uid']}_{assessment['region_binding']['region_token']}_concordance.mqc.tsv"
    receipt = {
        "schema": "dayoa.indexed_snv_assessment/1", "status": "SUCCESS", "exit_code": 0,
        "started_at": started, "completed_at": datetime.now(timezone.utc).isoformat(),
        "binding": c, "command": command, "parser_command": parser_command,
        "environment": {"RTG_MEM": environment["RTG_MEM"]},
        "assessment": assessment,
        "metrics_mqc": str(mqc), "native_summary": str(result / "summary.txt"),
        "scientific_profile": "RTG --decompose --squash-ploidy --ref-overlap; frozen per-region truth",
        "count_profile": "Native event-VCF record classes; query TP for precision, independent baseline TP for recall",
        "tp_convention": "separate_query_and_baseline_TP",
        "clinical_acceptance": "NOT_ASSESSED",
    }
    (root / "source_binding.json").write_text(json.dumps(c, indent=2, sort_keys=True) + "\n")
    (root / "terminal_receipt.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    (root / "completion.ok").write_text("Native RTG and existing per-class parser returned zero.\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config-json", required=True)
    run(json.loads(parser.parse_args().config_json))
