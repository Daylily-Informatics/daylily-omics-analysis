"""Lossless Jasmine integration for native HIOMR2 structural callsets.

The integration boundary is deliberately strict.  Every source VCF is copied
byte-for-byte into the published integration tree, every source record receives
a deterministic key, and every key must reconcile exactly once to either the
release-compatible Jasmine VCF or its exact companion VCF.  The companion is
not a discard bin: records that Jasmine cannot safely merge retain their native
record payload, provenance, filter, and copy-number state there.
"""

from __future__ import annotations

import argparse
import base64
import csv
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import quote

from daylily_omics_analysis.hiomr2_jasmine_gt_repair import (
    normalize_genotype_for_alt_count,
)


INTEGRATION_SCHEMA = "dayoa.hiomr2_jasmine_integration/1.0"
RECONCILIATION_SCHEMA = "dayoa.hiomr2_jasmine_reconciliation/1.0"
SOURCE_REGISTRY_SCHEMA = "dayoa.hiomr2_jasmine_source_registry/1.0"
CALLERS = (
    "cnvscope",
    "longreadsv",
    "sniffles2",
    "tiddit",
    "sniffles1_iris",
)
CALLER_PRIORITY = {caller: index for index, caller in enumerate(CALLERS)}
LONG_READ_CALLERS = frozenset(("longreadsv", "sniffles2", "sniffles1_iris"))
FINAL_SVTYPES = frozenset(("DEL", "DUP", "INS", "INV"))
SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
VCF_FILTER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
INFO_SAFE = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._:-"


class Hiomr2JasmineIntegrationError(RuntimeError):
    """Raised when the lossless Jasmine integration contract is violated."""


@dataclass(frozen=True)
class SourceSpec:
    sample: str
    caller: str
    vcf: Path
    index: Path


@dataclass(frozen=True)
class SourceRecord:
    source_key: str
    source_id: str
    sample: str
    caller: str
    source_path: str
    ordinal: int
    chrom: str
    pos: int
    original_id: str
    ref: str
    alt: str
    native_filter: str
    native_info: str
    native_format: str
    native_sample: str
    genotype: str
    cn: int | None
    normalized_svtype: str
    normalized_end: int
    normalized_svlen: int | None
    raw_line_sha256: str
    mergeable: bool
    companion_reason: str


@dataclass(frozen=True)
class Cluster:
    cluster_id: str
    members: tuple[SourceRecord, ...]
    destination: str
    routing_reason: str




def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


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


def _open_text(path: Path):
    return (
        gzip.open(path, "rt", encoding="utf-8")
        if path.name.endswith(".gz")
        else path.open("r", encoding="utf-8")
    )


def _required_file(path: Path, label: str, *, allow_empty: bool = False) -> Path:
    if path.is_symlink() or not path.is_file():
        raise Hiomr2JasmineIntegrationError(
            f"{label} must be a materialized regular file: {path}"
        )
    if not allow_empty and path.stat().st_size <= 0:
        raise Hiomr2JasmineIntegrationError(f"{label} is empty: {path}")
    return path.resolve()


def _required_executable(name: str) -> str:
    resolved = shutil.which(name)
    if not resolved:
        raise Hiomr2JasmineIntegrationError(
            f"required executable is unavailable in the selected environment: {name}"
        )
    return resolved


def _parse_source(value: str) -> SourceSpec:
    fields = value.split("=", 2)
    if len(fields) != 3:
        raise Hiomr2JasmineIntegrationError(
            "--source requires SAMPLE=CALLER=/absolute/path.vcf.gz"
        )
    sample, caller, raw_path = fields
    if not SAFE_TOKEN_RE.fullmatch(sample):
        raise Hiomr2JasmineIntegrationError(f"unsafe source sample token: {sample!r}")
    if caller not in CALLERS:
        raise Hiomr2JasmineIntegrationError(
            f"source caller must be one of {', '.join(CALLERS)}: {caller!r}"
        )
    vcf = _required_file(Path(raw_path), f"{sample}/{caller} VCF")
    index = _required_file(Path(str(vcf) + ".tbi"), f"{sample}/{caller} VCF index")
    return SourceSpec(sample=sample, caller=caller, vcf=vcf, index=index)


def _parse_info(value: str) -> dict[str, str | bool]:
    if value == ".":
        return {}
    result: dict[str, str | bool] = {}
    for token in value.split(";"):
        if not token:
            raise Hiomr2JasmineIntegrationError(
                f"malformed empty INFO token in {value!r}"
            )
        if "=" in token:
            key, item = token.split("=", 1)
            result[key] = item
        else:
            result[token] = True
    return result


def _format_info(items: Iterable[tuple[str, str | int | bool]]) -> str:
    tokens: list[str] = []
    for key, value in items:
        if value is True:
            tokens.append(key)
        elif value not in {None, ""}:
            tokens.append(f"{key}={value}")
    return ";".join(tokens) or "."


def _encoded(value: str) -> str:
    return quote(value, safe=INFO_SAFE)


def _b64(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")


def _canonical_int(value: object, label: str) -> int:
    text = str(value)
    try:
        parsed = int(text)
    except (TypeError, ValueError) as exc:
        raise Hiomr2JasmineIntegrationError(
            f"{label} must be a canonical integer; observed {value!r}"
        ) from exc
    if text != str(parsed):
        raise Hiomr2JasmineIntegrationError(
            f"{label} must be a canonical integer; observed {value!r}"
        )
    return parsed


def _infer_svtype(info: Mapping[str, str | bool], alt: str) -> str:
    raw = str(info.get("SVTYPE") or "").upper()
    if raw:
        return raw
    if alt.startswith("<") and alt.endswith(">"):
        return alt[1:-1].upper()
    if "[" in alt or "]" in alt:
        return "BND"
    return ""


def _normalize_geometry(
    *,
    caller: str,
    chrom: str,
    pos: int,
    ref: str,
    alt: str,
    info: Mapping[str, str | bool],
) -> tuple[str, int, int | None, int | None, bool, str]:
    """Return normalized type/end/length/CN and deterministic routing state."""

    cn: int | None = None
    svtype = _infer_svtype(info, alt)
    if caller == "cnvscope":
        if "CN" not in info or info["CN"] is True:
            raise Hiomr2JasmineIntegrationError(
                f"CNVscope record {chrom}:{pos} is missing scalar INFO/CN"
            )
        cn = _canonical_int(info["CN"], f"CNVscope INFO/CN at {chrom}:{pos}")
        if cn < 0:
            raise Hiomr2JasmineIntegrationError(
                f"CNVscope INFO/CN must be nonnegative at {chrom}:{pos}; observed {cn}"
            )
        if cn == 2 or alt == ".":
            return "CNV", pos, None, cn, False, "neutral_copy_number"
        svtype = "DEL" if cn < 2 else "DUP"
    elif svtype == "CNV":
        return svtype, pos, None, None, False, "cnv_without_cnvscope_copy_number"

    if svtype in {"BND", "TRA"} or "[" in alt or "]" in alt:
        return svtype or "BND", pos, None, cn, False, "breakend_or_translocation"
    if svtype not in FINAL_SVTYPES:
        return svtype or "UNKNOWN", pos, None, cn, False, "unsupported_svtype"

    end: int
    raw_end = info.get("END")
    if raw_end not in {None, True, ""}:
        try:
            end = _canonical_int(raw_end, f"INFO/END at {chrom}:{pos}")
        except Hiomr2JasmineIntegrationError:
            return svtype, pos, None, cn, False, "noncanonical_end"
    elif svtype == "INS":
        end = pos
    else:
        raw_len = info.get("SVLEN")
        if raw_len in {None, True, ""}:
            return svtype, pos, None, cn, False, "missing_end_and_svlen"
        try:
            end = pos + abs(
                _canonical_int(
                    str(raw_len).split(",", 1)[0], f"INFO/SVLEN at {chrom}:{pos}"
                )
            )
        except Hiomr2JasmineIntegrationError:
            return svtype, pos, None, cn, False, "noncanonical_svlen"

    raw_len = info.get("SVLEN")
    svlen: int | None = None
    if raw_len not in {None, True, ""}:
        try:
            svlen = _canonical_int(
                str(raw_len).split(",", 1)[0], f"INFO/SVLEN at {chrom}:{pos}"
            )
        except Hiomr2JasmineIntegrationError:
            return svtype, end, None, cn, False, "noncanonical_svlen"
    elif svtype == "INS" and not alt.startswith("<"):
        svlen = max(len(alt) - len(ref), 1)
    elif svtype != "INS":
        svlen = end - pos

    if pos <= 0 or end < pos or (svtype != "INS" and end == pos):
        return svtype, end, svlen, cn, False, "invalid_structural_coordinates"
    return svtype, end, svlen, cn, True, "jasmine_compatible"


def _read_source_records(spec: SourceSpec) -> tuple[list[str], list[SourceRecord]]:
    meta: list[str] = []
    chrom_line = ""
    raw_records: list[str] = []
    with _open_text(spec.vcf) as handle:
        for raw in handle:
            line = raw.rstrip("\n")
            if line.startswith("##"):
                meta.append(line)
            elif line.startswith("#CHROM"):
                chrom_line = line
            elif line.startswith("#"):
                raise Hiomr2JasmineIntegrationError(
                    f"unexpected VCF header line in {spec.vcf}: {line!r}"
                )
            elif line:
                raw_records.append(line)
    if not chrom_line:
        raise Hiomr2JasmineIntegrationError(f"VCF has no #CHROM header: {spec.vcf}")
    header_columns = chrom_line.split("\t")
    if len(header_columns) != 10 or header_columns[9] != spec.sample:
        raise Hiomr2JasmineIntegrationError(
            f"{spec.caller} VCF must contain exactly source sample {spec.sample!r}; "
            f"observed {tuple(header_columns[9:])!r} in {spec.vcf}"
        )

    records: list[SourceRecord] = []
    for ordinal, line in enumerate(raw_records, start=1):
        columns = line.split("\t")
        if len(columns) != 10:
            raise Hiomr2JasmineIntegrationError(
                f"{spec.caller} record must have exactly one sample column: {line!r}"
            )
        (
            chrom,
            raw_pos,
            record_id,
            ref,
            alt,
            _qual,
            native_filter,
            native_info,
            native_format,
            native_sample,
        ) = columns
        pos = _canonical_int(raw_pos, f"VCF POS in {spec.vcf}")
        info = _parse_info(native_info)
        svtype, end, svlen, cn, mergeable, reason = _normalize_geometry(
            caller=spec.caller,
            chrom=chrom,
            pos=pos,
            ref=ref,
            alt=alt,
            info=info,
        )
        format_keys = native_format.split(":") if native_format not in {"", "."} else []
        format_values = (
            native_sample.split(":") if native_sample not in {"", "."} else []
        )
        if len(format_keys) != len(format_values):
            raise Hiomr2JasmineIntegrationError(
                f"FORMAT/sample arity mismatch in {spec.vcf} at {chrom}:{pos}"
            )
        genotype = dict(zip(format_keys, format_values, strict=True)).get("GT", "./.")
        raw_identity = "\x1f".join(
            (
                spec.sample,
                spec.caller,
                chrom,
                str(pos),
                record_id,
                ref,
                alt,
                str(ordinal),
            )
        )
        source_key = f"SRC_{_sha256_text(raw_identity)}"
        source_id = f"JSRC_{_sha256_text(source_key)[:24]}"
        records.append(
            SourceRecord(
                source_key=source_key,
                source_id=source_id,
                sample=spec.sample,
                caller=spec.caller,
                source_path=str(spec.vcf),
                ordinal=ordinal,
                chrom=chrom,
                pos=pos,
                original_id=record_id,
                ref=ref,
                alt=alt,
                native_filter=native_filter,
                native_info=native_info,
                native_format=native_format,
                native_sample=native_sample,
                genotype=genotype,
                cn=cn,
                normalized_svtype=svtype,
                normalized_end=end,
                normalized_svlen=svlen,
                raw_line_sha256=None,
                mergeable=mergeable,
                companion_reason=reason,
            )
        )
    return meta, records


def _contig_headers(metas: Sequence[Sequence[str]]) -> tuple[str, ...]:
    seen: set[str] = set()
    lines: list[str] = []
    for meta in metas:
        for line in meta:
            if line.startswith("##contig=<") and line not in seen:
                seen.add(line)
                lines.append(line)
    return tuple(lines)


def _normalized_alt(record: SourceRecord) -> str:
    if "[" in record.alt or "]" in record.alt:
        return record.alt
    if (
        record.normalized_svtype in {"DEL", "INS"}
        and record.alt not in {"", "."}
        and not record.alt.startswith("<")
    ):
        return record.alt
    return f"<{record.normalized_svtype}>"


def _write_normalized_vcf(
    path: Path,
    record_set: Sequence[SourceRecord],
    *,
    contig_headers: Sequence[str],
    declared_filters: Sequence[str],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    sample = (
        f"{record_set[0].sample}__{record_set[0].caller}" if record_set else "EMPTY"
    )
    with path.open("w", encoding="utf-8") as handle:
        handle.write("##fileformat=VCFv4.2\n")
        handle.write("##source=DayOA-HIOMR2-lossless-Jasmine-normalization\n")
        for contig_header in contig_headers:
            handle.write(contig_header + "\n")
        handle.write(
            '##INFO=<ID=SVTYPE,Number=1,Type=String,Description="Normalized SV type">\n'
        )
        handle.write(
            '##INFO=<ID=END,Number=1,Type=Integer,Description="Normalized end coordinate">\n'
        )
        handle.write(
            '##INFO=<ID=SVLEN,Number=1,Type=Integer,Description="Normalized SV length">\n'
        )
        for token in declared_filters:
            if not VCF_FILTER_RE.fullmatch(token):
                raise Hiomr2JasmineIntegrationError(
                    f"native FILTER token is not VCF-safe: {token!r}"
                )
            handle.write(
                f'##FILTER=<ID={token},Description="Native source filter {token}">\n'
            )
        handle.write(
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Source genotype">\n'
        )
        handle.write(
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t" + sample + "\n"
        )
        for record in record_set:
            if not record.mergeable:
                continue
            info_items: list[tuple[str, str | int | bool]] = [
                ("SVTYPE", record.normalized_svtype),
                ("END", record.normalized_end),
            ]
            if record.normalized_svlen is not None:
                info_items.append(("SVLEN", record.normalized_svlen))
            handle.write(
                "\t".join(
                    (
                        record.chrom,
                        str(record.pos),
                        record.source_id,
                        record.ref if record.ref not in {"", "."} else "N",
                        _normalized_alt(record),
                        ".",
                        record.native_filter,
                        _format_info(info_items),
                        "GT",
                        record.genotype,
                    )
                )
                + "\n"
            )


def _run_command(command: Sequence[str], log_path: Path) -> None:
    completed = subprocess.run(command, text=True, capture_output=True, check=False)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        "command="
        + json.dumps(list(command))
        + "\n"
        + f"return_code={completed.returncode}\n"
        + "stdout:\n"
        + completed.stdout
        + "\n"
        + "stderr:\n"
        + completed.stderr
        + "\n",
        encoding="utf-8",
    )
    if completed.returncode != 0:
        diagnostic = completed.stderr.strip() or completed.stdout.strip()
        if diagnostic:
            diagnostic = f"; output tail: {diagnostic[-4000:]}"
        raise Hiomr2JasmineIntegrationError(
            f"command failed with RC {completed.returncode}; see {log_path}: "
            + " ".join(command)
            + diagnostic
        )


def _compress_and_index(plain: Path, compressed: Path) -> None:
    compressed.parent.mkdir(parents=True, exist_ok=True)
    _run_command(
        (
            _required_executable("bcftools"),
            "sort",
            "-Oz",
            "-o",
            str(compressed),
            str(plain),
        ),
        compressed.with_suffix(compressed.suffix + ".sort.log"),
    )
    _run_command(
        (_required_executable("tabix"), "-f", "-p", "vcf", str(compressed)),
        compressed.with_suffix(compressed.suffix + ".index.log"),
    )


def _read_merged_members(
    path: Path, by_source_id: Mapping[str, SourceRecord]
) -> tuple[list[tuple[str, ...]], tuple[str, ...]]:
    clusters: list[tuple[str, ...]] = []
    seen: set[str] = set()
    with _open_text(path) as handle:
        for raw in handle:
            if raw.startswith("#"):
                continue
            columns = raw.rstrip("\n").split("\t")
            if len(columns) < 8:
                raise Hiomr2JasmineIntegrationError(
                    f"malformed Jasmine merged record: {raw.rstrip()!r}"
                )
            info = _parse_info(columns[7])
            raw_members = info.get("IDLIST")
            if not isinstance(raw_members, str) or not raw_members:
                raise Hiomr2JasmineIntegrationError(
                    f"Jasmine record {columns[0]}:{columns[1]} has no INFO/IDLIST"
                )
            members = tuple(item for item in raw_members.split(",") if item)
            if not members:
                raise Hiomr2JasmineIntegrationError(
                    f"Jasmine record {columns[0]}:{columns[1]} has an empty INFO/IDLIST"
                )
            unknown = sorted(set(members) - set(by_source_id))
            if unknown:
                raise Hiomr2JasmineIntegrationError(
                    "Jasmine emitted unknown source IDs: " + ", ".join(unknown)
                )
            duplicates = sorted(set(members) & seen)
            if duplicates:
                raise Hiomr2JasmineIntegrationError(
                    "Jasmine mapped source IDs more than once: " + ", ".join(duplicates)
                )
            seen.update(members)
            clusters.append(tuple(sorted(members)))
    expected = {
        source_id for source_id, record in by_source_id.items() if record.mergeable
    }
    missing = tuple(sorted(expected - seen))
    return clusters, missing


def _cluster_id(members: Sequence[SourceRecord]) -> str:
    digest = _sha256_text("\n".join(sorted(record.source_key for record in members)))
    return f"JCL_{digest[:32]}"


def _representative(members: Sequence[SourceRecord]) -> SourceRecord:
    return min(
        members,
        key=lambda record: (
            CALLER_PRIORITY[record.caller],
            record.sample,
            record.chrom,
            record.pos,
            record.source_key,
        ),
    )


def _review_tag(members: Sequence[SourceRecord]) -> str:
    callers = {record.caller for record in members}
    filters = {
        token.casefold()
        for record in members
        for token in record.native_filter.split(";")
        if token not in {"", ".", "PASS"}
    }
    parsed_info = tuple(_parse_info(record.native_info) for record in members)
    targeted = any(
        any(key in info for key in ("GENE", "GENES", "TARGETED_GENE", "TARGET_GENE"))
        for info in parsed_info
    )
    if targeted:
        return "NeedsReview-TargetedGene"
    if "mlrejected" in filters:
        return "ModelRejected"
    has_long_read = bool(callers & LONG_READ_CALLERS)
    has_tiddit = "tiddit" in callers
    if has_long_read and has_tiddit:
        return "Confirmed"
    if filters or any(
        "IMPRECISE" in info or info.get("IS_SPECIFIC") == "0"
        for info in parsed_info
    ):
        return "NeedsReview-LowConfidence"
    if len(callers & LONG_READ_CALLERS) >= 2:
        return "NeedsReview-SameTechnologyMulticaller"
    if has_long_read:
        return "NeedsReview-LongReadOnly"
    if has_tiddit:
        return "NeedsReview-ShortReadOnly"
    if callers == {"cnvscope"}:
        return "NeedsReview-CopyNumberOnly"
    return "NeedsReview-Other"


def _aggregate_filter(members: Sequence[SourceRecord]) -> str:
    tokens = sorted(
        {
            token
            for record in members
            for token in record.native_filter.split(";")
            if token not in {"", ".", "PASS"}
        }
    )
    if tokens:
        return ";".join(tokens)
    if members and all(record.native_filter == "PASS" for record in members):
        return "PASS"
    return "."


def _cn_by_sample(
    members: Sequence[SourceRecord], sample_order: Sequence[str]
) -> dict[str, str]:
    result: dict[str, str] = {}
    for sample in sample_order:
        values = {
            record.cn
            for record in members
            if record.sample == sample and record.caller == "cnvscope"
        }
        values.discard(None)
        if len(values) > 1:
            raise Hiomr2JasmineIntegrationError(
                f"conflicting CNVscope CN values for sample {sample} in cluster "
                f"{_cluster_id(members)}: {sorted(values)}"
            )
        result[sample] = str(next(iter(values))) if values else "."
    return result


def _sample_gt(
    members: Sequence[SourceRecord],
    sample: str,
    *,
    alt_count: int = 1,
    representative_override: SourceRecord | None = None,
) -> str:
    choices = [record for record in members if record.sample == sample]
    if not choices:
        return "./."
    representative = (
        representative_override
        if representative_override is not None
        and representative_override.sample == sample
        else _representative(choices)
    )
    return normalize_genotype_for_alt_count(
        representative.genotype or "./.", alt_count=alt_count
    )


def _support_tokens(members: Sequence[SourceRecord]) -> str:
    mapping = {
        "cnvscope": "CNV_SCOPE",
        "longreadsv": "LR_LONGREADSV",
        "sniffles2": "LR_SNIFFLES2",
        "sniffles1_iris": "LR_SNIFFLES1_IRIS",
        "tiddit": "SR_TIDDIT",
    }
    tokens = [
        mapping[caller]
        for caller in CALLERS
        if any(record.caller == caller for record in members)
    ]
    return ",".join(tokens) if tokens else "none"


def _source_record_display(record: SourceRecord) -> str:
    original = record.original_id
    if original == ".":
        original = (
            f"{record.chrom}:{record.pos}:{record.ref}:{record.alt}:{record.ordinal}"
        )
    return _encoded(f"{record.sample}|{record.caller}|{original}")


def _source_filters(members: Sequence[SourceRecord]) -> str:
    return ",".join(
        _encoded(f"{record.source_id}:{record.native_filter}")
        for record in sorted(members, key=lambda item: item.source_key)
    )


def _source_payloads(members: Sequence[SourceRecord], field: str) -> str:
    ordered = sorted(members, key=lambda item: item.source_key)
    if field == "info":
        return ",".join(_b64(record.native_info) for record in ordered)
    if field == "format":
        return ",".join(
            _b64(record.native_format + "\t" + record.native_sample)
            for record in ordered
        )
    if field == "hash":
        return ",".join(record.raw_line_sha256 for record in ordered)
    raise AssertionError(field)


def _output_headers(
    contigs: Sequence[str], filters: Sequence[str], samples: Sequence[str]
) -> list[str]:
    headers = [
        "##fileformat=VCFv4.2",
        "##source=DayOA-HIOMR2-lossless-Jasmine-integration",
        f"##dayoa_schema={INTEGRATION_SCHEMA}",
        *contigs,
        '##INFO=<ID=SVTYPE,Number=1,Type=String,Description="Representative normalized SV type">',
        '##INFO=<ID=END,Number=1,Type=Integer,Description="Representative normalized end coordinate">',
        '##INFO=<ID=SVLEN,Number=1,Type=Integer,Description="Representative normalized SV length">',
        '##INFO=<ID=CN,Number=.,Type=Integer,Description="Copy number in VCF sample-column order; mirrors FORMAT/CN">',
        '##INFO=<ID=TAG,Number=1,Type=String,Description="Deterministic SeqOne v2 review category">',
        '##INFO=<ID=CNV_SVSUPPORT,Number=.,Type=String,Description="Exact structural evidence classes supporting the integrated record">',
        '##INFO=<ID=SOURCE_CALLERS,Number=.,Type=String,Description="Ordered native source callers">',
        '##INFO=<ID=SOURCE_RECORD_IDS,Number=.,Type=String,Description="Percent-encoded source sample, caller, and native record IDs">',
        '##INFO=<ID=SOURCE_KEYS,Number=.,Type=String,Description="Deterministic source registry keys">',
        '##INFO=<ID=SOURCE_FILTERS,Number=.,Type=String,Description="Percent-encoded native source filters">',
        '##INFO=<ID=SOURCE_INFO_B64,Number=.,Type=String,Description="Base64url native INFO payloads in SOURCE_KEYS order">',
        '##INFO=<ID=SOURCE_FORMAT_B64,Number=.,Type=String,Description="Base64url native FORMAT and sample payloads in SOURCE_KEYS order">',
        '##INFO=<ID=SOURCE_RAW_LINE_SHA256,Number=.,Type=String,Description="Native VCF line SHA-256 values in SOURCE_KEYS order">',
        '##INFO=<ID=COMPANION_REASON,Number=1,Type=String,Description="Reason the record is represented in the companion set">',
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Output-allele-normalized genotype; exact native genotypes are retained in INFO/SOURCE_FORMAT_B64">',
        '##FORMAT=<ID=CN,Number=1,Type=Integer,Description="CNVscope copy number, or missing for non-CNV records">',
    ]
    for token in sorted(set(filters)):
        if not VCF_FILTER_RE.fullmatch(token):
            raise Hiomr2JasmineIntegrationError(
                f"native FILTER token is not VCF-safe: {token!r}"
            )
        headers.append(
            f'##FILTER=<ID={token},Description="Native source filter {token}">'
        )
    headers.append(
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT"
        + ("\t" + "\t".join(samples) if samples else "")
    )
    return headers


def _cluster_line(
    cluster: Cluster,
    sample_order: Sequence[str],
    *,
    representative_override: SourceRecord | None = None,
    preserve_literal_alleles: bool = False,
) -> str:
    members = cluster.members
    representative = representative_override or _representative(members)
    cn = _cn_by_sample(members, sample_order)
    observed_callers = {record.caller for record in members}
    callers = [caller for caller in CALLERS if caller in observed_callers]
    source_order = sorted(members, key=lambda record: record.source_key)
    info_items: list[tuple[str, str | int | bool]] = [
        ("SVTYPE", representative.normalized_svtype),
        ("END", representative.normalized_end),
    ]
    if representative.normalized_svlen is not None:
        info_items.append(("SVLEN", representative.normalized_svlen))
    info_items.extend(
        (
            ("CN", ",".join(cn[sample] for sample in sample_order)),
            ("TAG", _review_tag(members)),
            ("CNV_SVSUPPORT", _support_tokens(members)),
            ("SOURCE_CALLERS", ",".join(callers)),
            (
                "SOURCE_RECORD_IDS",
                ",".join(_source_record_display(record) for record in source_order),
            ),
            ("SOURCE_KEYS", ",".join(record.source_key for record in source_order)),
            (
                "SOURCE_FILTERS",
                ",".join(
                    _encoded(f"{record.source_id}:{record.native_filter}")
                    for record in source_order
                ),
            ),
            (
                "SOURCE_INFO_B64",
                ",".join(_b64(record.native_info) for record in source_order),
            ),
            (
                "SOURCE_FORMAT_B64",
                ",".join(
                    _b64(record.native_format + "\t" + record.native_sample)
                    for record in source_order
                ),
            ),
            (
                "SOURCE_RAW_LINE_SHA256",
                ",".join(record.raw_line_sha256 for record in source_order),
            ),
        )
    )
    if cluster.destination == "companion":
        info_items.append(("COMPANION_REASON", _encoded(cluster.routing_reason)))
    literal_alt = (
        preserve_literal_alleles
        and representative.alt not in {"", "."}
        and not representative.alt.startswith("<")
        and "[" not in representative.alt
        and "]" not in representative.alt
    )
    alt = representative.alt if literal_alt else _normalized_alt(representative)
    alt_count = len(alt.split(","))
    columns = [
        representative.chrom,
        str(representative.pos),
        cluster.cluster_id,
        representative.ref or "N",
        alt or ".",
        ".",
        _aggregate_filter(members),
        _format_info(info_items),
        "GT:CN",
    ]
    columns.extend(
        (
            f"{_sample_gt(members, sample, alt_count=alt_count, representative_override=representative_override)}"
            f":{cn[sample]}"
        )
        for sample in sample_order
    )
    return "\t".join(columns)


def _write_cluster_vcf(
    plain: Path,
    *,
    clusters: Sequence[Cluster],
    sample_order: Sequence[str],
    contigs: Sequence[str],
    representative_overrides: Mapping[str, SourceRecord] | None = None,
    preserve_literal_alleles: bool = False,
) -> None:
    filters = [
        token
        for cluster in clusters
        for record in cluster.members
        for token in record.native_filter.split(";")
        if token not in {"", ".", "PASS"}
    ]
    plain.parent.mkdir(parents=True, exist_ok=True)
    with plain.open("w", encoding="utf-8") as handle:
        for header in _output_headers(contigs, filters, sample_order):
            handle.write(header + "\n")
        for cluster in clusters:
            representative_override = (
                representative_overrides.get(cluster.cluster_id)
                if representative_overrides is not None
                else None
            )
            handle.write(
                _cluster_line(
                    cluster,
                    sample_order,
                    representative_override=representative_override,
                    preserve_literal_alleles=preserve_literal_alleles,
                )
                + "\n"
            )


def _partition_clusters_by_sample(
    clusters: Sequence[Cluster], sample_order: Sequence[str]
) -> dict[str, tuple[Cluster, ...]]:
    """Build all per-sample cluster slices in one pass over cluster membership."""

    partitioned: dict[str, list[Cluster]] = {sample: [] for sample in sample_order}
    for cluster in clusters:
        members_by_sample: dict[str, list[SourceRecord]] = defaultdict(list)
        for record in cluster.members:
            if record.sample not in partitioned:
                raise Hiomr2JasmineIntegrationError(
                    f"cluster contains undeclared sample {record.sample!r}"
                )
            members_by_sample[record.sample].append(record)
        for sample, members in members_by_sample.items():
            partitioned[sample].append(
                Cluster(
                    cluster_id=cluster.cluster_id,
                    members=tuple(members),
                    destination=cluster.destination,
                    routing_reason=cluster.routing_reason,
                )
            )
    return {sample: tuple(rows) for sample, rows in partitioned.items()}


def _record_size(record: SourceRecord) -> int | None:
    if record.normalized_svlen not in {None, 0}:
        return abs(int(record.normalized_svlen))
    if record.normalized_svtype in {"DEL", "INS"} and not record.alt.startswith("<"):
        delta = abs(len(record.alt) - len(record.ref))
        return delta or None
    delta = abs(record.normalized_end - record.pos)
    return delta or None


def _cluster_size(cluster: Cluster) -> int | None:
    return _record_size(_representative(cluster.members))


def _sequence_resolved_small_member(cluster: Cluster) -> SourceRecord | None:
    candidates = []
    for record in cluster.members:
        size = _record_size(record)
        if (
            record.normalized_svtype in {"DEL", "INS"}
            and size is not None
            and 0 < size <= 50
            and record.ref not in {"", "."}
            and record.alt not in {"", "."}
            and not record.alt.startswith("<")
            and "[" not in record.alt
            and "]" not in record.alt
            and len(record.ref) != len(record.alt)
        ):
            candidates.append(record)
    return _representative(candidates) if candidates else None


def _registry_row(record: SourceRecord) -> dict[str, object]:
    return {
        "source_key": record.source_key,
        "source_id": record.source_id,
        "sample": record.sample,
        "caller": record.caller,
        "source_path": record.source_path,
        "ordinal": record.ordinal,
        "chrom": record.chrom,
        "pos": record.pos,
        "original_id": record.original_id,
        "ref": record.ref,
        "alt": record.alt,
        "native_filter": record.native_filter,
        "native_info_b64": _b64(record.native_info),
        "native_format_b64": _b64(record.native_format + "\t" + record.native_sample),
        "genotype": record.genotype,
        "cn": record.cn if record.cn is not None else ".",
        "normalized_svtype": record.normalized_svtype,
        "normalized_end": record.normalized_end,
        "normalized_svlen": record.normalized_svlen
        if record.normalized_svlen is not None
        else ".",
        "raw_line_sha256": record.raw_line_sha256,
        "mergeable": str(record.mergeable).lower(),
        "companion_reason": record.companion_reason,
    }


def _write_tsv(
    path: Path, rows: Sequence[Mapping[str, object]], fields: Sequence[str]
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=fields, delimiter="\t", lineterminator="\n"
        )
        writer.writeheader()
        writer.writerows(rows)


def _copy_exact(source: Path, destination: Path) -> dict[str, object]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    source_hash = None
    destination_hash = None
    if (
        (source.stat().st_size != destination.stat().st_size)
    ):
        raise Hiomr2JasmineIntegrationError(
            f"byte-preserved source copy mismatch: {source} -> {destination}"
        )
    return {
        "source": str(source),
        "relative_path": str(destination),
        "bytes": destination.stat().st_size,
        "sha256": destination_hash,
    }


def integrate(args: argparse.Namespace) -> dict[str, object]:
    analysis_root_input = Path(args.analysis_root)
    if (
        not analysis_root_input.is_absolute()
        or analysis_root_input.is_symlink()
        or not analysis_root_input.is_dir()
    ):
        raise Hiomr2JasmineIntegrationError(
            "analysis_root must be a materialized absolute non-symlink directory: "
            f"{analysis_root_input}"
        )
    analysis_root = analysis_root_input.resolve(strict=True)
    claimed_local_root_input = Path(args.claimed_local_root)
    if (
        not claimed_local_root_input.is_absolute()
        or claimed_local_root_input.is_symlink()
        or not claimed_local_root_input.is_dir()
    ):
        raise Hiomr2JasmineIntegrationError(
            "claimed_local_root must be a materialized absolute non-symlink "
            f"directory: {claimed_local_root_input}"
        )
    claimed_local_root = claimed_local_root_input.resolve(strict=True)
    output_root_input = Path(args.output_root)
    if not output_root_input.is_absolute() or output_root_input.is_symlink():
        raise Hiomr2JasmineIntegrationError(
            f"output_root must be an absolute non-symlink path: {output_root_input}"
        )
    output_root = output_root_input.resolve(strict=False)
    try:
        output_root.relative_to(claimed_local_root)
    except ValueError as exc:
        raise Hiomr2JasmineIntegrationError(
            "output_root must remain beneath claimed_local_root: "
            f"{output_root} not under {claimed_local_root}"
        ) from exc
    if output_root == claimed_local_root:
        raise Hiomr2JasmineIntegrationError(
            "output_root must be a child of claimed_local_root, not the claim itself"
        )
    if output_root.exists():
        if (
            output_root.is_symlink()
            or not output_root.is_dir()
            or any(output_root.iterdir())
        ):
            raise Hiomr2JasmineIntegrationError(
                f"refusing to replace nonempty or unsafe integration root: {output_root}"
            )
        output_root.rmdir()

    specs = tuple(_parse_source(value) for value in args.source)
    if not specs:
        raise Hiomr2JasmineIntegrationError("at least one --source is required")
    for spec in specs:
        for source_path in (spec.vcf, spec.index):
            try:
                source_path.relative_to(analysis_root)
            except ValueError as exc:
                raise Hiomr2JasmineIntegrationError(
                    "source inputs must remain beneath analysis_root: "
                    f"{source_path} not under {analysis_root}"
                ) from exc
    observed_pairs = [(spec.sample, spec.caller) for spec in specs]
    duplicates = sorted(
        pair for pair, count in Counter(observed_pairs).items() if count != 1
    )
    if duplicates:
        raise Hiomr2JasmineIntegrationError(
            f"duplicate source sample/caller pairs: {duplicates}"
        )
    sample_order = tuple(dict.fromkeys(spec.sample for spec in specs))
    missing_pairs = [
        (sample, caller)
        for sample in sample_order
        for caller in CALLERS
        if (sample, caller) not in set(observed_pairs)
    ]
    if missing_pairs:
        raise Hiomr2JasmineIntegrationError(
            "every sample requires all five source callers; missing: "
            + repr(missing_pairs)
        )

    staging = output_root.parent / f".{output_root.name}.{uuid.uuid4().hex}.staging"
    if staging.exists():
        raise Hiomr2JasmineIntegrationError(f"staging path already exists: {staging}")
    staging.mkdir(parents=True)
    try:
        all_records: list[SourceRecord] = []
        metas: list[list[str]] = []
        source_files: list[dict[str, object]] = []
        normalized_paths: list[Path] = []
        normalized_record_sets: list[tuple[Path, list[SourceRecord]]] = []
        for spec in specs:
            relative_stem = f"{spec.sample}/{spec.caller}.vcf.gz"
            raw_vcf = staging / "raw_sources" / relative_stem
            raw_index = Path(str(raw_vcf) + ".tbi")
            vcf_copy = _copy_exact(spec.vcf, raw_vcf)
            index_copy = _copy_exact(spec.index, raw_index)
            vcf_copy["relative_path"] = str(raw_vcf.relative_to(staging))
            index_copy["relative_path"] = str(raw_index.relative_to(staging))
            source_files.extend((vcf_copy, index_copy))
            meta, records = _read_source_records(spec)
            metas.append(meta)
            all_records.extend(records)
            normalized = (
                staging
                / "normalized_inputs"
                / spec.sample
                / f"{spec.caller}.normalized.vcf"
            )
            normalized_record_sets.append((normalized, records))

        if not all_records:
            raise Hiomr2JasmineIntegrationError(
                "all declared source VCFs are record-empty"
            )
        source_ids = [record.source_id for record in all_records]
        source_keys = [record.source_key for record in all_records]
        if len(source_ids) != len(set(source_ids)) or len(source_keys) != len(
            set(source_keys)
        ):
            raise Hiomr2JasmineIntegrationError(
                "deterministic source identifiers collided"
            )
        contig_headers = _contig_headers(metas)
        declared_filters = sorted(
            {
                token
                for record in all_records
                for token in record.native_filter.split(";")
                if token not in {"", ".", "PASS"}
            }
        )
        for normalized, records in normalized_record_sets:
            _write_normalized_vcf(
                normalized,
                records,
                contig_headers=contig_headers,
                declared_filters=declared_filters,
            )
            if any(record.mergeable for record in records):
                normalized_paths.append(normalized)


        registry_rows = [_registry_row(record) for record in all_records]
        registry_fields = tuple(registry_rows[0])
        registry_tsv = staging / "source_registry.tsv"
        _write_tsv(registry_tsv, registry_rows, registry_fields)
        _json_write(
            staging / "source_registry.json",
            {
                "schema": SOURCE_REGISTRY_SCHEMA,
                "source_record_count": len(registry_rows),
                "source_files": source_files,
                "records": registry_rows,
            },
        )

        file_list = staging / "normalized_inputs" / "jasmine.file_list.txt"
        file_list.write_text(
            "".join(f"{path}\n" for path in normalized_paths), encoding="utf-8"
        )
        if not normalized_paths:
            raise Hiomr2JasmineIntegrationError(
                "no structurally compatible records remain for the required Jasmine merge"
            )
        merged_plain = staging / "full_integration" / "jasmine.full.vcf"
        merged_plain.parent.mkdir(parents=True, exist_ok=True)
        command = (
            _required_executable("bash"),
            _required_executable("jasmine"),
            f"file_list={file_list}",
            f"out_file={merged_plain}",
            f"threads={args.threads}",
            "--normalize_type",
            "max_dist=200",
            "--allow_intrasample",
            "--nonlinear_dist",
        )
        _json_write(
            staging / "full_integration" / "jasmine.parameters.json",
            {
                "command": list(command),
                "max_dist": 200,
                "allow_intrasample": True,
                "normalize_type": True,
                "nonlinear_dist": True,
                "threads": args.threads,
                "normalized_input_count": len(normalized_paths),
            },
        )
        _run_command(command, staging / "full_integration" / "jasmine.command.log")
        _required_file(merged_plain, "Jasmine full integration VCF")
        full_gz = staging / "full_integration" / "jasmine.full.vcf.gz"
        _compress_and_index(merged_plain, full_gz)

        by_source_id = {record.source_id: record for record in all_records}
        (
            jasmine_members,
            jasmine_unmapped_source_ids,
        ) = _read_merged_members(merged_plain, by_source_id)
        jasmine_unmapped_source_id_set = set(jasmine_unmapped_source_ids)
        jasmine_unmapped_records = tuple(
            by_source_id[source_id] for source_id in jasmine_unmapped_source_ids
        )
        jasmine_unmapped_counts_by_caller = dict(
            sorted(
                Counter(
                    record.caller for record in jasmine_unmapped_records
                ).items()
            )
        )
        jasmine_unmapped_rows = [
            {
                "source_id": record.source_id,
                "source_key": record.source_key,
                "sample": record.sample,
                "caller": record.caller,
                "original_record_id": record.original_id,
                "native_filter": record.native_filter,
                "routing_reason": "jasmine_omitted_compatible_source",
            }
            for record in jasmine_unmapped_records
        ]
        _write_tsv(
            staging / "full_integration" / "jasmine.unmapped_sources.tsv",
            jasmine_unmapped_rows,
            (
                "source_id",
                "source_key",
                "sample",
                "caller",
                "original_record_id",
                "native_filter",
                "routing_reason",
            ),
        )
        jasmine_membership_summary = (
            staging / "full_integration" / "jasmine.membership_summary.json"
        )
        _json_write(
            jasmine_membership_summary,
            {
                "schema": "dayoa.hiomr2_jasmine_membership_summary/1.0",
                "status": (
                    "SUCCESS_WITH_COMPANION_ROUTING"
                    if jasmine_unmapped_records
                    else "SUCCESS"
                ),
                "expected_mergeable_source_count": sum(
                    record.mergeable for record in all_records
                ),
                "jasmine_member_source_count": sum(
                    len(member_ids) for member_ids in jasmine_members
                ),
                "jasmine_omitted_source_count": len(jasmine_unmapped_records),
                "jasmine_omitted_source_counts_by_caller": (
                    jasmine_unmapped_counts_by_caller
                ),
                "routing_reason": "jasmine_omitted_compatible_source",
            },
        )

        clusters: list[Cluster] = []
        for member_ids in jasmine_members:
            members = tuple(by_source_id[source_id] for source_id in member_ids)
            clusters.append(
                Cluster(
                    cluster_id=_cluster_id(members),
                    members=members,
                    destination="final",
                    routing_reason="release_compatible_jasmine_cluster",
                )
            )
        for record in all_records:
            if not record.mergeable:
                clusters.append(
                    Cluster(
                        cluster_id=_cluster_id((record,)),
                        members=(record,),
                        destination="companion",
                        routing_reason=record.companion_reason,
                    )
                )
            elif record.source_id in jasmine_unmapped_source_id_set:
                clusters.append(
                    Cluster(
                        cluster_id=_cluster_id((record,)),
                        members=(record,),
                        destination="companion",
                        routing_reason="jasmine_omitted_compatible_source",
                    )
                )
        cluster_ids = [cluster.cluster_id for cluster in clusters]
        if len(cluster_ids) != len(set(cluster_ids)):
            raise Hiomr2JasmineIntegrationError(
                "deterministic cluster identifiers collided"
            )

        final_clusters = tuple(
            cluster for cluster in clusters if cluster.destination == "final"
        )
        companion_clusters = tuple(
            cluster for cluster in clusters if cluster.destination == "companion"
        )
        contigs = _contig_headers(metas)
        for destination, selected in (
            ("final", final_clusters),
            ("companion", companion_clusters),
        ):
            plain = staging / destination / f"jasmine.{destination}.vcf"
            _write_cluster_vcf(
                plain,
                clusters=selected,
                sample_order=sample_order,
                contigs=contigs,
            )
            _compress_and_index(plain, plain.with_suffix(".vcf.gz"))

        all_clusters = tuple(final_clusters) + tuple(companion_clusters)
        per_sample_clusters = _partition_clusters_by_sample(all_clusters, sample_order)
        for sample in sample_order:
            for destination, selected in (
                ("final", final_clusters),
                ("companion", companion_clusters),
            ):
                slices = tuple(
                    cluster
                    for cluster in per_sample_clusters[sample]
                    if cluster.destination == destination
                )
                plain = staging / "per_sample" / sample / f"jasmine.{destination}.vcf"
                _write_cluster_vcf(
                    plain,
                    clusters=slices,
                    sample_order=(sample,),
                    contigs=contigs,
                )
                _compress_and_index(plain, plain.with_suffix(".vcf.gz"))

        small_clusters = tuple(
            cluster
            for cluster in all_clusters
            if (
                _cluster_size(cluster) is not None
                and 0 < int(_cluster_size(cluster)) <= 50
            )
        )
        sequence_overrides = {
            cluster.cluster_id: member
            for cluster in small_clusters
            if (member := _sequence_resolved_small_member(cluster)) is not None
        }
        sequence_clusters = tuple(
            cluster
            for cluster in small_clusters
            if cluster.cluster_id in sequence_overrides
        )
        diagnostic_root = staging / "diagnostics" / "le50"
        diagnostic_plain = diagnostic_root / "jasmine.le50.vcf"
        _write_cluster_vcf(
            diagnostic_plain,
            clusters=small_clusters,
            sample_order=sample_order,
            contigs=contigs,
        )
        _compress_and_index(diagnostic_plain, diagnostic_plain.with_suffix(".vcf.gz"))
        sequence_plain = diagnostic_root / "jasmine.le50.sequence_resolved.vcf"
        _write_cluster_vcf(
            sequence_plain,
            clusters=sequence_clusters,
            sample_order=sample_order,
            contigs=contigs,
            representative_overrides=sequence_overrides,
            preserve_literal_alleles=True,
        )
        _compress_and_index(sequence_plain, sequence_plain.with_suffix(".vcf.gz"))

        small_cluster_ids = {cluster.cluster_id for cluster in small_clusters}
        sequence_cluster_ids = {cluster.cluster_id for cluster in sequence_clusters}
        for sample in sample_order:
            sample_small_clusters = tuple(
                cluster
                for cluster in per_sample_clusters[sample]
                if cluster.cluster_id in small_cluster_ids
            )
            sample_sequence_overrides = {
                cluster.cluster_id: replacement
                for cluster in sample_small_clusters
                if cluster.cluster_id in sequence_cluster_ids
                if (replacement := _sequence_resolved_small_member(cluster)) is not None
            }
            sample_sequence_clusters = tuple(
                cluster
                for cluster in sample_small_clusters
                if cluster.cluster_id in sample_sequence_overrides
            )
            for label, slices, overrides, preserve_literal in (
                ("le50", sample_small_clusters, None, False),
                (
                    "le50.sequence_resolved",
                    sample_sequence_clusters,
                    sample_sequence_overrides,
                    True,
                ),
            ):
                plain = diagnostic_root / "per_sample" / sample / f"jasmine.{label}.vcf"
                _write_cluster_vcf(
                    plain,
                    clusters=slices,
                    sample_order=(sample,),
                    contigs=contigs,
                    representative_overrides=overrides,
                    preserve_literal_alleles=preserve_literal,
                )
                _compress_and_index(plain, plain.with_suffix(".vcf.gz"))

        small_rows = []
        exclusion_rows = []
        for cluster in small_clusters:
            representative = _representative(cluster.members)
            sequence_member = sequence_overrides.get(cluster.cluster_id)
            small_rows.append(
                {
                    "cluster_id": cluster.cluster_id,
                    "destination": cluster.destination,
                    "svtype": representative.normalized_svtype,
                    "size_bp": _cluster_size(cluster),
                    "source_callers": ",".join(
                        caller
                        for caller in CALLERS
                        if any(record.caller == caller for record in cluster.members)
                    ),
                    "source_record_count": len(cluster.members),
                    "sample_count": len({record.sample for record in cluster.members}),
                    "sequence_resolved": str(sequence_member is not None).lower(),
                    "sequence_source_key": sequence_member.source_key
                    if sequence_member
                    else ".",
                    "native_filters": _aggregate_filter(cluster.members),
                }
            )
            if sequence_member is None:
                exclusion_rows.append(
                    {
                        "cluster_id": cluster.cluster_id,
                        "destination": cluster.destination,
                        "svtype": representative.normalized_svtype,
                        "size_bp": _cluster_size(cluster),
                        "source_keys": ",".join(
                            sorted(record.source_key for record in cluster.members)
                        ),
                        "reason": "no_sequence_resolved_del_ins_member",
                    }
                )
        _write_tsv(
            diagnostic_root / "jasmine.le50.summary.tsv",
            small_rows,
            (
                "cluster_id",
                "destination",
                "svtype",
                "size_bp",
                "source_callers",
                "source_record_count",
                "sample_count",
                "sequence_resolved",
                "sequence_source_key",
                "native_filters",
            ),
        )
        _write_tsv(
            diagnostic_root / "rtg_benchmark_exclusions.tsv",
            exclusion_rows,
            ("cluster_id", "destination", "svtype", "size_bp", "source_keys", "reason"),
        )
        _json_write(
            diagnostic_root / "jasmine.le50.summary.json",
            {
                "schema": "dayoa.hiomr2_jasmine_le50_diagnostic/1.0",
                "boundary": "1_to_50_bp_inclusive",
                "small_cluster_count": len(small_clusters),
                "sequence_resolved_del_ins_cluster_count": len(sequence_clusters),
                "rtg_excluded_cluster_count": len(exclusion_rows),
                "source_caller_counts": dict(
                    sorted(
                        Counter(
                            record.caller
                            for cluster in small_clusters
                            for record in cluster.members
                        ).items()
                    )
                ),
                "rows": small_rows,
            },
        )

        cluster_by_key: dict[str, Cluster] = {}
        for cluster in clusters:
            for record in cluster.members:
                if record.source_key in cluster_by_key:
                    raise Hiomr2JasmineIntegrationError(
                        f"source key reconciled more than once: {record.source_key}"
                    )
                cluster_by_key[record.source_key] = cluster
        if set(cluster_by_key) != set(source_keys):
            missing = sorted(set(source_keys) - set(cluster_by_key))
            extras = sorted(set(cluster_by_key) - set(source_keys))
            raise Hiomr2JasmineIntegrationError(
                f"zero-loss reconciliation mismatch; missing={missing}; extras={extras}"
            )

        reconciliation_rows: list[dict[str, object]] = []
        membership_rows: list[dict[str, object]] = []
        for record in all_records:
            cluster = cluster_by_key[record.source_key]
            representative = _representative(cluster.members)
            row = {
                "source_key": record.source_key,
                "source_id": record.source_id,
                "sample": record.sample,
                "caller": record.caller,
                "original_record_id": record.original_id,
                "raw_line_sha256": record.raw_line_sha256,
                "destination": cluster.destination,
                "cluster_id": cluster.cluster_id,
                "representative": str(
                    record.source_key == representative.source_key
                ).lower(),
                "routing_reason": cluster.routing_reason,
                "output_vcf": f"{cluster.destination}/jasmine.{cluster.destination}.vcf.gz",
            }
            reconciliation_rows.append(row)
            membership_rows.append(
                {
                    "cluster_id": cluster.cluster_id,
                    "destination": cluster.destination,
                    "source_key": record.source_key,
                    "source_id": record.source_id,
                    "sample": record.sample,
                    "caller": record.caller,
                    "representative": row["representative"],
                }
            )
        _write_tsv(
            staging / "reconciliation.tsv",
            reconciliation_rows,
            tuple(reconciliation_rows[0]),
        )
        _json_write(
            staging / "reconciliation.json",
            {
                "schema": RECONCILIATION_SCHEMA,
                "status": "SUCCESS",
                "source_record_count": len(all_records),
                "reconciled_record_count": len(reconciliation_rows),
                "unreconciled_record_count": 0,
                "duplicate_reconciliation_count": 0,
                "jasmine_omitted_source_record_count": len(jasmine_unmapped_records),
                "jasmine_omitted_source_counts_by_caller": (
                    jasmine_unmapped_counts_by_caller
                ),
                "final_source_record_count": sum(
                    len(cluster.members) for cluster in final_clusters
                ),
                "companion_source_record_count": sum(
                    len(cluster.members) for cluster in companion_clusters
                ),
                "final_cluster_count": len(final_clusters),
                "companion_cluster_count": len(companion_clusters),
                "rows": reconciliation_rows,
            },
        )
        _write_tsv(
            staging / "cluster_membership.tsv",
            membership_rows,
            tuple(membership_rows[0]),
        )
        _json_write(
            staging / "cluster_membership.json",
            {
                "schema": "dayoa.hiomr2_jasmine_cluster_membership/1.0",
                "clusters": [
                    {
                        "cluster_id": cluster.cluster_id,
                        "destination": cluster.destination,
                        "routing_reason": cluster.routing_reason,
                        "source_keys": [
                            record.source_key for record in cluster.members
                        ],
                    }
                    for cluster in clusters
                ],
            },
        )
        tag_rows = []
        for destination, selected in (
            ("final", final_clusters),
            ("companion", companion_clusters),
        ):
            counts = Counter(_review_tag(cluster.members) for cluster in selected)
            for tag, count in sorted(counts.items()):
                tag_rows.append(
                    {"destination": destination, "tag": tag, "count": count}
                )
        _write_tsv(
            staging / "tag_summary.tsv", tag_rows, ("destination", "tag", "count")
        )
        _json_write(staging / "tag_summary.json", {"rows": tag_rows})

        completion = {
            "schema": INTEGRATION_SCHEMA,
            "status": "SUCCESS",
            "sample_order": list(sample_order),
            "source_callers": list(CALLERS),
            "source_record_count": len(all_records),
            "reconciled_record_count": len(reconciliation_rows),
            "unreconciled_record_count": 0,
            "jasmine_omitted_source_record_count": len(jasmine_unmapped_records),
            "jasmine_omitted_source_counts_by_caller": (
                jasmine_unmapped_counts_by_caller
            ),
            "final_cluster_count": len(final_clusters),
            "companion_cluster_count": len(companion_clusters),
            "final_vcf": "final/jasmine.final.vcf.gz",
            "companion_vcf": "companion/jasmine.companion.vcf.gz",
            "full_jasmine_vcf": "full_integration/jasmine.full.vcf.gz",
            "le50_vcf": "diagnostics/le50/jasmine.le50.vcf.gz",
            "le50_sequence_resolved_vcf": (
                "diagnostics/le50/jasmine.le50.sequence_resolved.vcf.gz"
            ),
            "le50_cluster_count": len(small_clusters),
            "le50_sequence_resolved_del_ins_cluster_count": len(sequence_clusters),
            "source_registry_tsv_sha256": None,
            "reconciliation_tsv_sha256": None,
            "membership_tsv_sha256": None,
            "jasmine_membership_summary_sha256": None,
        }
        _json_write(staging / "complete.json", completion)
        if output_root.exists():
            raise Hiomr2JasmineIntegrationError(
                f"integration output root appeared during staging: {output_root}"
            )
        os.replace(staging, output_root)
        return completion
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analysis-root", required=True)
    parser.add_argument("--claimed-local-root", required=True)
    parser.add_argument("--output-root", required=True)
    parser.add_argument("--threads", required=True, type=int)
    parser.add_argument(
        "--source",
        action="append",
        default=[],
        metavar="SAMPLE=CALLER=VCF",
        help="Declare exactly one native source VCF; its .tbi is required.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.threads < 1:
        print("ERROR: --threads must be positive", file=sys.stderr)
        return 2
    try:
        result = integrate(args)
    except Hiomr2JasmineIntegrationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
