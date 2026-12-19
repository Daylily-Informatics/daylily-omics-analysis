"""Directional copy-state benchmarking for HG002 CNVscope calls.

The GIAB/Q100 structural-variant benchmark is not a comprehensive CNV truth
set.  This diagnostic therefore builds an explicitly limited directional truth
projection from high-confidence deletions and tandem-remapped insertions, then
compares CNVscope loss/gain intervals with a reciprocal-overlap contract.  Raw
VCFs remain authoritative and every unscored source record is retained in an
exclusion table.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import os
import shutil
import sys
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from daylily_omics_analysis.hiomr2_component_status import (
    Hiomr2ComponentStatusError,
    load_component_receipt,
)


RECEIPT_SCHEMA = "dayoa.hiomr2_cnvscope_copy_state_benchmark/1.0"
COMPLETE_SCHEMA = "dayoa.hiomr2_cnvscope_copy_state_complete/1.0"
MINIMUM_SIZE_BP = 1_000
RECIPROCAL_OVERLAP = 0.30
DIRECTIONS = ("LOSS", "GAIN")
SCOPES = ("pass", "all")


class Hiomr2CnvCopyStateError(RuntimeError):
    """Raised when terminal copy-state evidence cannot be published."""


@dataclass(frozen=True)
class Event:
    source: str
    record_key: str
    chrom: str
    start0: int
    end0: int
    direction: str
    copy_number: int | None
    expected_copy_number: int | None
    native_filter: str
    source_id: str
    source_svtype: str
    variant_size_bp: int
    truth_kind: str

    @property
    def interval_size_bp(self) -> int:
        return self.end0 - self.start0

    def row(self) -> dict[str, object]:
        return {
            "source": self.source,
            "record_key": self.record_key,
            "chrom": self.chrom,
            "start0": self.start0,
            "end0": self.end0,
            "interval_size_bp": self.interval_size_bp,
            "variant_size_bp": self.variant_size_bp,
            "direction": self.direction,
            "copy_number": ("." if self.copy_number is None else self.copy_number),
            "expected_copy_number": (
                "." if self.expected_copy_number is None else self.expected_copy_number
            ),
            "native_filter": self.native_filter,
            "source_id": self.source_id,
            "source_svtype": self.source_svtype,
            "truth_kind": self.truth_kind,
        }




def _json_write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _required_file(path: Path, label: str) -> Path:
    if path.is_symlink() or not path.is_file() or path.stat().st_size <= 0:
        raise Hiomr2CnvCopyStateError(
            f"missing, empty, or non-materialized {label}: {path}"
        )
    return path.resolve()


def _open_text(path: Path):
    return (
        gzip.open(path, "rt", encoding="utf-8")
        if path.name.endswith(".gz")
        else path.open("r", encoding="utf-8")
    )


def _parse_info(value: str) -> dict[str, str | bool]:
    if value == ".":
        return {}
    parsed: dict[str, str | bool] = {}
    for token in value.split(";"):
        if not token:
            raise ValueError(f"empty INFO token in {value!r}")
        if "=" in token:
            key, item = token.split("=", 1)
            parsed[key] = item
        else:
            parsed[token] = True
    return parsed


def _record_key(prefix: str, line: str) -> str:
    return prefix + "_" + hashlib.sha256(line.encode("utf-8")).hexdigest()


def _load_bed(path: Path) -> dict[str, tuple[tuple[int, int], ...]]:
    intervals: dict[str, list[tuple[int, int]]] = defaultdict(list)
    with path.open("r", encoding="utf-8") as handle:
        for number, raw in enumerate(handle, start=1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            fields = line.split("\t")
            if len(fields) < 3:
                raise ValueError(f"malformed BED line {number}: {line!r}")
            start = int(fields[1])
            end = int(fields[2])
            if start < 0 or end <= start:
                raise ValueError(f"invalid BED interval at line {number}: {line!r}")
            intervals[fields[0]].append((start, end))
    if not intervals:
        raise ValueError(f"truth BED has no intervals: {path}")
    return {chrom: tuple(sorted(values)) for chrom, values in intervals.items()}


def _contained(
    intervals: Mapping[str, Sequence[tuple[int, int]]],
    chrom: str,
    start0: int,
    end0: int,
) -> bool:
    for bed_start, bed_end in intervals.get(chrom, ()):
        if bed_start > start0:
            break
        if bed_start <= start0 and end0 <= bed_end:
            return True
    return False


def _autosome(chrom: str) -> bool:
    if not chrom.startswith("chr"):
        return False
    try:
        number = int(chrom[3:])
    except ValueError:
        return False
    return 1 <= number <= 22


def _vcf(path: Path) -> tuple[tuple[str, ...], list[str]]:
    samples: tuple[str, ...] = ()
    records: list[str] = []
    with _open_text(path) as handle:
        for raw in handle:
            line = raw.rstrip("\n")
            if line.startswith("#CHROM"):
                samples = tuple(line.split("\t")[9:])
            elif line and not line.startswith("#"):
                records.append(line)
    if not samples:
        raise ValueError(f"VCF has no sample header: {path}")
    return samples, records


def _sample_value(
    columns: Sequence[str], samples: Sequence[str], sample: str
) -> tuple[list[str], list[str]]:
    if sample not in samples:
        raise ValueError(f"sample {sample!r} absent from VCF samples {samples!r}")
    sample_index = samples.index(sample)
    if len(columns) != 9 + len(samples):
        raise ValueError("VCF record/sample column count mismatch")
    return columns[8].split(":"), columns[9 + sample_index].split(":")


def _alternate_count(
    columns: Sequence[str], samples: Sequence[str], sample: str
) -> int:
    keys, values = _sample_value(columns, samples, sample)
    if "GT" not in keys:
        raise ValueError("truth record lacks FORMAT/GT")
    index = keys.index("GT")
    genotype = values[index] if index < len(values) else "."
    alleles = genotype.replace("|", "/").split("/")
    if len(alleles) != 2 or any(allele not in {"0", "1"} for allele in alleles):
        raise ValueError(f"truth genotype is not diploid biallelic: {genotype!r}")
    return sum(allele == "1" for allele in alleles)


def _integer_info(info: Mapping[str, str | bool], key: str) -> int:
    value = info.get(key)
    if value in {None, True, ""}:
        raise ValueError(f"missing scalar INFO/{key}")
    text = str(value)
    if "," in text:
        raise ValueError(f"INFO/{key} is not scalar: {text!r}")
    return int(text)


def _variant_size(info: Mapping[str, str | bool], ref: str, alt: str) -> int:
    value = info.get("SVLEN")
    if value not in {None, True, ""}:
        text = str(value)
        if "," in text:
            raise ValueError(f"INFO/SVLEN is not scalar: {text!r}")
        return abs(int(text))
    if not alt.startswith("<"):
        return abs(len(alt) - len(ref))
    raise ValueError("record lacks scalar INFO/SVLEN")


def _exclusion(
    *, prefix: str, line: str, columns: Sequence[str], reason: str
) -> dict[str, object]:
    return {
        "record_key": _record_key(prefix, line),
        "chrom": columns[0] if columns else ".",
        "pos": columns[1] if len(columns) > 1 else ".",
        "id": columns[2] if len(columns) > 2 else ".",
        "native_filter": columns[6] if len(columns) > 6 else ".",
        "reason": reason.replace("\t", " ").replace("\n", " "),
    }


def _truth_projection(
    path: Path,
    *,
    truth_sample: str,
    intervals: Mapping[str, Sequence[tuple[int, int]]],
    minimum_size_bp: int,
) -> tuple[list[Event], list[dict[str, object]]]:
    samples, records = _vcf(path)
    events: list[Event] = []
    exclusions: list[dict[str, object]] = []
    for line in records:
        columns = line.split("\t")
        reason = ""
        try:
            if len(columns) < 10:
                raise ValueError("record has fewer than ten VCF columns")
            if columns[6] != "PASS":
                raise ValueError("excluded_non_pass_truth_record")
            if not _autosome(columns[0]):
                raise ValueError("excluded_non_autosome")
            info = _parse_info(columns[7])
            svtype = str(info.get("SVTYPE") or "").upper()
            size = _variant_size(info, columns[3], columns[4])
            if size < minimum_size_bp:
                raise ValueError("excluded_size_lt_minimum")
            alternate_count = _alternate_count(columns, samples, truth_sample)
            if alternate_count == 0:
                raise ValueError("excluded_reference_genotype")
            if svtype == "DEL":
                pos = int(columns[1])
                start0 = pos - 1
                raw_end = info.get("END")
                end0 = (
                    int(str(raw_end))
                    if raw_end not in {None, True, ""}
                    else start0 + max(size, len(columns[3]) - len(columns[4]))
                )
                direction = "LOSS"
                expected_cn = 2 - alternate_count
                truth_kind = "q100_high_confidence_deletion"
            elif svtype == "INS":
                if str(info.get("REMAP") or "").lower() != "tandem":
                    raise ValueError("excluded_gain_without_tandem_remap")
                trf_start = _integer_info(info, "TRFstart")
                trf_end = _integer_info(info, "TRFend")
                start0 = trf_start - 1
                end0 = trf_end
                direction = "GAIN"
                expected_cn = 2 + alternate_count
                truth_kind = "q100_tandem_insertion_trf_interval_proxy"
            else:
                raise ValueError(f"excluded_svtype_{svtype or 'UNKNOWN'}")
            if start0 < 0 or end0 <= start0:
                raise ValueError("excluded_invalid_interval")
            if not _contained(intervals, columns[0], start0, end0):
                raise ValueError("excluded_outside_truth_bed")
            events.append(
                Event(
                    source="truth",
                    record_key=_record_key("TRUTH", line),
                    chrom=columns[0],
                    start0=start0,
                    end0=end0,
                    direction=direction,
                    copy_number=None,
                    expected_copy_number=expected_cn,
                    native_filter=columns[6],
                    source_id=columns[2],
                    source_svtype=svtype,
                    variant_size_bp=size,
                    truth_kind=truth_kind,
                )
            )
        except Exception as exc:
            reason = str(exc)
        if reason:
            exclusions.append(
                _exclusion(
                    prefix="TRUTH",
                    line=line,
                    columns=columns,
                    reason=reason,
                )
            )
    return events, exclusions


def _query_projection(
    path: Path,
    *,
    query_sample: str,
    intervals: Mapping[str, Sequence[tuple[int, int]]],
    minimum_size_bp: int,
) -> tuple[list[Event], list[dict[str, object]]]:
    samples, records = _vcf(path)
    if samples != (query_sample,):
        raise ValueError(
            f"CNVscope query must contain exactly {query_sample!r}; observed {samples!r}"
        )
    events: list[Event] = []
    exclusions: list[dict[str, object]] = []
    for line in records:
        columns = line.split("\t")
        reason = ""
        try:
            if len(columns) != 10:
                raise ValueError("query record does not have one sample column")
            if not _autosome(columns[0]):
                raise ValueError("excluded_non_autosome")
            info = _parse_info(columns[7])
            copy_number = _integer_info(info, "CN")
            if copy_number < 0:
                raise ValueError("excluded_negative_copy_number")
            if copy_number == 2:
                raise ValueError("excluded_neutral_cn2")
            pos = int(columns[1])
            end = _integer_info(info, "END")
            start0 = pos - 1
            end0 = end
            if start0 < 0 or end0 <= start0:
                raise ValueError("excluded_invalid_interval")
            size = _variant_size(info, columns[3], columns[4])
            if max(size, end0 - start0) < minimum_size_bp:
                raise ValueError("excluded_size_lt_minimum")
            if not _contained(intervals, columns[0], start0, end0):
                raise ValueError("excluded_outside_truth_bed")
            events.append(
                Event(
                    source="query",
                    record_key=_record_key("QUERY", line),
                    chrom=columns[0],
                    start0=start0,
                    end0=end0,
                    direction="LOSS" if copy_number < 2 else "GAIN",
                    copy_number=copy_number,
                    expected_copy_number=None,
                    native_filter=columns[6],
                    source_id=columns[2],
                    source_svtype=str(info.get("SVTYPE") or "UNKNOWN"),
                    variant_size_bp=size,
                    truth_kind=".",
                )
            )
        except Exception as exc:
            reason = str(exc)
        if reason:
            exclusions.append(
                _exclusion(
                    prefix="QUERY",
                    line=line,
                    columns=columns,
                    reason=reason,
                )
            )
    return events, exclusions


def _reciprocal_overlap(truth: Event, query: Event) -> tuple[int, float, float] | None:
    overlap = min(truth.end0, query.end0) - max(truth.start0, query.start0)
    if overlap <= 0:
        return None
    return (
        overlap,
        overlap / truth.interval_size_bp,
        overlap / query.interval_size_bp,
    )


def _match(
    truth: Sequence[Event],
    query: Sequence[Event],
    reciprocal_overlap: float,
) -> tuple[list[dict[str, object]], set[int], set[int]]:
    candidates: list[tuple[float, int, int, str, str, int, int, float, float]] = []
    for truth_index, truth_event in enumerate(truth):
        for query_index, query_event in enumerate(query):
            if (
                truth_event.chrom != query_event.chrom
                or truth_event.direction != query_event.direction
            ):
                continue
            overlap = _reciprocal_overlap(truth_event, query_event)
            if overlap is None:
                continue
            overlap_bp, truth_fraction, query_fraction = overlap
            if min(truth_fraction, query_fraction) < reciprocal_overlap:
                continue
            candidates.append(
                (
                    -min(truth_fraction, query_fraction),
                    -overlap_bp,
                    abs(truth_event.interval_size_bp - query_event.interval_size_bp),
                    truth_event.record_key,
                    query_event.record_key,
                    truth_index,
                    query_index,
                    truth_fraction,
                    query_fraction,
                )
            )
    matched_truth: set[int] = set()
    matched_query: set[int] = set()
    rows: list[dict[str, object]] = []
    for candidate in sorted(candidates):
        (
            _score,
            negative_overlap,
            _size_delta,
            _truth_key,
            _query_key,
            truth_index,
            query_index,
            truth_fraction,
            query_fraction,
        ) = candidate
        if truth_index in matched_truth or query_index in matched_query:
            continue
        matched_truth.add(truth_index)
        matched_query.add(query_index)
        truth_event = truth[truth_index]
        query_event = query[query_index]
        rows.append(
            {
                "truth_record_key": truth_event.record_key,
                "query_record_key": query_event.record_key,
                "chrom": truth_event.chrom,
                "direction": truth_event.direction,
                "truth_start0": truth_event.start0,
                "truth_end0": truth_event.end0,
                "query_start0": query_event.start0,
                "query_end0": query_event.end0,
                "overlap_bp": -negative_overlap,
                "truth_overlap_fraction": f"{truth_fraction:.12g}",
                "query_overlap_fraction": f"{query_fraction:.12g}",
                "truth_expected_copy_number": truth_event.expected_copy_number,
                "query_copy_number": query_event.copy_number,
                "exact_copy_number_proxy_match": (
                    truth_event.expected_copy_number == query_event.copy_number
                ),
                "query_native_filter": query_event.native_filter,
            }
        )
    return rows, matched_truth, matched_query


def _rates(tp_base: int, tp_comp: int, fp: int, fn: int) -> dict[str, object]:
    precision = tp_comp / (tp_comp + fp) if tp_comp + fp else 0.0
    recall = tp_base / (tp_base + fn) if tp_base + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "TP-base": tp_base,
        "TP-comp": tp_comp,
        "FP": fp,
        "FN": fn,
        "precision": precision,
        "recall": recall,
        "f1": f1,
    }


def _scope_metrics(
    truth: Sequence[Event],
    query: Sequence[Event],
    reciprocal_overlap: float,
) -> tuple[dict[str, object], list[dict[str, object]], list[Event], list[Event]]:
    matches, matched_truth, matched_query = _match(truth, query, reciprocal_overlap)
    overall = _rates(
        len(matched_truth),
        len(matched_query),
        len(query) - len(matched_query),
        len(truth) - len(matched_truth),
    )
    exact_cn = sum(bool(row["exact_copy_number_proxy_match"]) for row in matches)
    overall.update(
        {
            "truth_records": len(truth),
            "query_records": len(query),
            "exact_copy_number_proxy_matches": exact_cn,
            "copy_number_proxy_concordance": (
                exact_cn / len(matches) if matches else 0.0
            ),
        }
    )
    by_direction: dict[str, dict[str, object]] = {}
    for direction in DIRECTIONS:
        truth_count = sum(event.direction == direction for event in truth)
        query_count = sum(event.direction == direction for event in query)
        direction_matches = [row for row in matches if row["direction"] == direction]
        by_direction[direction] = _rates(
            len(direction_matches),
            len(direction_matches),
            query_count - len(direction_matches),
            truth_count - len(direction_matches),
        )
        by_direction[direction].update(
            {"truth_records": truth_count, "query_records": query_count}
        )
    return (
        {"overall": overall, "by_direction": by_direction},
        matches,
        [event for index, event in enumerate(query) if index not in matched_query],
        [event for index, event in enumerate(truth) if index not in matched_truth],
    )


def _write_tsv(
    path: Path, rows: Iterable[Mapping[str, object]], fields: Sequence[str]
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=fields, delimiter="\t", lineterminator="\n"
        )
        writer.writeheader()
        writer.writerows(rows)


def _multiqc_rows(
    *,
    analysis_unit: str,
    status: str,
    metrics: Mapping[str, Mapping[str, object]],
    excluded_records: int,
) -> list[dict[str, object]]:
    rows = []
    for scope in SCOPES:
        scope_metrics = metrics.get(scope, {}).get("overall", {})
        rows.append(
            {
                "Sample": f"HG002.cnvscope_copy_state_{scope}",
                "SampleID": "HG002",
                "AnalysisUnitUID": analysis_unit,
                "entity_scope": "analysis_unit",
                "declared_grain": "analysis_unit_query",
                "tool": "CNVscope copy-state",
                "tool_code": "cnvscope",
                "query": f"cnvscope_copy_state_{scope}",
                "status": status,
                "TP-base": scope_metrics.get("TP-base", "."),
                "TP-comp": scope_metrics.get("TP-comp", "."),
                "FP": scope_metrics.get("FP", "."),
                "FN": scope_metrics.get("FN", "."),
                "precision": scope_metrics.get("precision", "."),
                "recall": scope_metrics.get("recall", "."),
                "f1": scope_metrics.get("f1", "."),
                "projected_records": scope_metrics.get("query_records", "."),
                "excluded_records": excluded_records,
                "benchmark_kind": "q100_derived_copy_state_directional_proxy",
                "truth_scope": "GIAB_GRCh38_v5.0q_DEL_and_tandem_REMAP_INS_ge1kb",
                "match_policy": "same_direction_and_30pct_reciprocal_overlap",
            }
        )
    return rows


def run_benchmark(args: argparse.Namespace) -> dict[str, object]:
    output_root = Path(args.output_root).resolve()
    if output_root.exists():
        if (
            output_root.is_symlink()
            or not output_root.is_dir()
            or any(output_root.iterdir())
        ):
            raise Hiomr2CnvCopyStateError(
                f"refusing to replace nonempty or unsafe benchmark root: {output_root}"
            )
        output_root.rmdir()
    staging = output_root.parent / f".{output_root.name}.{uuid.uuid4().hex}.staging"
    staging.mkdir(parents=True)
    try:
        component_receipt = getattr(args, "component_receipt", None)
        if component_receipt:
            required_component_args = {
                "component_id": getattr(args, "component_id", None),
                "query_vcf_role": getattr(args, "query_vcf_role", None),
                "query_tbi_role": getattr(args, "query_tbi_role", None),
            }
            missing_component_args = sorted(
                key for key, value in required_component_args.items() if not value
            )
            if missing_component_args:
                raise Hiomr2CnvCopyStateError(
                    "component-backed CNVscope benchmark is missing: "
                    + ", ".join(missing_component_args)
                )
            upstream = load_component_receipt(
                component_receipt,
                validate_artifacts=True,
                expected_analysis_unit_uid=args.query_sample,
                expected_component_id=getattr(args, "component_id", None),
            )
            if upstream["status"] != "PASS":
                error = (
                    f"upstream component {upstream['component_id']} terminated "
                    f"{upstream['status']}: {upstream['reason']['code']}: "
                    f"{upstream['reason']['message']}"
                )
                parameters = {
                    "benchmark_kind": "q100_derived_copy_state_directional_proxy",
                    "upstream_component_id": upstream["component_id"],
                    "upstream_component_status": upstream["status"],
                    "minimum_size_bp": args.minimum_size_bp,
                    "reciprocal_overlap": args.reciprocal_overlap,
                }
                receipt = {
                    "schema": RECEIPT_SCHEMA,
                    "status": "DIAGNOSTIC_FAILED",
                    "error": error,
                    "query_sample": args.query_sample,
                    "truth_sample": args.truth_sample,
                    "upstream_component_receipt": str(
                        Path(component_receipt).resolve()
                    ),
                    "parameters": parameters,
                    "metrics": {},
                    "multiqc_rows": _multiqc_rows(
                        analysis_unit=args.query_sample,
                        status="DIAGNOSTIC_FAILED",
                        metrics={},
                        excluded_records=0,
                    ),
                    "artifacts": ["parameters.json", "diagnostic_failure.json"],
                }
                _json_write(staging / "parameters.json", parameters)
                _json_write(staging / "diagnostic_failure.json", receipt)
                _json_write(staging / "terminal_receipt.json", receipt)
                _json_write(
                    staging / "complete.json",
                    {
                        "schema": COMPLETE_SCHEMA,
                        "status": "SUCCESS",
                        "diagnostic_status": "DIAGNOSTIC_FAILED",
                        "terminal": True,
                        "receipt": "terminal_receipt.json",
                    },
                )
                os.replace(staging, output_root)
                return receipt
            artifacts = {
                str(artifact["role"]): str(artifact["path"])
                for artifact in upstream["artifacts"]
            }
            try:
                args.query_vcf = artifacts[getattr(args, "query_vcf_role")]
                args.query_tbi = artifacts[getattr(args, "query_tbi_role")]
            except KeyError as exc:
                raise Hiomr2CnvCopyStateError(
                    f"PASS component {upstream['component_id']!r} does not authorize "
                    f"required query artifact role {exc.args[0]!r}"
                ) from exc
        elif not args.query_vcf or not args.query_tbi:
            raise Hiomr2CnvCopyStateError(
                "benchmark requires either query VCF/index paths or one component receipt"
            )
        query_vcf = _required_file(Path(args.query_vcf), "CNVscope query VCF")
        query_tbi = _required_file(Path(args.query_tbi), "CNVscope query index")
        truth_vcf = _required_file(Path(args.truth_vcf), "GIAB/Q100 truth VCF")
        truth_tbi = _required_file(Path(args.truth_tbi), "GIAB/Q100 truth index")
        truth_bed = _required_file(Path(args.truth_bed), "GIAB/Q100 truth BED")
        parameters = {
            "benchmark_kind": "q100_derived_copy_state_directional_proxy",
            "minimum_size_bp": args.minimum_size_bp,
            "reciprocal_overlap": args.reciprocal_overlap,
            "truth_loss_policy": "PASS autosomal DEL within truth BED",
            "truth_gain_policy": (
                "PASS autosomal INS with REMAP=tandem and TRFstart/TRFend within truth BED"
            ),
            "query_direction_policy": "INFO/CN<2 LOSS; INFO/CN>2 GAIN; CN=2 excluded",
            "primary_scope": "PASS",
            "secondary_scope": "all_native_filters",
            "matching_algorithm": (
                "deterministic_greedy_one_to_one_by_maximum_minimum_reciprocal_overlap"
            ),
            "limitations": (
                "This is a directional CNV diagnostic derived from GIAB/Q100 SV truth, "
                "not a comprehensive genome-wide or clinical copy-number truth set. "
                "GAIN expected copy number is an allele-count proxy."
            ),
        }
        metrics: dict[str, Mapping[str, object]] = {}
        status = "SUCCESS"
        error = ""
        truth_events: list[Event] = []
        query_events: list[Event] = []
        truth_exclusions: list[dict[str, object]] = []
        query_exclusions: list[dict[str, object]] = []
        scope_matches: list[dict[str, object]] = []
        unmatched_query_rows: list[dict[str, object]] = []
        unmatched_truth_rows: list[dict[str, object]] = []
        try:
            intervals = _load_bed(truth_bed)
            truth_events, truth_exclusions = _truth_projection(
                truth_vcf,
                truth_sample=args.truth_sample,
                intervals=intervals,
                minimum_size_bp=args.minimum_size_bp,
            )
            query_events, query_exclusions = _query_projection(
                query_vcf,
                query_sample=args.query_sample,
                intervals=intervals,
                minimum_size_bp=args.minimum_size_bp,
            )
            if not truth_events:
                raise ValueError("copy-state truth projection is empty")
            if not query_events:
                raise ValueError("CNVscope copy-state query projection is empty")
            for scope in SCOPES:
                scoped_query = [
                    event
                    for event in query_events
                    if scope == "all" or event.native_filter == "PASS"
                ]
                result, matches, unmatched_query, unmatched_truth = _scope_metrics(
                    truth_events, scoped_query, args.reciprocal_overlap
                )
                metrics[scope] = result
                scope_matches.extend({"scope": scope, **row} for row in matches)
                unmatched_query_rows.extend(
                    {"scope": scope, **event.row()} for event in unmatched_query
                )
                unmatched_truth_rows.extend(
                    {"scope": scope, **event.row()} for event in unmatched_truth
                )
        except Exception as exc:
            status = "DIAGNOSTIC_FAILED"
            error = str(exc)

        event_fields = tuple(Event.__dataclass_fields__) + ("interval_size_bp",)
        event_rows = []
        for event in truth_events:
            row = event.row()
            event_rows.append({field: row[field] for field in event_fields})
        _write_tsv(staging / "truth_events.tsv", event_rows, event_fields)
        event_rows = []
        for event in query_events:
            row = event.row()
            event_rows.append({field: row[field] for field in event_fields})
        _write_tsv(staging / "query_events.tsv", event_rows, event_fields)
        exclusion_fields = (
            "record_key",
            "chrom",
            "pos",
            "id",
            "native_filter",
            "reason",
        )
        _write_tsv(staging / "truth_exclusions.tsv", truth_exclusions, exclusion_fields)
        _write_tsv(staging / "query_exclusions.tsv", query_exclusions, exclusion_fields)
        match_fields = (
            "scope",
            "truth_record_key",
            "query_record_key",
            "chrom",
            "direction",
            "truth_start0",
            "truth_end0",
            "query_start0",
            "query_end0",
            "overlap_bp",
            "truth_overlap_fraction",
            "query_overlap_fraction",
            "truth_expected_copy_number",
            "query_copy_number",
            "exact_copy_number_proxy_match",
            "query_native_filter",
        )
        _write_tsv(staging / "matches.tsv", scope_matches, match_fields)
        scoped_event_fields = ("scope",) + event_fields
        _write_tsv(
            staging / "unmatched_query.tsv",
            unmatched_query_rows,
            scoped_event_fields,
        )
        _write_tsv(
            staging / "unmatched_truth.tsv",
            unmatched_truth_rows,
            scoped_event_fields,
        )
        metric_rows = []
        for scope, payload in metrics.items():
            for direction, values in (
                ("ALL", payload["overall"]),
                *tuple(payload["by_direction"].items()),
            ):
                metric_rows.append({"scope": scope, "direction": direction, **values})
        metric_fields = (
            "scope",
            "direction",
            "truth_records",
            "query_records",
            "TP-base",
            "TP-comp",
            "FP",
            "FN",
            "precision",
            "recall",
            "f1",
            "exact_copy_number_proxy_matches",
            "copy_number_proxy_concordance",
        )
        _write_tsv(
            staging / "metrics.tsv",
            (
                {field: row.get(field, ".") for field in metric_fields}
                for row in metric_rows
            ),
            metric_fields,
        )
        multiqc_rows = _multiqc_rows(
            analysis_unit=args.query_sample,
            status=status,
            metrics=metrics,
            excluded_records=len(query_exclusions),
        )
        receipt = {
            "schema": RECEIPT_SCHEMA,
            "status": status,
            "error": error or None,
            "query_sample": args.query_sample,
            "truth_sample": args.truth_sample,
            "query_vcf": str(query_vcf),
            "query_vcf_sha256": None,
            "query_tbi_sha256": None,
            "truth_vcf": str(truth_vcf),
            "truth_vcf_sha256": None,
            "truth_tbi_sha256": None,
            "truth_bed": str(truth_bed),
            "truth_bed_sha256": None,
            "parameters": parameters,
            "truth_record_count": len(truth_events) + len(truth_exclusions),
            "truth_projected_record_count": len(truth_events),
            "truth_excluded_record_count": len(truth_exclusions),
            "truth_exclusion_reason_counts": dict(
                sorted(Counter(row["reason"] for row in truth_exclusions).items())
            ),
            "query_record_count": len(query_events) + len(query_exclusions),
            "query_projected_record_count": len(query_events),
            "query_excluded_record_count": len(query_exclusions),
            "query_exclusion_reason_counts": dict(
                sorted(Counter(row["reason"] for row in query_exclusions).items())
            ),
            "metrics": metrics,
            "multiqc_rows": multiqc_rows,
            "artifacts": [
                "truth_events.tsv",
                "truth_exclusions.tsv",
                "query_events.tsv",
                "query_exclusions.tsv",
                "matches.tsv",
                "unmatched_query.tsv",
                "unmatched_truth.tsv",
                "metrics.tsv",
                "parameters.json",
            ],
        }
        _json_write(staging / "parameters.json", parameters)
        _json_write(staging / "terminal_receipt.json", receipt)
        _json_write(
            staging / "complete.json",
            {
                "schema": COMPLETE_SCHEMA,
                "status": "SUCCESS",
                "diagnostic_status": status,
                "terminal": True,
                "receipt": "terminal_receipt.json",
            },
        )
        os.replace(staging, output_root)
        return receipt
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--query-vcf")
    parser.add_argument("--query-tbi")
    parser.add_argument("--component-receipt")
    parser.add_argument("--component-id")
    parser.add_argument("--query-vcf-role")
    parser.add_argument("--query-tbi-role")
    parser.add_argument("--query-sample", required=True)
    parser.add_argument("--truth-vcf", required=True)
    parser.add_argument("--truth-tbi", required=True)
    parser.add_argument("--truth-bed", required=True)
    parser.add_argument("--truth-sample", required=True)
    parser.add_argument("--minimum-size-bp", type=int, default=MINIMUM_SIZE_BP)
    parser.add_argument("--reciprocal-overlap", type=float, default=RECIPROCAL_OVERLAP)
    parser.add_argument("--output-root", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.minimum_size_bp < 1:
        print("ERROR: --minimum-size-bp must be positive", file=sys.stderr)
        return 2
    if not 0 < args.reciprocal_overlap <= 1:
        print("ERROR: --reciprocal-overlap must be in (0, 1]", file=sys.stderr)
        return 2
    try:
        payload = run_benchmark(args)
    except (
        Hiomr2CnvCopyStateError,
        Hiomr2ComponentStatusError,
        OSError,
        ValueError,
        json.JSONDecodeError,
    ) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
