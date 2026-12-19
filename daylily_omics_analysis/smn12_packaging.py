"""Truth-independent, existing-output SMN interpretation packaging (GRCh38).

This is a retrospective interpretation rule, not a variant caller. Native evidence
is preserved. No expected genotype participates in dosage selection.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sys
from pathlib import Path

from daylily_omics_analysis.hiomr2_component_status import (
    artifact_record, make_component_receipt, write_component_receipt,
)

VERSION = "1.0.1"
INTERVALS = {"SMN1": (70925030, 70953942), "SMN2": (70049635, 70078522)}
SITES = {
    (70951946, "C", "T"): "SMN1_exon7_discriminating_site",
    (70076526, "T", "C"): "SMN2_exon7_discriminating_site",
    (70952674, "G", "A"): "SMN1_exon8_discriminating_site",
    (70077254, "A", "G"): "SMN2_exon8_discriminating_site",
    (70952074, "T", "G"): "SMN1_c.*3+80T>G_duplication_associated_marker",
    (70952644, "CTA", "C"): "SMN1_c.*211_*212del_duplication_associated_marker",
    (70076545, "G", "C"): "SMN2_c.859G>C_modifier",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(Path(path).read_text())


def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n")


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def source(spec):
    require(set(spec) <= {"path", "source_uri", "sha256", "sample_id"}, "Unknown source field")
    p = Path(spec["path"])
    require(p.is_absolute() and p.is_file(), f"Required explicit input is missing: {p}")
    sha = digest(p)
    if "sha256" in spec:
        require(sha == spec["sha256"], f"Input hash mismatch: {p}")
    return {**spec, "sha256": sha, "bytes": p.stat().st_size}


def integer(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def pair(one, two):
    return [one, two] if integer(one) and integer(two) else None


def select_dosage(cn, secondary, primary_status, secondary_status):
    """Apply the frozen rules; sample identity and truth are deliberately absent."""
    literal = pair(cn.get("SMN1"), cn.get("SMN2"))
    deletion = cn.get("SMN2_6.3kdel", 0)
    require(isinstance(deletion, int) and not isinstance(deletion, bool) and deletion <= 0,
            "SMN2_6.3kdel must use the native non-positive signed convention")
    primary = pair(literal[0], literal[1] + deletion) if literal else None
    second = pair(secondary.get("SMN1"), secondary.get("SMN2"))
    if primary_status != "PASS" or primary is None:
        selected, reason = None, "PRIMARY_NOT_INTERPRETABLE"
    elif secondary_status == "FAIL":
        selected, reason = None, "SECONDARY_FAILED"
    elif secondary_status == "NO_CALL" or second is None:
        selected, reason = primary, "PRIMARY_RETAINED_SECONDARY_NO_CALL"
    elif primary == second:
        selected = primary
        reason = "AGREE_LITERAL" if literal == second else "AGREE_NORMALIZED"
    elif sum(primary) == sum(second) and secondary.get("Info") == "PASS:Majority":
        selected, reason = second, "SECONDARY_SAME_TOTAL_MAJORITY"
    else:
        selected, reason = None, "UNRESOLVED_CALLER_DISAGREEMENT"
    return {"status": "CALLED" if selected is not None else "NO_CALL",
            "endpoint": "SMN1/SMN2 exon-7 dosage", "pair": selected,
            "selection_reason": reason, "primary_literal": literal,
            "primary_exon7": primary, "secondary": second,
            "SMN2_signed_deletion_adjustment": deletion}


def parse_info(text):
    return dict(item.split("=", 1) if "=" in item else (item, True)
                for item in text.split(";") if item and item != ".")


def overlaps(chrom, pos, end):
    return [gene for gene, (start, stop) in INTERVALS.items()
            if chrom in ("5", "chr5") and pos <= stop and end >= start]


def vcf_records(spec, keep_all=False):
    """Keep native fields; optional VCFs are evidence only, never dosage overrides."""
    opener = gzip.open if spec["path"].endswith(".gz") else open
    records, header, sample_index = [], [], None
    with opener(spec["path"], "rt") as fh:
        for line in fh:
            if line.startswith("##"):
                header.append(line.rstrip())
                continue
            if line.startswith("#CHROM"):
                columns = line.rstrip().split("\t")
                require(columns[9:].count(spec["sample_id"]) == 1,
                        f"VCF sample binding missing or duplicated: {spec['path']}")
                sample_index = columns.index(spec["sample_id"], 9)
                continue
            if line.startswith("#"):
                continue
            require(sample_index is not None, f"Missing VCF header: {spec['path']}")
            fields = line.rstrip().split("\t")
            require(len(fields) > sample_index, f"Malformed VCF row: {spec['path']}")
            chrom, pos, vid, ref, alt, qual, filt, raw_info, fmt = fields[:9]
            pos = int(pos)
            info = parse_info(raw_info)
            end = pos + len(ref) - 1
            if "END" in info and info["END"] != ".":
                end = int(info["END"])
            elif "SVLEN" in info and info["SVLEN"] != ".":
                end = pos + max(abs(int(x)) for x in info["SVLEN"].split(",")) - 1
            loci = overlaps(chrom, pos, end)
            for mate_chrom, mate_pos in re.findall(r"[\[\]]([^:\[\]]+):(\d+)[\[\]]", alt):
                loci.extend(overlaps(mate_chrom, int(mate_pos), int(mate_pos)))
            if not keep_all and not loci:
                continue
            values = fields[sample_index].split(":")
            require(len(values) == len(fmt.split(":")), f"Malformed FORMAT: {spec['path']}:{pos}")
            call = dict(zip(fmt.split(":"), values))
            tags = [SITES[(pos, ref, a)] for a in alt.split(",")
                    if chrom in ("5", "chr5") and (pos, ref, a) in SITES]
            warnings = []
            alleles = re.split(r"[/|]", call.get("GT", "."))
            # INFO counts are cohort-wide in multisample VCFs. Compare only a
            # single-sample file, and never repair native GT from these fields.
            if len(columns[9:]) == 1 and all(a.isdigit() for a in alleles):
                observed = [alleles.count(str(i)) for i in range(1, len(alt.split(",")) + 1)]
                if "AC" in info and info["AC"] != "." and observed != [int(x) for x in info["AC"].split(",")]:
                    warnings.append("GT_INFO_AC_DISAGREE")
                if "AN" in info and info["AN"] != "." and len(alleles) != int(info["AN"]):
                    warnings.append("GT_INFO_AN_DISAGREE")
                if len(alleles) == 2 and len(alt.split(",")) == 1 and "PL" in call and call["PL"] != ".":
                    pl = [int(x) for x in call["PL"].split(",")]
                    if len(pl) == 3 and pl[int(alleles[0]) + int(alleles[1])] > min(pl):
                        warnings.append("GT_PL_DISAGREE")
            records.append({"chrom": chrom, "pos": pos, "end": end, "id": vid,
                            "ref": ref, "alt": alt, "qual": qual, "filter": filt,
                            "filter_interpretation": "UNSPECIFIED" if filt == "." else filt,
                            "info_raw": raw_info, "info": info, "format": call,
                            "overlapping_loci": sorted(set(loci)), "tags": tags,
                            "warnings": warnings})
    require(sample_index is not None, f"Missing VCF sample header: {spec['path']}")
    return {"source": spec, "headers": header, "records": records,
            "absence_interpretation": "No ALT record does not establish a callable reference genotype"}


def exon8_evidence(sec, *, no_call=False):
    fields = ("Confidence", "SMN1_CN_raw", "SMN1_fraction", "SMN1_read_support", "SMN2_read_support")
    if no_call and not all(isinstance(sec.get(field), list) and len(sec[field]) == 16
                           for field in fields):
        return {"status": "NO_SITE_CALL", "derived_site_pair": None,
                "native": {field: sec.get(field) for field in fields},
                "scope": "Explicit secondary NO_CALL; no exon-8 site estimate available"}
    for field in fields:
        require(isinstance(sec.get(field), list) and len(sec[field]) == 16,
                f"Unsupported secondary site schema: {field}; expected 16-site GRCh38 profile")
    confidence = sec["Confidence"][15]
    require(confidence is None or (isinstance(confidence, list) and len(confidence) in (1, 4)),
            "Unsupported exon-8 Confidence representation")
    one = confidence[0] if confidence and len(confidence) == 1 else None
    require(one is None or integer(one), "Invalid exon-8 site copy number")
    total = pair(sec.get("SMN1"), sec.get("SMN2"))
    estimate = pair(one, sum(total) - one) if one is not None and total else None
    return {"status": "SINGLE_SITE_ESTIMATE" if one is not None else "AMBIGUOUS" if confidence else "NO_SITE_CALL",
            "site_index": 15, "SMN1_site": "chr5:70952674:G", "SMN2_site": "chr5:70077254:A",
            "SMN1_like_site_CN": one, "derived_site_pair": estimate,
            "pair_derivation": "SMN1-like site CN; SMN2-like CN = secondary exon-7 total minus site CN, only when both available",
            "native": {field: sec[field][15] for field in fields},
            "scope": "Discriminating-site estimate, not an independently resolved whole-exon genotype"}


def load_manifest(path):
    manifest = read_json(path)
    require(set(manifest) == {"schema", "units"} and manifest["schema"] == "dayoa.smn12_inputs/1.0", "Invalid manifest schema")
    require(isinstance(manifest["units"], list) and manifest["units"], "Empty AU manifest")
    ids = [row["analysis_unit_uid"] for row in manifest["units"]]
    require(len(set(ids)) == len(ids), "Duplicate AU in manifest")
    return manifest


def package_unit(row):
    import yaml
    require(set(row) == {"analysis_unit_uid", "sample_id", "reference_build", "primary_yaml",
                         "primary_receipt", "secondary_json", "secondary_receipt", "primary_vcf",
                         "additional_vcfs", "qc", "annotations"}, "Unknown/missing AU input field; truth is not a packaging input")
    au = row["analysis_unit_uid"]
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", au) is not None, "Unsafe AU identifier")
    require(row["reference_build"] == "GRCh38", "Only explicit GRCh38 inputs are supported")
    provenance = {key: source(row[key]) for key in ("primary_yaml", "primary_receipt", "secondary_json", "secondary_receipt", "primary_vcf")}
    primary = yaml.safe_load(Path(row["primary_yaml"]["path"]).read_text())
    require(primary["config"]["job_options"]["sample_name"] == au, "Primary YAML AU mismatch")
    secondary = read_json(row["secondary_json"]["path"])
    require(list(secondary) == [au], "Secondary JSON AU mismatch")
    secondary = secondary[au]
    receipts = {}
    for name, component in (("primary", "segdup:SMN1"), ("secondary", "smn12_copy_number")):
        receipt = read_json(row[name + "_receipt"]["path"])
        require(receipt["analysis_unit_uid"] == au and receipt["component_id"] == component, "Receipt AU/component mismatch")
        require(receipt["status"] in ("PASS", "NO_CALL", "FAIL"), "Unsupported native receipt status")
        receipts[name] = receipt
    qc = row["qc"]
    require(set(qc) == {"status", "reasons", "measurements", "source"} and qc["status"] in ("PASS", "FAIL", "NOT_ASSESSED"), "QC must be explicitly supplied")
    dosage = select_dosage(primary["SMN1"]["Copy numbers"], secondary,
                           receipts["primary"]["status"], receipts["secondary"]["status"])
    # QC excludes the AU from use, but preserves the same candidate for audit.
    usable = qc["status"] == "PASS" and dosage["status"] == "CALLED"
    dosage["usable"] = usable
    dosage["screen"] = ("SMN1_ZERO_COPY" if dosage["pair"][0] == 0 else
                         "SMN1_ONE_COPY" if dosage["pair"][0] == 1 else "NO_SMN1_COPY_LOSS") if usable else "NO_CALL"
    vcf = vcf_records(provenance["primary_vcf"], keep_all=True)
    extra = [vcf_records(source(spec)) for spec in row["additional_vcfs"]]
    tagged = [r for r in vcf["records"] if r["tags"]]
    ex8 = exon8_evidence(secondary, no_call=receipts["secondary"]["status"] == "NO_CALL")
    ex8["primary_support_records"] = [r for r in tagged if any("exon8" in tag for tag in r["tags"])]
    cn = primary["SMN1"]["Copy numbers"]
    primary_delta = -cn.get("SMN2_6.3kdel", 0)
    delta = secondary.get("SMN2delta78")
    markers = {key: secondary.get(key) for key in ("g27134TG_CN", "g27134TG_REF_count", "g27134TG_ALT_count", "g27134TG_raw")}
    markers["primary_records"] = [r for r in tagged if any("marker" in tag for tag in r["tags"])]
    markers["interpretation"] = "Duplication-associated carrier-risk evidence; neither pathogenic duplication nor 2+0 phase is established"
    return {"schema": "dayoa.smn12_interpretation/1.0", "rule_version": VERSION,
            "analysis_unit_uid": au, "sample_id": row["sample_id"], "reference_build": "GRCh38",
            "dosage": dosage, "exon8": ex8, "qc": qc, "annotations": row["annotations"],
            "deletions": {"primary_native_copy_numbers": cn, "secondary_SMN2delta78": delta,
                          "SMN2_deletion_count_disagreement": integer(delta) and primary_delta != delta,
                          "SMN1_upstream_deletion_subtracted": False},
            "duplication_markers": markers, "tagged_variant_records": tagged,
            "primary_vcf": vcf, "additional_vcfs": extra,
            "sequence_variant_pathogenicity": "NOT_ASSESSED",
            "silent_carrier_phase": "NOT_RESOLVED",
            "modifier_absence": "NOT_ESTABLISHED_BY_VARIANT_ONLY_VCF",
            "native": {"primary_yaml": primary, "secondary_json": secondary, "receipts": receipts},
            "provenance": provenance,
            "limitations": ["Retrospective rule derived using this cohort; not independent validation",
                            "No native calls rewritten; no synthesized DEL/DUP VCF",
                            "Site support and overlapping SNP/SV records do not override dosage",
                            "FILTER dot means unspecified, not PASS; marker GT inconsistencies remain unresolved",
                            "Local phase sets do not establish chromosome-wide 2+0 phase",
                            "No ALT record does not establish absence or callability"]}


def delivery_rubric(*, analysis_unit_uid, sample_id, reference_build,
                    primary_entry, secondary_entry, primary_artifacts,
                    secondary_artifacts, quality_path, observed_complement):
    """Apply the existing rubric to receipt-authorized inputs in a live package.

    The delivery packager validates receipts and their artifact bindings before
    calling this adapter. Terminal failures and unconfigured callers remain
    explicit dispositions; no substitute calls or evidence are synthesized.
    """
    au = analysis_unit_uid
    require(reference_build == "GRCh38", "SMN1/SMN2 rubric requires GRCh38")
    quality_source = source({"path": str(Path(quality_path).resolve())})
    quality = read_json(quality_path)
    require(quality.get("schema") == "dayoa.bjuice_quality/1.1"
            and quality.get("analysis_unit_uid") == au,
            "SMN1/SMN2 rubric QC identity/schema mismatch")
    require(quality.get("qc_status") in ("PASS", "FAIL", "UNKNOWN"),
            "Unsupported Bjuice QC status")
    require(isinstance(quality.get("is_negative_control"), bool),
            "Bjuice QC must declare negative-control classification")
    qc = {"status": {"PASS": "PASS", "FAIL": "FAIL", "UNKNOWN": "NOT_ASSESSED"}[quality["qc_status"]],
          "reasons": list(quality["failure_reasons"]) + ["UNKNOWN:" + key for key in quality["unavailable"]],
          "measurements": {"metrics": quality["metrics"], "thresholds": quality["thresholds"],
                           "decisions": quality["decisions"], "scope": quality["scope"]},
          "source": quality_source}
    entries = {"segdup:SMN1": primary_entry, "smn12_copy_number": secondary_entry}
    statuses = {name: "NOT_CONFIGURED" if entry is None else entry[1]["status"]
                for name, entry in entries.items()}
    rubric = {"schema": "dayoa.smn12_rubric/1.0", "rule_version": VERSION,
              "analysis_unit_uid": au, "sample_id": sample_id,
              "reference_build": reference_build, "component_statuses": statuses,
              "component_receipts": {name: None if entry is None else
                                      {"source_path": str(entry[0]), "receipt": entry[1]}
                                      for name, entry in entries.items()},
              "is_negative_control": quality["is_negative_control"],
              "status": "NO_CALL", "reasons": [], "qc": qc,
              "interpretation": None,
              "scope": "Existing-output SMN1/SMN2 rubric with Bjuice minimum depth/length QC; not clinical release approval"}
    unavailable = [name + ":" + status for name, status in statuses.items()
                   if status not in ("PASS", "NO_CALL")]
    if unavailable or statuses["segdup:SMN1"] != "PASS":
        rubric["reasons"] = unavailable or ["segdup:SMN1:NO_CALL"]
        if all(status == "NOT_CONFIGURED" for status in statuses.values()):
            rubric["status"] = "NOT_CONFIGURED"
        return rubric
    secondary_role = ("smn12_result" if statuses["smn12_copy_number"] == "PASS"
                      else "smn12_no_call_evidence")
    require({"caller_evidence", "result_vcf"} <= set(primary_artifacts),
            "PASS SegDup SMN1 receipt lacks native rubric inputs")
    require(secondary_role in secondary_artifacts,
            "SMNCopyNumberCaller receipt lacks its authorized result/evidence")
    row = {"analysis_unit_uid": au, "sample_id": sample_id,
           "reference_build": reference_build,
           "primary_yaml": {"path": str(primary_artifacts["caller_evidence"])},
           "primary_receipt": {"path": str(primary_entry[0])},
           "primary_vcf": {"path": str(primary_artifacts["result_vcf"]), "sample_id": au},
           "secondary_json": {"path": str(secondary_artifacts[secondary_role])},
           "secondary_receipt": {"path": str(secondary_entry[0])},
           "additional_vcfs": [], "qc": qc,
           "annotations": {"observed_chromosome_complement": observed_complement,
                           "optional_VCF_scope": "Native SegDup SMN1 VCF; genome-wide SNP/SV/CNV overlaps not evaluated"}}
    interpretation = package_unit(row)
    if quality["is_negative_control"]:
        interpretation["dosage"]["usable"] = False
        interpretation["dosage"]["screen"] = "NO_CALL"
    rubric["interpretation"] = interpretation
    if interpretation["dosage"]["usable"]:
        rubric["status"] = "PASS"
    else:
        rubric["reasons"] = (["NEGATIVE_CONTROL_NOT_SPECIMEN_DOSAGE"] if quality["is_negative_control"] else
                             ["QC_NOT_PASS"] if qc["status"] != "PASS" else
                             [interpretation["dosage"]["selection_reason"]])
    return rubric


def review_markdown(result):
    d, e = result["dosage"], result["exon8"]
    lines = [f"# {result['sample_id']} — {result['analysis_unit_uid']}", "",
             f"Dosage: **{d['pair']}** ({d['status']}); {d['selection_reason']}. QC: {result['qc']['status']}. Usable: {d['usable']}.", "",
             f"Exon 8: **{e['status']}**; discriminating-site pair {e['derived_site_pair']}. {e['scope']}.", "",
             f"SMN2 deletion-count disagreement: {result['deletions']['SMN2_deletion_count_disagreement']}.", "",
             "| Site / evidence | Native GT | FILTER | Warnings |", "|---|---|---|---|"]
    for r in result["tagged_variant_records"]:
        lines.append(f"| {r['chrom']}:{r['pos']} {r['ref']}>{r['alt']} — {', '.join(r['tags'])} | {r['format'].get('GT', '.')} | {r['filter_interpretation']} | {', '.join(r['warnings'])} |")
    lines.extend(["", result["duplication_markers"]["interpretation"] + ".", "",
                  "Sequence-variant pathogenicity: **NOT ASSESSED**. Full native evidence, source hashes and optional VCF overlaps are retained in the JSON.", "",
                  *[f"- {x}" for x in result["limitations"]], ""])
    return "\n".join(lines)


def produce(manifest_path, output_dir, only_au=None):
    manifest = load_manifest(manifest_path)
    rows = [r for r in manifest["units"] if only_au is None or r["analysis_unit_uid"] == only_au]
    require(rows, "Requested AU is not in manifest")
    root = Path(output_dir).resolve()
    require(not root.exists(), f"Output must be a new directory: {root}")
    root.mkdir(parents=True)
    index = []
    for row in rows:
        result = package_unit(row)
        folder = root / row["analysis_unit_uid"]
        folder.mkdir()
        output, review = folder / "smn12.interpretation.json", folder / "smn12.review.md"
        write_json(output, result)
        review.write_text(review_markdown(result))
        status = "PASS" if result["dosage"]["usable"] else "NO_CALL"
        receipt = make_component_receipt(
            analysis_unit_uid=row["analysis_unit_uid"], sample_id=row["sample_id"],
            component_id="smn12_interpretation", status=status, outcome="called" if status == "PASS" else "no_call",
            execution_attempted=True, tool_name="smn12-packaging", tool_version=VERSION,
            source_return_code=0, reason_code=result["dosage"]["selection_reason"] if row["qc"]["status"] == "PASS" else "QC_NOT_PASS",
            reason_message="Existing-output interpretation; locus completeness is reported separately",
            upstream_component_ids=["segdup:SMN1", "smn12_copy_number"], command=sys.argv,
            completion_kind="derived_interpretation", completion_evidence=[str(output)],
            artifacts=[artifact_record("smn12_interpretation", output, media_type="application/json"),
                       artifact_record("smn12_review", review, media_type="text/markdown")],
            metadata={"exon8_status": result["exon8"]["status"], "rule_version": VERSION})
        write_component_receipt(folder / "smn12.component-status.json", receipt)
        index.append({"analysis_unit_uid": row["analysis_unit_uid"], "path": str(output), "sha256": digest(output)})
    write_json(root / "index.json", {"schema": "dayoa.smn12_package_index/1.0", "rule_version": VERSION,
                                    "manifest": str(Path(manifest_path).resolve()), "manifest_sha256": digest(manifest_path), "units": index})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--au")
    args = parser.parse_args(argv)
    produce(args.manifest, args.output_dir, args.au)


if __name__ == "__main__":
    main()
