"""Bjuice minimum QC decisions from native summary metrics, without data scans."""
from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path

SCHEMA = "dayoa.bjuice_quality/1.1"
FIELDS = ("Sample", "qc_status", "sr_mean_depth_x", "lr_mean_depth_x",
          "combined_mean_depth_x", "lr_mean_aligned_length_bp", "failure_reasons",
          "AnalysisUnitUID", "entity_scope", "modality", "is_negative_control",
          "minimum_sample_qc_status", "ntc_coverage_status")


def number(value):
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError("metric must be finite and nonnegative")
    return result


def depth(path):
    with Path(path).open() as handle:
        rows = [row for row in csv.DictReader(handle, delimiter="\t")
                if row["chrom"] == "total"]
    if len(rows) != 1:
        raise ValueError("mosdepth summary requires one total row")
    length = number(rows[0]["length"])
    if not length:
        raise ValueError("reference territory is zero")
    return number(rows[0]["bases"]) / length, length


def evaluate(sample, sr, lr, union, thresholds, *, is_negative_control=False):
    keys = FIELDS[2:6]
    if set(thresholds) != set(keys):
        raise ValueError("bjuice_quality_thresholds must declare exactly " + ", ".join(keys))
    floors = {key: number(thresholds[key]) for key in keys}
    metrics = dict.fromkeys(keys)
    unavailable = {}
    for key, path in ((keys[0], sr), (keys[1], lr)):
        try:
            metrics[key], _ = depth(path)
        except (OSError, ValueError, KeyError) as error:
            unavailable[key] = str(error)
    if metrics[keys[0]] is not None and metrics[keys[1]] is not None:
        metrics[keys[2]] = metrics[keys[0]] + metrics[keys[1]]
    else:
        unavailable[keys[2]] = "SR or LR depth unavailable"
    try:
        with Path(union).open() as handle:
            rows = list(csv.DictReader(handle, delimiter="\t"))
        if len(rows) != 1 or rows[0]["base_sample"] != sample:
            raise ValueError("QNAME union summary must identify this AU")
        row = rows[0]
        if row["profile"] != "primary_plus_supplementary_qname_union":
            raise ValueError("unexpected aligned-length measurement profile")
        reads = number(row["mapped_primary_read_count"])
        if not reads:
            raise ValueError("no mapped primary reads for aligned-length mean")
        metrics[keys[3]] = number(row["primary_plus_supplementary_union_bases"]) / reads
    except (OSError, ValueError, KeyError) as error:
        unavailable[keys[3]] = str(error)
    decisions = {key: ("UNKNOWN" if metrics[key] is None else
                       "PASS" if metrics[key] >= floors[key] else "FAIL") for key in keys}
    failures = [key for key in keys if decisions[key] == "FAIL"]
    status = "FAIL" if failures else "UNKNOWN" if unavailable else "PASS"
    minimum_sample_status = status
    ntc_status = "NOT_APPLICABLE"
    if is_negative_control:
        # A declared NTC passes only when all three measured depth floors fail.
        # Missing evidence is not a failed floor, and read length is not an NTC gate.
        coverage_keys = keys[:3]
        ntc_status = ("FAIL" if any(decisions[key] == "PASS" for key in coverage_keys)
                      else "UNKNOWN" if any(decisions[key] == "UNKNOWN" for key in coverage_keys)
                      else "PASS")
        status = ntc_status
        failures = ["NTC_AT_OR_ABOVE:" + key for key in coverage_keys
                    if decisions[key] == "PASS"]
    return {"schema": SCHEMA, "analysis_unit_uid": sample, "qc_status": status,
            "is_negative_control": is_negative_control,
            "minimum_sample_qc_status": minimum_sample_status,
            "ntc_coverage_status": ntc_status,
            "thresholds": floors, "metrics": metrics, "decisions": decisions,
            "failure_reasons": failures, "unavailable": unavailable,
            "profiles": {"sr_depth": "mosdepth_nonsecondary_segments",
                         "lr_depth": "mosdepth_ont_primary_only",
                         "lr_length": "primary_plus_supplementary_qname_union_per_mapped_read"},
            "sources": {"sr_depth": str(sr), "lr_depth": str(lr), "lr_length": str(union)},
            "scope": ("ntc_all_three_depth_floors_fail; no released-call disposition implied"
                      if is_negative_control else
                      "minimum_depth_and_length_only; identity and contamination assessed separately")}


def write_table(path, decisions):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with Path(path).open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS, delimiter="\t")
        writer.writeheader()
        for decision in decisions:
            writer.writerow({"Sample": decision["analysis_unit_uid"],
                             "AnalysisUnitUID": decision["analysis_unit_uid"],
                             "entity_scope": "analysis_unit",
                             "modality": "hybrid",
                             "qc_status": decision["qc_status"],
                             "is_negative_control": decision["is_negative_control"],
                             "minimum_sample_qc_status": decision["minimum_sample_qc_status"],
                             "ntc_coverage_status": decision["ntc_coverage_status"],
                             **{key: "NA" if value is None else value
                                for key, value in decision["metrics"].items()},
                             "failure_reasons": ";".join(decision["failure_reasons"] +
                                  ["UNKNOWN:" + key for key in decision["unavailable"]
                                   if not decision["is_negative_control"] or key in FIELDS[2:5]])})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("evaluate")
    for name in ("sample", "sr", "lr", "union", "thresholds", "output"):
        one.add_argument("--" + name, required=True)
    one.add_argument("--is-negative-control", choices=("true", "false"), required=True,
                     help="Explicit manifest classification; never inferred from the sample name")
    gather = sub.add_parser("gather")
    gather.add_argument("--decisions", nargs="+", required=True)
    gather.add_argument("--output", required=True)
    args = parser.parse_args()
    if args.command == "evaluate":
        decision = evaluate(args.sample, args.sr, args.lr, args.union,
                            json.loads(args.thresholds),
                            is_negative_control=args.is_negative_control == "true")
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(json.dumps(decision, indent=2, allow_nan=False) + "\n")
        print(f"{args.sample}: minimum QC {decision['qc_status']}")
    else:
        decisions = [json.loads(Path(path).read_text()) for path in args.decisions]
        write_table(args.output, decisions)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
