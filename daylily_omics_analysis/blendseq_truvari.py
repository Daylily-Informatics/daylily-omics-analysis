"""Independent blend-seq matching policy on v5.0q; never edits native VCFs."""
from __future__ import annotations

import argparse
from daylily_omics_analysis.concordance_regions import report_dimensions
import csv
import json
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote

LABEL = "blend-seq matching policy on v5.0q"
BENCH_ARGUMENTS = [
    "--refdist", "500", "--pctsize", "0.70", "--pctseq", "0.0",
    "--pctovl", "0.0", "--dup-to-ins", "--pick", "ac",
    "--sizemin", "50", "--sizefilt", "50", "--sizemax", "50000",
    "--chunksize", "1000", "--minhaplen", "50", "--passonly",
]


def command(argv, output=None):
    print("+ " + " ".join(map(str, argv)), flush=True)
    if output is None:
        subprocess.run(list(map(str, argv)), check=True)
    else:
        with Path(output).open("wb") as handle:
            subprocess.run(list(map(str, argv)), stdout=handle, check=True)


def normalize(source: Path, destination: Path, *, query: bool):
    """Normalize already split records, including the paper's insertion span.

    SVLEN is positive and END=POS+SVLEN for all retained event types, matching
    the linked CleanSVs workflow's interval representation. Sequence alleles
    are retained; no reference sequence is invented for symbolic alleles.
    """
    counts = {"input": 0, "retained": 0, "other_type": 0}
    with source.open() as src, destination.open("w") as dst:
        for line in src:
            if line.startswith(("##INFO=<ID=SVTYPE,", "##INFO=<ID=SVLEN,", "##INFO=<ID=END,")):
                continue
            if line.startswith("#CHROM"):
                dst.write('##INFO=<ID=SVTYPE,Number=1,Type=String,Description="Normalized structural variant type">\n')
                dst.write('##INFO=<ID=SVLEN,Number=1,Type=Integer,Description="Absolute event length for blendseq_v1">\n')
                dst.write('##INFO=<ID=END,Number=1,Type=Integer,Description="POS plus absolute event length, including insertions">\n')
                if query:
                    dst.write('##INFO=<ID=BLENDSEQ_NATIVE_FILTER,Number=1,Type=String,Description="Percent-escaped native query FILTER before benchmark-copy PASS rewrite">\n')
            if line.startswith("#"):
                dst.write(line)
                continue
            counts["input"] += 1
            fields = line.rstrip("\n").split("\t")
            info = dict(item.split("=", 1) if "=" in item else (item, None)
                        for item in fields[7].split(";") if item and item != ".")
            ref, alt = fields[3:5]
            symbolic = alt.startswith("<")
            kind = str(info.get("SVTYPE") or (alt.strip("<>") if symbolic else "")).upper().split(":")[0]
            if not symbolic and "[" not in alt and "]" not in alt and alt not in (".", "*"):
                delta = len(alt) - len(ref)
                if delta and kind not in ("DEL", "INS", "DUP"):
                    kind = "INS" if delta > 0 else "DEL"
            if kind not in ("DEL", "INS", "DUP"):
                counts["other_type"] += 1
                continue
            if not symbolic and len(alt) != len(ref):
                size = abs(len(alt) - len(ref))
            elif info.get("SVLEN") not in (None, ".", "0"):
                size = abs(int(str(info["SVLEN"])))
            elif info.get("END") not in (None, "."):
                size = abs(int(str(info["END"])) - int(fields[1]))
            else:
                raise ValueError(f"Cannot determine event length: {fields[0]}:{fields[1]} {fields[2]}")
            info.update(SVTYPE=kind, SVLEN=str(size), END=str(int(fields[1]) + size))
            if symbolic:
                fields[4] = f"<{kind}>"
            if query:
                info["BLENDSEQ_NATIVE_FILTER"] = quote(fields[6], safe="._-")
                fields[6] = "PASS"
            fields[7] = ";".join(key if value is None else f"{key}={value}" for key, value in info.items())
            dst.write("\t".join(fields) + "\n")
            counts["retained"] += 1
    return counts


def prepare(args):
    root = Path(args.output)
    root.mkdir(parents=True, exist_ok=False)
    bed = root / "truth.benchmark.bed"
    shutil.copyfile(args.bed, bed)
    if json.loads(args.assessment_json)["region_binding"]["status"] == "EMPTY_DOMAIN":
        (root / "preprocessing.json").write_text(json.dumps({"status": "EMPTY_DOMAIN", "assessment": json.loads(args.assessment_json)}))
        return
    counts = {}
    for role, path, sample in (("truth", args.truth, args.truth_sample), ("query", args.query, args.query_sample)):
        # One stage-in of each native callset; all subsequent passes use NVMe.
        native = root / f"{role}.native.vcf.gz"
        shutil.copyfile(path, native)
        split = root / f"{role}.split.vcf"
        selected_sample = root / f"{role}.selected-sample.vcf"
        selected = root / f"{role}.selected.vcf"
        normalized = root / f"{role}.normalized.vcf"
        command(["bcftools", "norm", "-m", "-any", "-Ov", "-o", split, native])
        # Separate sample selection from MAC filtering so another sample's AC
        # cannot retain a reference-only genotype in the intended sample.
        command(["bcftools", "view", "-s", sample, "-Ov", "-o", selected_sample, split])
        command(["bcftools", "view", "-c", "1:nref", "-Ov", "-o", selected, selected_sample])
        counts[role] = normalize(selected, normalized, query=(role == "query"))
        compressed = root / f"{role}.normalized.vcf.gz"
        command(["bcftools", "sort", "-Oz", "-o", compressed, normalized])
        # Use bedtools' actual VCF interval semantics, not a containment proxy.
        records = root / f"{role}.overlap.records.vcf"
        command(["bedtools", "intersect", "-a", compressed, "-b", bed, "-f", "0.90", "-u"], records)
        headed = root / f"{role}.overlap.vcf"
        command(["bcftools", "view", "-h", compressed], headed)
        with headed.open("ab") as dst, records.open("rb") as src:
            shutil.copyfileobj(src, dst)
        prepared = root / f"{role}.prepared.vcf.gz"
        command(["bcftools", "sort", "-Oz", "-o", prepared, headed])
        command(["tabix", "-p", "vcf", prepared])
    (root / "preprocessing.json").write_text(json.dumps({
        "profile": "blendseq_v1", "assessment": json.loads(args.assessment_json), "label": LABEL, "truth": args.truth,
        "query": args.query, "truth_sample": args.truth_sample,
        "query_sample": args.query_sample, "counts": counts,
        "region_policy": "bedtools intersect -f 0.90 -u; END=POS+abs(SVLEN), including INS",
        "query_filter_policy": "audit in BLENDSEQ_NATIVE_FILTER; benchmark copy PASS",
        "truth_filter_policy": "preserve native", "minimum_alternate_allele_count": 1,
    }, indent=2) + "\n")


def bench(args):
    source, root = Path(args.prepared), Path(args.output)
    root.mkdir(parents=True, exist_ok=False)
    assessment = json.loads(args.assessment_json)
    if assessment["region_binding"]["status"] == "EMPTY_DOMAIN":
        (root / "metrics.json").write_text(json.dumps({"analysis_unit": args.analysis_unit, "caller": args.caller,
            "profile": "blendseq_v1", "label": LABEL, "status": "EMPTY_DOMAIN", **report_dimensions(assessment),
            **{k: None for k in ("TP-base", "TP-comp", "FP", "FN", "precision", "recall", "f1")}}))
        return
    for role in ("truth", "query"):
        for suffix in (".vcf.gz", ".vcf.gz.tbi"):
            name = role + ".prepared" + suffix
            shutil.copyfile(source / name, root / name)
    shutil.copyfile(source / "preprocessing.json", root / "preprocessing.json")
    command(["truvari", "bench", "-b", root / "truth.prepared.vcf.gz",
             "-c", root / "query.prepared.vcf.gz", "-o", root / "bench",
             "--bSample", args.truth_sample, "--cSample", args.query_sample,
             *BENCH_ARGUMENTS])
    summary = json.loads((root / "bench/summary.json").read_text())
    tp_base, tp_comp, fp, fn = (int(summary[key]) for key in ("TP-base", "TP-comp", "FP", "FN"))
    precision = tp_comp / (tp_comp + fp) if tp_comp + fp else None
    recall = tp_base / (tp_base + fn) if tp_base + fn else None
    f1 = (2 * precision * recall / (precision + recall)
          if precision is not None and recall is not None and precision + recall else
          0.0 if precision is not None and recall is not None else None)
    (root / "metrics.json").write_text(json.dumps({
        "analysis_unit": args.analysis_unit, "caller": args.caller,
        **report_dimensions(json.loads(args.assessment_json)),
        "profile": "blendseq_v1", "label": LABEL, "status": "SUCCESS",
        "TP-base": tp_base, "TP-comp": tp_comp, "FP": fp, "FN": fn,
        "precision": precision, "recall": recall, "f1": f1,
    }, indent=2) + "\n")


def aggregate(args):
    rows = [json.loads((Path(root) / "metrics.json").read_text()) for root in args.roots]
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    fields = ["analysis_unit", "caller", "profile", "label", "TP-base", "TP-comp", "FP", "FN", "precision", "recall", "f1"]
    fields = list(dict.fromkeys(fields + [key for row in rows for key in row]))
    with output.open("w") as dst:
        writer = csv.DictWriter(dst, fieldnames=fields, delimiter="\t")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: "NA" if row[key] is None else row[key] for key in fields})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare")
    for name in ("truth", "query", "bed", "truth-sample", "query-sample", "output"):
        prep.add_argument("--" + name, required=True)
    prep.add_argument("--assessment-json", required=True)
    prep.set_defaults(func=prepare)
    run = sub.add_parser("bench")
    for name in ("prepared", "output", "truth-sample", "query-sample", "analysis-unit", "caller"):
        run.add_argument("--" + name, required=True)
    run.add_argument("--assessment-json", required=True)
    run.set_defaults(func=bench)
    agg = sub.add_parser("aggregate")
    agg.add_argument("--output", required=True)
    agg.add_argument("roots", nargs="+")
    agg.set_defaults(func=aggregate)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
