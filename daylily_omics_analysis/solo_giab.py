"""Explicit, provider-neutral solo GIAB configuration and truth validation."""
from __future__ import annotations

import gzip
import hashlib
import json
import re
from pathlib import Path

CALLERS = {"ILMN": "tiddit", "ONT": "sniffles2", "ULTIMA": "ultima_gridss"}


def truthsets(config):
    section = config.get("giab_concordance")
    if section is None:
        return {}
    if not isinstance(section, dict) or section.get("reference_build") != "GRCh38":
        raise ValueError("giab_concordance requires explicit reference_build=GRCh38")
    units = section.get("truthsets")
    if not isinstance(units, dict):
        raise ValueError("giab_concordance.truthsets must be an AU-keyed mapping")
    return units


def validate_configuration(config, sample_rows):
    units = truthsets(config)
    known = {str(row["sample"]): row for row in sample_rows}
    for au, entry in units.items():
        if au not in known or not isinstance(entry, dict):
            raise ValueError(f"GIAB truth configured for unknown AU {au!r}")
        identity = entry.get("giab_id")
        if not isinstance(identity, str) or re.fullmatch(r"HG00[1-7]", identity) is None:
            raise ValueError(f"AU {au}: unsupported or unresolved GIAB identity")
        if str(known[au].get("EXTERNAL_SAMPLE_ID")) != identity:
            raise ValueError(f"AU {au}: GIAB identity contradicts supplied sample manifest")
        if not isinstance(entry.get("identity_evidence"), list) or not entry["identity_evidence"]:
            raise ValueError(f"AU {au}: confirmed identity evidence is required")
        if not isinstance(entry.get("snv"), dict):
            raise ValueError(f"AU {au}: SNV/indel truth is required")
        for kind in ("snv", "sv"):
            truth = entry.get(kind)
            if truth is None:
                continue
            expected = ("v4.2.1", "giabHC") if kind == "snv" else ("v5.0q", "giabHCv5q")
            if (truth.get("version"), truth.get("roi")) != expected:
                raise ValueError(f"AU {au}: {kind} truth version/ROI differs from the approved contract")
            if kind == "sv" and identity != "HG002":
                raise ValueError(f"AU {au}: solo SV concordance is HG002-only")
            for key in ("vcf", "tbi", "bed"):
                asset = truth.get(key)
                if (not isinstance(asset, dict) or not Path(str(asset.get("path", ""))).is_absolute()
                        or not str(asset.get("s3_uri", "")).startswith("s3://")
                        or re.fullmatch(r"[0-9a-f]{64}", str(asset.get("sha256", ""))) is None):
                    raise ValueError(f"AU {au}: {kind}.{key} requires exact path, S3 source and SHA-256")
            if truth["tbi"]["path"] != truth["vcf"]["path"] + ".tbi":
                raise ValueError(f"AU {au}: truth index does not match its VCF")
    validate_caller_configuration(config, units)


def validate_caller_configuration(config, units):
    """Retain the existing platform/caller/resource contract independently of ROI selection."""
    sv = config.get("solo_sv")
    if sv is None:
        if "solo_sv_profiled" in config:
            # A comparison capsule may contain two native SR reference lanes
            # for each AU. Its explicit profiled targets validate each lane;
            # the historical solo_sv contract intentionally selects one only.
            from .truvari_profiles import STRICT, NIST_B
            profiled = config["solo_sv_profiled"]
            if (not isinstance(profiled, dict)
                    or profiled.get("profiles") != [STRICT.name, NIST_B.name]
                    or not profiled.get("partition")
                    or not isinstance(profiled.get("threads"), int)
                    or profiled["threads"] < 1
                    or not units or any(not entry.get("sv") for entry in units.values())
                    or not config.get("truvari_sv_benchmark", {}).get("enabled")):
                raise ValueError("Profiled solo SV requires explicit resources, both approved profiles and per-AU HG002 truth")
            return
        if any(entry.get("sv") for entry in units.values()):
            raise ValueError("HG002 SV truth requires explicit solo_sv configuration")
        return
    if not isinstance(sv, dict) or not isinstance(sv.get("analysis_units"), dict):
        raise ValueError("solo_sv.analysis_units must be an explicit mapping")
    expected_units = {au for au, entry in units.items() if entry.get("sv")}
    if set(sv["analysis_units"]) != expected_units:
        raise ValueError("solo_sv AUs must exactly match configured HG002 SV truth AUs")
    for au, entry in sv["analysis_units"].items():
        caller = CALLERS.get(entry.get("platform"))
        if caller is None or entry.get("caller") != caller:
            raise ValueError(f"AU {au}: unsupported platform/SV caller combination")
        if not entry.get("aligner") or not entry.get("deduper"):
            raise ValueError(f"AU {au}: exact aligner and deduper are required")
        if not isinstance(config.get("truvari_sv_benchmark"), dict) or config["truvari_sv_benchmark"].get("enabled") is not True:
            raise ValueError("HG002 solo SV requires enabled Truvari concordance")
        if caller == "tiddit":
            if config.get("tiddit", {}).get("threads", 0) < 1 or not config.get("tiddit", {}).get("partition"):
                raise ValueError("TIDDIT requires its native explicit resource configuration")
            continue
        resources = sv.get("resources", {}).get(caller)
        if not isinstance(resources, dict):
            raise ValueError(f"AU {au}: explicit {caller} resources are required")
        for field in ("threads", "mem_mb"):
            value = resources.get(field)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{caller}.{field} must be a positive integer")
        if not resources.get("partition"):
            raise ValueError(f"{caller}.partition is required")
        if caller == "ultima_gridss" and (resources["threads"] < 2 or resources["mem_mb"] < 64000):
            raise ValueError("Ultima SV requires at least two threads and 64000 MB node capacity")


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def validate_truth_assets(au, entry, reference_fai):
    lengths = {}
    with Path(reference_fai).open() as handle:
        for line in handle:
            fields = line.rstrip().split("\t")
            lengths[fields[0]] = int(fields[1])
    if lengths.get("chr1") != 248956422:
        raise ValueError("GIAB GRCh38 requires chr-prefixed GRCh38 reference contigs")
    evidence = []
    for kind in ("snv", "sv"):
        truth = entry.get(kind)
        if truth is None:
            continue
        for role in ("vcf", "tbi", "bed"):
            asset = truth[role]
            path = Path(asset["path"])
            if not path.is_file() or path.stat().st_size == 0:
                raise ValueError(f"Missing GIAB {kind} {role}: {path}")
            digest = sha256_file(path)
            if digest != asset["sha256"]:
                raise ValueError(f"GIAB truth checksum mismatch: {path}")
            evidence.append({"kind": kind, "role": role, **asset, "size": path.stat().st_size})
        contigs = {}
        samples = None
        with gzip.open(truth["vcf"]["path"], "rt") as handle:
            for line in handle:
                if line.startswith("##contig=<"):
                    name = re.search(r"(?:<|,)ID=([^,>]+)", line)
                    length = re.search(r"(?:<|,)length=([0-9]+)", line, re.I)
                    if name and length:
                        contigs[name.group(1)] = int(length.group(1))
                if line.startswith("#CHROM\t"):
                    samples = line.rstrip().split("\t")[9:]
                    break
                if not line.startswith("#"):
                    break
        if not contigs or samples is None or entry["giab_id"] not in samples:
            raise ValueError(f"GIAB {kind} VCF lacks expected sample/contig header")
        if any(lengths.get(name) != length for name, length in contigs.items()):
            raise ValueError(f"GIAB {kind} VCF/reference contig mismatch")
        regions = 0
        with Path(truth["bed"]["path"]).open() as handle:
            for line in handle:
                if not line.strip() or line.startswith(("#", "track ", "browser ")):
                    continue
                fields = line.split()
                if len(fields) < 3 or fields[0] not in contigs:
                    raise ValueError(f"GIAB {kind} BED has an unknown contig")
                start, end = int(fields[1]), int(fields[2])
                if not 0 <= start < end <= contigs[fields[0]]:
                    raise ValueError(f"GIAB {kind} BED has invalid coordinates")
                regions += 1
        if regions == 0:
            raise ValueError(f"GIAB {kind} BED contains no benchmark regions")
    return {"schema": "dayoa.solo_giab_truth/1", "analysis_unit": au, "giab_id": entry["giab_id"],
            "reference_build": "GRCh38", "reference_fai": str(reference_fai), "assets": evidence,
            "identity_evidence": entry["identity_evidence"],
            "configuration_sha256": hashlib.sha256(json.dumps(entry, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analysis-unit", required=True)
    parser.add_argument("--entry-json", required=True)
    parser.add_argument("--reference-fai", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--qualified-receipt-json", help="Explicit existing owning qualification and source URI; reuse without new asset checks")
    args = parser.parse_args()
    if args.qualified_receipt_json is not None:
        source = json.loads(args.qualified_receipt_json)
        result = {"schema": "dayoa.solo_giab_truth_reuse/1",
                  "analysis_unit": args.analysis_unit,
                  "source_analysis_unit": source["receipt"]["analysis_unit"],
                  "source_receipt_uri": source["source_uri"],
                  "qualified_receipt": source["receipt"],
                  "qualification_reused_without_new_asset_checks": True}
    else:
        result = validate_truth_assets(args.analysis_unit, json.loads(args.entry_json), args.reference_fai)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, sort_keys=True, indent=2) + "\n")
