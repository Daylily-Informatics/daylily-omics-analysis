"""Supplemental reporting from existing native tables.

The request selects sources and maps their literal columns. It is not a new
provenance registry and may not contain metrics. Original artifacts remain the
authority. No VCFs are compared and an absent variant is never called hom-ref.
"""
from __future__ import annotations

import argparse
import csv
from decimal import Decimal, InvalidOperation
from html import escape
import json
from pathlib import Path


SCHEMA = "dayoa.validation_evidence_report/1"
FOLLOWUPS = {
    "accuracy": "accuracy review",
    "repeatability": "validation review",
    "variant_size_context": "validation review",
    "regions": "region review",
    "hg003": "validation review",
    "benchmark_independence": "benchmark independence review",
}
ACCURACY = {"sample_id", "analysis_unit", "variant_class", "tp_query", "tp_truth", "fp", "fn"}
REPLICATES = {"sample_id", "replicate_a", "replicate_b", "variant_class", "shared_calls",
              "a_only_calls", "b_only_calls", "shared_genotype_compared"}
GENOTYPE_COUNTS = {"shared_genotype_agree", "shared_genotype_disagree"}
OPTIONAL = {"size_stratum", "sequence_context", "aligner", "deduper", "caller", "region_id"}


def text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} requires explicit nonempty text")
    return value


def source_path(value):
    path = Path(text(value, "source path"))
    if not path.is_absolute():
        raise ValueError(f"Source path must be absolute: {path}")
    return path


def count(value, label):
    # Blank native fields mean unavailable, not zero; retain that distinction.
    if value in ("", "NA", "N/A", "NaN", "nan", "NOT_ASSESSED"):
        return None
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid native count {label}: {value!r}") from exc
    if not number.is_finite() or number < 0 or number != number.to_integral_value():
        raise ValueError(f"Non-integer native count {label}: {value!r}")
    return int(number)


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def annotations(table, sample):
    """Display supplied source citations without inventing exposure/region facts."""
    evidence = table["evidence"]
    for key in ("producer", "matching_policy", "actual_regions", "planned_regions"):
        item = evidence[key]
        text(item["description"], key)
        text(item["source"], key + " source")
    mode = table["matching_mode"]
    if mode not in {"allele", "genotype", "unknown", "replicate_genotype"}:
        raise ValueError("Explicit matching_mode must be allele/genotype/unknown/replicate_genotype")
    exposure = evidence.get("sample_exposure", {}).get(sample)
    if exposure is not None:
        text(exposure["source"], "sample exposure source")
        for key in ("model_training", "graph_haplotypes"):
            if exposure[key] not in {"included", "excluded", "unknown", "not_applicable"}:
                raise ValueError(f"Invalid {key} exposure for {sample}")
    return {
        "matching_mode": mode,
        "matching_policy": evidence["matching_policy"]["description"],
        "actual_regions": evidence["actual_regions"]["description"],
        "planned_regions": evidence["planned_regions"]["description"],
        "region_deviation": evidence["region_deviation"],
        "model_training_exposure": exposure["model_training"] if exposure else "unknown",
        "graph_haplotype_exposure": exposure["graph_haplotypes"] if exposure else "unknown",
        "exposure_source": exposure["source"] if exposure else "NOT_ASSESSED",
        "independent_benchmark_acceptance": "NOT_ASSESSED",
    }


def read_table(table):
    kind = table["kind"]
    required = ACCURACY if kind == "accuracy" else REPLICATES if kind == "repeatability" else None
    if required is None:
        raise ValueError("Table kind must be accuracy or repeatability")
    mapping = table["columns"]
    if kind == "repeatability":
        selected = set(mapping) & GENOTYPE_COUNTS
        if len(selected) != 1:
            raise ValueError("Repeatability requires exactly one native genotype agreement or disagreement column")
        required = required | selected
        if "shared_genotype_disagree" in selected:
            if table.get("genotype_disagreement_semantics") != "every_shared_call_has_one_compared_genotype":
                raise ValueError("Native disagreements require explicit producer semantics: every_shared_call_has_one_compared_genotype")
            if mapping["shared_genotype_compared"] != mapping["shared_calls"]:
                raise ValueError("Native disagreement mode requires the same shared/compared source column")
    if set(mapping) - required - OPTIONAL or not required <= set(mapping):
        raise ValueError(f"{kind} column mapping requires {sorted(required)}; optional {sorted(OPTIONAL)}")
    if kind == "accuracy" and mapping["tp_query"] == mapping["tp_truth"]:
        raise ValueError("Query and truth TP require separate native source columns")
    path = source_path(table["path"])
    delimiter = {"tsv": "\t", "csv": ","}[table["format"]]
    rows = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle, delimiter=delimiter)
        if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError(f"Missing/duplicate native header: {path}")
        if not set(mapping.values()) <= set(reader.fieldnames):
            raise ValueError(f"Mapped columns absent from native header: {path}")
        for line, native in enumerate(reader, 2):
            if None in native or any(value is None for value in native.values()):
                raise ValueError(f"Malformed native row: {path}:{line}")
            row = {key: native[column] for key, column in mapping.items()}
            for key in (required - {"tp_query", "tp_truth", "fp", "fn", "shared_calls",
                                    "a_only_calls", "b_only_calls", "shared_genotype_compared",
                                    "shared_genotype_agree", "shared_genotype_disagree"}):
                text(row[key], f"{path}:{line}:{key}")
            row.update(table_id=table["id"], source_path=str(path), source_row=line,
                       source_uri=table["source_uri"], **annotations(table, row["sample_id"]))
            row["size_stratum"] = row.get("size_stratum") or "NOT_ASSESSED"
            row["sequence_context"] = row.get("sequence_context") or "NOT_ASSESSED"
            row["clinical_acceptance"] = "NOT_ASSESSED"
            row["native_fields"] = native
            if kind == "accuracy":
                for key in ("tp_query", "tp_truth", "fp", "fn"):
                    row[key] = count(row[key], f"{path}:{line}:{key}")
                assessed = all(row[k] is not None for k in ("tp_query", "tp_truth", "fp", "fn"))
                row["evidence_status"] = "OBSERVED" if assessed else "NOT_ASSESSED"
                row["precision_denominator"] = row["tp_query"] + row["fp"] if assessed else None
                row["recall_denominator"] = row["tp_truth"] + row["fn"] if assessed else None
                p = ratio(row["tp_query"], row["precision_denominator"]) if assessed else None
                r = ratio(row["tp_truth"], row["recall_denominator"]) if assessed else None
                row.update(precision=p, recall=r,
                           f1=((2*p*r / (p+r) if p+r else 0.0) if p is not None and r is not None else None))
                row["endpoint"] = {"allele": "alternate_allele_accuracy", "genotype": "genotype_aware_accuracy",
                                   "unknown": "matching_policy_NOT_ASSESSED"}.get(row["matching_mode"])
                if row["endpoint"] is None:
                    raise ValueError("Accuracy table cannot use replicate_genotype matching_mode")
            else:
                if row["matching_mode"] != "replicate_genotype":
                    raise ValueError("Repeatability table must explicitly use replicate_genotype")
                row["count_unit"] = text(table["count_unit"], "native replicate count unit")
                row["matching_granularity"] = text(table["matching_granularity"], "native replicate matching granularity")
                native_genotype_count = next(iter(set(mapping) & GENOTYPE_COUNTS))
                keys = ("shared_calls", "a_only_calls", "b_only_calls", "shared_genotype_compared", native_genotype_count)
                for key in keys:
                    row[key] = count(row[key], f"{path}:{line}:{key}")
                if native_genotype_count == "shared_genotype_disagree":
                    shared, disagree = row["shared_calls"], row["shared_genotype_disagree"]
                    if shared is not None and disagree is not None and disagree > shared:
                        raise ValueError(f"Genotype disagreements exceed shared count: {path}:{line}")
                    row["shared_genotype_agree"] = shared - disagree if shared is not None and disagree is not None else None
                    row["genotype_agreement_count_basis"] = "derived: shared_calls - native shared_genotype_disagree"
                    row["genotype_disagreement_semantics"] = table["genotype_disagreement_semantics"]
                else:
                    row["genotype_agreement_count_basis"] = "native shared_genotype_agree column"
                compared, agree, shared = (row[k] for k in ("shared_genotype_compared", "shared_genotype_agree", "shared_calls"))
                if compared is not None and agree is not None and agree > compared:
                    raise ValueError(f"Genotype agreement exceeds compared count: {path}:{line}")
                if shared is not None and compared is not None and compared > shared:
                    raise ValueError(f"Compared genotypes exceed shared calls: {path}:{line}")
                row["shared_call_genotype_agreement"] = ratio(agree, compared) if agree is not None and compared is not None else None
                observed = all(row[k] is not None for k in ("shared_calls", "a_only_calls", "b_only_calls"))
                union = sum(row[k] for k in ("shared_calls", "a_only_calls", "b_only_calls")) if observed else None
                row["union_calls"] = union
                row["detection_overlap_fraction"] = ratio(shared, union) if observed else None
                row["evidence_status"] = "OBSERVED" if all(row[k] is not None for k in keys) else "NOT_ASSESSED"
                row["endpoint"] = "shared_call_genotype_agreement_and_separate_detection_overlap"
            rows.append(row)
    return rows


def write_tsv(path, rows):
    fields = list(dict.fromkeys(key for row in rows for key in row if key != "native_fields"))
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields or ["evidence_status"], delimiter="\t", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def html_table(rows):
    if not rows:
        return "<p><strong>NOT_ASSESSED</strong> — no source rows supplied.</p>"
    fields = list(dict.fromkeys(key for row in rows for key in row if key != "native_fields"))
    cells = lambda row: "".join("<td>" + escape("NOT_ASSESSED" if row.get(k) is None else str(row.get(k, ""))) + "</td>" for k in fields)
    return "<div class='table'><table><thead><tr>" + "".join("<th>" + escape(k) + "</th>" for k in fields) + "</tr></thead><tbody>" + "".join("<tr>" + cells(row) + "</tr>" for row in rows) + "</tbody></table></div>"


def build(request, request_path, output):
    if request["schema"] != SCHEMA:
        raise ValueError(f"Request schema must be {SCHEMA}")
    text(request["title"], "title")
    text(request["scope"], "scope")
    tables = request["tables"]
    if len({t["id"] for t in tables}) != len(tables):
        raise ValueError("Table selectors must be unique")
    accuracy, replicates = [], []
    for table in tables:
        text(table["id"], "table selector")
        text(table["source_uri"], "native source URI")
        text(table["evidence"]["region_deviation"], "region deviation disposition")
        (accuracy if table["kind"] == "accuracy" else replicates).extend(read_table(table))
    # Never generate pooled counts: repeated AUs need a separately adopted unit
    # and aggregation design. Native rows and original counts remain visible.
    hg003 = [r for r in accuracy if r["sample_id"] == "HG003"]
    sections = {
        "accuracy": accuracy,
        "repeatability": replicates,
        "variant_size_context": [r for r in accuracy if r["size_stratum"] != "NOT_ASSESSED" or r["sequence_context"] != "NOT_ASSESSED"],
        "regions": [{"table_id": t["id"], **{k: json.dumps(t["evidence"][k], sort_keys=True) for k in ("actual_regions", "planned_regions", "region_deviation")}} for t in tables],
        "hg003": hg003,
        "benchmark_independence": [{k: r[k] for k in ("sample_id", "analysis_unit", "table_id", "source_row", "model_training_exposure", "graph_haplotype_exposure", "exposure_source", "independent_benchmark_acceptance")} for r in accuracy],
    }
    dispositions = []
    for name, rows in sections.items():
        dispositions.append({"topic": name, "reporting_status": "SOURCE_ROWS_PRESENT" if rows else "NOT_ASSESSED",
                             "owning_followup": FOLLOWUPS[name], "scientific_acceptance": "NOT_ASSESSED"})
    dispositions.append({"topic": "indel_stratification_coverage", "reporting_status": "NOT_ASSESSED",
                         "owning_followup": "validation review", "scientific_acceptance": "NOT_ASSESSED"})
    payload = {"schema": SCHEMA, "title": request["title"], "scope": request["scope"],
               "request_path": str(request_path), "source_bindings": tables, "sections": sections,
               "dispositions": dispositions, "scientific_acceptance": "NOT_ASSESSED",
               "limitations": [
                   "Supplemental presentation only; no scientific evaluation or caller was executed.",
                   "Shared-call genotype agreement is distinct from detection overlap and truth-set accuracy.",
                   "A one-sided call is not evidence that the other replicate is homozygous reference.",
                   "Native variant classes and size/context strata are copied verbatim; non-SNV is not relabeled indel.",
                   "Missing size/context columns are NOT_ASSESSED, not an all-context/zero-error result.",
                   "The variant strata table may include SNVs; completeness of requested indel strata is NOT_ASSESSED.",
                   "HG003 display does not establish held-out status; model and graph exposure require their own sources.",
                   "Graph/model exclusion statements do not establish independent clinical acceptance.",
                   "No pooling, thresholds, region changes, graph selection or historical-output edits are performed."]}
    output.mkdir(parents=True, exist_ok=False)
    (output / "report.json").write_text(json.dumps(payload, indent=2, allow_nan=False) + "\n")
    write_tsv(output / "dispositions.tsv", dispositions)
    body = "<h1>" + escape(request["title"]) + "</h1><p>" + escape(request["scope"]) + "</p>"
    body += "<p><strong>Scientific acceptance: NOT_ASSESSED</strong>. Separate supplemental report; original native outputs remain authoritative.</p>"
    body += "<ul>" + "".join("<li>" + escape(v) + "</li>" for v in payload["limitations"]) + "</ul>"
    body += "<h2>Disposition</h2>" + html_table(dispositions)
    for name, rows in sections.items():
        write_tsv(output / (name + ".tsv"), rows)
        body += "<h2>" + escape(name.replace("_", " ")) + "</h2>" + html_table(rows)
    body += "<h2>Source annotations</h2><pre>" + escape(json.dumps(tables, indent=2)) + "</pre>"
    html = "<!doctype html><html><head><meta charset='utf-8'><title>" + escape(request["title"]) + "</title><style>body{font:15px system-ui;margin:2rem;color:#172331}h2{margin-top:2rem}.table{overflow:auto}table{border-collapse:collapse;font-size:13px}th,td{border:1px solid #ccd4dc;padding:.45rem;text-align:left;vertical-align:top}th{background:#edf2f7}pre{white-space:pre-wrap;overflow-wrap:anywhere}</style></head><body>" + body + "</body></html>"
    (output / "report.html").write_text(html, encoding="utf-8")
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    if not args.request.is_absolute() or not args.output_dir.is_absolute():
        parser.error("--request and --output-dir require explicit absolute paths")
    request = json.loads(args.request.read_text())
    build(request, args.request, args.output_dir)
    print(json.dumps({"report": str(args.output_dir / "report.html"), "scientific_acceptance": "NOT_ASSESSED"}))


if __name__ == "__main__":
    main()
