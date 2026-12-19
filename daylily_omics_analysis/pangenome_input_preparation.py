"""Explicit aligned-input sampling and reference projection contracts.

This producer is separate from variant calling. Sample aliases require a named,
operator-reviewed provenance file. Reference conversion is an explicit exact or
IUPAC-to-N policy, verified against the actual source and target FASTAs.
"""

from __future__ import annotations

from collections import Counter
from decimal import Decimal, InvalidOperation
import hashlib
from pathlib import Path, PurePosixPath
import re
from typing import Mapping, TextIO


class PreparationError(ValueError):
    """A supplied preparation identity or transformation is invalid."""


def validate_identity_evidence(evidence, item, platform, sample_id, source_header):
    required = {"schema", "platform", "source_s3_uri", "source_sample_id", "output_sample_id", "source_header_sha256", "supporting_evidence"}
    _keys(evidence, required, "accepted source identity evidence")
    expected = {"schema": "dayoa.accepted_pangenome_source_identity/1.0", "platform": platform, "source_s3_uri": item["source_s3_uri"], "source_sample_id": item["source_sample_id"], "output_sample_id": sample_id, "source_header_sha256": hashlib.sha256(source_header.encode()).hexdigest()}
    for field, value in expected.items():
        if evidence[field] != value:
            raise PreparationError(f"accepted source identity evidence does not match {field}")
    if not isinstance(evidence["supporting_evidence"], list) or not evidence["supporting_evidence"]:
        raise PreparationError("sample identity requires accepted supporting provenance")
    for record in evidence["supporting_evidence"]:
        _keys(record, {"path", "sha256", "binding"}, "supporting evidence")
        _path(record["path"], "supporting evidence path")
        if not re.fullmatch(r"[0-9a-f]{64}", _text(record["sha256"], "supporting evidence SHA256")):
            raise PreparationError("supporting evidence requires a SHA256 digest")
        _text(record["binding"], "provenance binding")
    return dict(evidence)


def _keys(value, expected, label):
    if not isinstance(value, Mapping) or set(value) != set(expected):
        raise PreparationError(f"{label} requires exactly {sorted(expected)}")


def _text(value, label):
    if not isinstance(value, str) or not value or value != value.strip() or any(ord(c) < 32 for c in value):
        raise PreparationError(f"{label} must be explicit nonblank text")
    return value


def _path(value, label):
    text = _text(value, label)
    path = PurePosixPath(text)
    if not path.is_absolute() or ".." in path.parts:
        raise PreparationError(f"{label} must be an explicit absolute path")
    return text


def validate_preparation(raw):
    required = {"sample_id", "reference", "reference_fai", "reference_dict", "canonical_bed", "output_root", "env_yaml", "resources", "inputs"}
    _keys(raw, required, "hybrid_pangenome_input_preparation")
    result = dict(raw)
    result["sample_id"] = _text(raw["sample_id"], "sample_id")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", result["sample_id"]):
        raise PreparationError("sample_id must be a safe explicit label")
    root = PurePosixPath(_text(raw["output_root"], "output_root"))
    if root.is_absolute() or ".." in root.parts or root.parts[:2] != ("results", "day"):
        raise PreparationError("output_root must remain under in-clone results/day")
    for field in ("reference", "reference_fai", "reference_dict", "canonical_bed"):
        result[field] = _path(raw[field], field)
    if result["reference_fai"] != result["reference"] + ".fai":
        raise PreparationError("reference_fai must be the selected reference's adjacent FAI")
    if raw["env_yaml"] != "../envs/hybrid_pangenome_v0.2.yaml":
        raise PreparationError("preparation requires the declared immutable pangenome environment")
    _keys(raw["resources"], {"threads", "mem_mb", "partition"}, "resources")
    for name in ("threads", "mem_mb"):
        if type(raw["resources"][name]) is not int or raw["resources"][name] <= 0:
            raise PreparationError(f"resources.{name} must be a positive integer")
    partition = _text(raw["resources"]["partition"], "partition")
    if not re.fullmatch(r"[A-Za-z0-9_-]+(?:,[A-Za-z0-9_-]+)*", partition):
        raise PreparationError("partition must list explicit native partitions")
    if not isinstance(raw["inputs"], Mapping) or not raw["inputs"] or set(raw["inputs"]) - {"ont", "ultima"}:
        raise PreparationError("inputs must explicitly select ont and/or ultima")
    result["inputs"] = {}
    for platform, supplied in raw["inputs"].items():
        _keys(supplied, {"source_cram", "source_index", "source_reference", "source_reference_fai", "reference_transform", "source_s3_uri", "source_sample_id", "sample_identity_evidence", "sampling_fraction", "seed", "source_sampling_seed"}, platform)
        item = dict(supplied)
        for field in ("source_cram", "source_index", "source_reference", "source_reference_fai", "sample_identity_evidence"):
            item[field] = _path(item[field], f"{platform}.{field}")
        if item["source_reference_fai"] != item["source_reference"] + ".fai":
            raise PreparationError("source_reference_fai must be the source decode reference's adjacent FAI")
        if item["reference_transform"] not in {"exact", "iupac_to_n"}:
            raise PreparationError("reference_transform must explicitly select exact or iupac_to_n")
        if not item["source_cram"].endswith(".cram") or item["source_index"] != item["source_cram"] + ".crai":
            raise PreparationError("each source requires its explicit adjacent CRAM index")
        _text(item["source_sample_id"], f"{platform}.source_sample_id")
        if not _text(item["source_s3_uri"], "source_s3_uri").startswith("s3://"):
            raise PreparationError("source_s3_uri must identify the accepted object")
        try:
            fraction = Decimal(_text(item["sampling_fraction"], "sampling_fraction"))
        except InvalidOperation as exc:
            raise PreparationError("sampling_fraction must be a decimal string") from exc
        if not fraction.is_finite() or not 0 < fraction < 1:
            raise PreparationError("sampling_fraction must be strictly between zero and one")
        for field in ("seed", "source_sampling_seed"):
            if type(item[field]) is not int or item[field] < 0:
                raise PreparationError(f"{field} must be a nonnegative integer")
        if item["seed"] == item["source_sampling_seed"]:
            raise PreparationError("subset and accepted-source sampling seeds must differ")
        result["inputs"][platform] = item
    return result


def header_fields(line):
    return dict(item.split(":", 1) for item in line.split("\t")[1:] if ":" in item)


def sequence_dictionary(header):
    result = {}
    for line in header.splitlines():
        if not line.startswith("@SQ\t"):
            continue
        fields = header_fields(line)
        name = fields.get("SN")
        try:
            length = int(fields["LN"])
        except (KeyError, ValueError) as exc:
            raise PreparationError("invalid sequence dictionary length") from exc
        digest = fields.get("M5", "").lower()
        if not name or name in result or length <= 0 or not re.fullmatch(r"[a-f0-9]{32}", digest):
            raise PreparationError("sequence dictionaries require unique SN, positive LN and sequence M5")
        result[name] = {"length": length, "md5": digest}
    if not result:
        raise PreparationError("sequence dictionary is empty")
    return result


def _fasta_hashes(reference, fai, normalize_names=()):
    """Read named indexed FASTA sequences; never trust FAI/header M5 alone."""
    rows = {}
    translation = bytes.maketrans(b"RYSWKMBDHV", b"NNNNNNNNNN")
    with Path(reference).open("rb") as handle:
        for line in Path(fai).read_text().splitlines():
            fields = line.split("\t")
            if len(fields) < 5 or not fields[0] or fields[0] in rows:
                raise PreparationError("reference FAI has malformed or duplicate contigs")
            name = fields[0]
            try:
                length, offset, bases, width = map(int, fields[1:5])
            except ValueError as exc:
                raise PreparationError("reference FAI requires valid integer offsets/lengths") from exc
            if min(length, bases) <= 0 or offset < 0 or width < bases:
                raise PreparationError("reference FAI has invalid sequence geometry")
            handle.seek(offset)
            size = ((length - 1) // bases) * width + (length - 1) % bases + 1
            sequence = handle.read(size).replace(b"\n", b"").replace(b"\r", b"").upper()
            if len(sequence) != length or any(c not in b"ACGTNRYSWKMBDHV" for c in set(sequence)):
                raise PreparationError(f"actual reference sequence disagrees with FAI/alphabet: {name}")
            row = {"length": length, "md5": hashlib.md5(sequence).hexdigest()}
            if name in normalize_names:
                row["iupac_to_n_md5"] = hashlib.md5(sequence.translate(translation)).hexdigest()
                row["iupac_positions"] = sum(sequence.count(c) for c in b"RYSWKMBDHV")
            rows[name] = row
    if not rows:
        raise PreparationError("reference FAI is empty")
    return rows


def verify_reference_transform(*, source_reference, source_fai, target_reference, target_fai, source_header, target_dictionary, policy):
    """Prove that the only allowed sequence change is source IUPAC to target N."""
    if policy not in {"exact", "iupac_to_n"}:
        raise PreparationError("reference transform policy must be explicit")
    source = sequence_dictionary(source_header)
    target = sequence_dictionary(target_dictionary)
    actual_source = _fasta_hashes(source_reference, source_fai, set(target) if policy == "iupac_to_n" else ())
    actual_target = _fasta_hashes(target_reference, target_fai)
    if set(actual_source) != set(source):
        raise PreparationError("actual source FASTA and CRAM header name different contigs")
    if set(actual_target) != set(target):
        raise PreparationError("actual target FASTA and target dictionary name different contigs")
    for name, expected in source.items():
        if {key: actual_source[name][key] for key in ("length", "md5")} != expected:
            raise PreparationError(f"actual source FASTA LN/M5 does not decode the source header: {name}")
    records = {}
    for name, expected in target.items():
        if actual_target[name] != expected:
            raise PreparationError(f"actual target FASTA LN/M5 differs from supplied target dictionary: {name}")
        if name not in actual_source or actual_source[name]["length"] != expected["length"]:
            raise PreparationError(f"reference conversion would change contig identity or length: {name}")
        selected = actual_source[name]
        digest = selected["md5"] if policy == "exact" else selected["iupac_to_n_md5"]
        if digest != expected["md5"]:
            raise PreparationError(f"reference transform {policy} cannot explain actual source/target sequence: {name}")
        records[name] = {"length": expected["length"], "source_md5": selected["md5"], "target_md5": expected["md5"], "transformed_source_md5": digest, "source_iupac_positions": selected.get("iupac_positions", 0)}
    return {"policy": policy, "source_contigs_verified": len(source), "target_contigs_verified": len(target), "iupac_positions_normalized": sum(row["source_iupac_positions"] for row in records.values()), "other_sequence_changes": 0, "coordinate_changes": 0, "contigs": records}


def prepare_header(source_header, target_dictionary, source_sample, sample_id, reference_audit=None):
    source = sequence_dictionary(source_header)
    target = sequence_dictionary(target_dictionary)
    for name, identity in target.items():
        transformed = (reference_audit or {}).get("contigs", {}).get(name)
        verified_conversion = ((reference_audit or {}).get("policy") == "iupac_to_n" and transformed is not None and source.get(name) == {"length": transformed["length"], "md5": transformed["source_md5"]} and identity == {"length": transformed["length"], "md5": transformed["target_md5"]} and transformed["transformed_source_md5"] == identity["md5"])
        if source.get(name) != identity and not verified_conversion:
            raise PreparationError(f"reference sequence LN/M5 mismatch or missing contig: {name}")
    hd = [line for line in source_header.splitlines() if line.startswith("@HD\t")]
    if len(hd) != 1 or header_fields(hd[0]).get("SO") != "coordinate":
        raise PreparationError("source must declare one coordinate-sorted header")
    source_order = [name for name in source if name in target]
    if source_order != list(target):
        raise PreparationError("selected source contigs must retain target order; sorting is a separate operation")
    read_groups = []
    other = []
    seen = set()
    for line in source_header.splitlines():
        if line.startswith(("@HD\t", "@SQ\t")):
            continue
        if line.startswith("@RG\t"):
            tags = header_fields(line)
            if not tags.get("ID") or tags["ID"] in seen or tags.get("SM") != source_sample:
                raise PreparationError("source RG IDs must be unique and every SM must match the explicit source sample")
            seen.add(tags["ID"])
            read_groups.append(tags["ID"])
            line = "\t".join("SM:" + sample_id if tag.startswith("SM:") else tag for tag in line.split("\t"))
        other.append(line)
    if not read_groups:
        raise PreparationError("source requires explicit read groups")
    sq = [line for line in target_dictionary.splitlines() if line.startswith("@SQ\t")]
    audit = {"retained_contigs": list(target), "excluded_contigs": [name for name in source if name not in target], "reference_sequence_identity": "actual_FASTA_source_IUPAC_to_target_N_verified" if (reference_audit or {}).get("policy") == "iupac_to_n" else "all_retained_SN_LN_M5_equal", "read_group_ids": read_groups, "source_sample_id": source_sample, "output_sample_id": sample_id, "sample_transform": "identity" if source_sample == sample_id else "explicit_provenance_bound_RG_SM_only"}
    return "\n".join([hd[0], *sq, *other]) + "\n", audit


def rewrite_sam(source: TextIO, destination: TextIO, output_header: str, allowed_contigs: set[str], allowed_read_groups: set[str], recompute_md_nm=False):
    """Project sampled records by names, preserving unplaced unmapped reads.

    samtools owns QNAME-consistent hash selection. Every retained record keeps
    its sequence, qualities and auxiliary fields. Flags are preserved except
    when a mate reference points to an excluded contig: clear proper-pair and
    mate-reverse, mark mate-unmapped, and remove invalid mate-only MC/MQ tags.
    """
    destination.write(output_header)
    counts = Counter()
    excluded = Counter()
    auxiliary = Counter()
    flag_digest = hashlib.sha256()
    content_digest = hashlib.sha256()
    read_group_counts = {name: {"primary_records": 0, "duplicate_primary_records": 0} for name in allowed_read_groups}
    for raw in source:
        if raw.startswith("@") or not raw.strip():
            continue
        fields = raw.rstrip("\n").split("\t")
        if len(fields) < 11:
            raise PreparationError("malformed sampled SAM record")
        flag = int(fields[1])
        counts["sampled_records"] += 1
        rname = fields[2]
        if rname != "*" and rname not in allowed_contigs:
            counts["excluded_records"] += 1
            excluded[rname] += 1
            continue
        if rname == "*" and not flag & 4:
            raise PreparationError("unplaced record is not flagged unmapped")
        rg = [item[5:] for item in fields[11:] if item.startswith("RG:Z:")]
        if len(rg) != 1 or rg[0] not in allowed_read_groups:
            raise PreparationError("record RG is absent, duplicated or not declared in the header")
        flag_digest.update(f"{fields[0]}\t{rg[0]}\t{flag}\n".encode())
        content_digest.update(_canonical_record_content(fields))
        group = read_group_counts.setdefault(rg[0], {"primary_records": 0, "duplicate_primary_records": 0})
        if not flag & (256 | 2048):
            group["primary_records"] += 1
            if flag & 1024:
                group["duplicate_primary_records"] += 1
        if fields[6] not in {"=", "*"} and fields[6] not in allowed_contigs:
            if not flag & 1:
                raise PreparationError("unpaired record unexpectedly names an excluded mate reference")
            fields[1] = str((flag | 8) & ~(2 | 32))
            fields[6:9] = ["*", "0", "0"]
            old_auxiliary = fields[11:]
            fields[11:] = [item for item in old_auxiliary if not item.startswith(("MC:", "MQ:"))]
            counts["excluded_mate_auxiliary_tags_removed"] += len(old_auxiliary) - len(fields[11:])
            counts["excluded_mate_reference_cleared"] += 1
        if recompute_md_nm:
            old_auxiliary = fields[11:]
            fields[11:] = [item for item in old_auxiliary if not item.startswith(("MD:", "NM:"))]
            counts["source_MD_NM_tags_removed_for_native_calmd"] += len(old_auxiliary) - len(fields[11:])
        counts["retained_records"] += 1
        for label, bit in (("unmapped", 4), ("secondary", 256), ("duplicate", 1024), ("supplementary", 2048)):
            if flag & bit:
                counts[label + "_retained"] += 1
        # A bounded auxiliary-tag observation avoids an unnecessary full-input
        # tag census. All auxiliary fields are emitted unchanged for every
        # retained record, including records beyond this observation window.
        if counts["retained_records"] <= 10000:
            for item in fields[11:]:
                auxiliary[item.split(":", 1)[0]] += 1
        destination.write("\t".join(fields) + "\n")
    if not counts["retained_records"]:
        raise PreparationError("sampled/projected output has zero retained records")
    return {"record_counts": dict(counts), "excluded_record_counts_by_contig": dict(excluded), "first_10000_retained_auxiliary_tag_counts": dict(auxiliary), "auxiliary_policy": "preserved_except_audited_excluded_mate_MC_MQ", "MD_NM_policy": "native_calmd_on_target_reference" if recompute_md_nm else "preserved", "unplaced_unmapped_policy": "preserve", "selection": "samtools_QNAME_hash_all_records_then_explicit_reference_projection", "selected_flags_sha256": flag_digest.hexdigest(), "selected_content_without_MD_NM_sha256": content_digest.hexdigest(), "selected_read_groups": read_group_counts}


def _canonical_record_content(fields):
    auxiliary = sorted(item for item in fields[11:] if not item.startswith(("MD:", "NM:")))
    return ("\t".join(fields[:11] + auxiliary) + "\n").encode()


def audit_flag_stream(source, allowed_read_groups=()):
    """Canonical QNAME/RG/FLAG fingerprint independent of the preparation writer."""
    digest = hashlib.sha256()
    content_digest = hashlib.sha256()
    groups = {name: {"primary_records": 0, "duplicate_primary_records": 0} for name in allowed_read_groups}
    count = 0
    for raw in source:
        if raw.startswith("@") or not raw.strip():
            continue
        fields = raw.rstrip("\n").split("\t")
        if len(fields) < 11:
            raise PreparationError("decoded flag audit received a malformed SAM record")
        flag = int(fields[1])
        read_group = [item[5:] for item in fields[11:] if item.startswith("RG:Z:")]
        if len(read_group) != 1 or not read_group[0]:
            raise PreparationError("decoded flag audit requires exactly one read group")
        if allowed_read_groups and read_group[0] not in groups:
            raise PreparationError("decoded flag audit found an undeclared read group")
        count += 1
        digest.update(f"{fields[0]}\t{read_group[0]}\t{flag}\n".encode())
        content_digest.update(_canonical_record_content(fields))
        counts = groups.setdefault(read_group[0], {"primary_records": 0, "duplicate_primary_records": 0})
        if not flag & (256 | 2048):
            counts["primary_records"] += 1
            if flag & 1024:
                counts["duplicate_primary_records"] += 1
    if not count:
        raise PreparationError("decoded flag audit has no records")
    return {"prepared_flags_sha256": digest.hexdigest(), "prepared_content_without_MD_NM_sha256": content_digest.hexdigest(), "prepared_read_groups": groups}
