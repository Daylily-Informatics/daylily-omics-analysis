"""Prepare one caller VCF for deterministic six-caller NICU normalization."""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import urllib.parse
import uuid
from pathlib import Path
from typing import Sequence


CALLERS = ("manta", "dysgu", "tiddit", "longreadsv", "sniffles2", "severus")
SAFE_SAMPLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
REFERENCE_ALLELE_RE = re.compile(r"^[A-Za-z]+$")
MANTA_REFERENCE_AMBIGUITY_BASES = frozenset("BDHKMRSVWY")
DYSGU_180_METHOD = "DYSGUv1.8.0"
DYSGU_180_VIRTUAL_SVTYPES = frozenset({"INS", "TRA"})


class Hiomr2NicuNormalizeError(RuntimeError):
    """Raised when a caller VCF cannot enter the normalized ensemble."""


def _open_text(path: Path):
    return gzip.open(path, "rt", encoding="utf-8") if path.name.endswith(".gz") else path.open("r", encoding="utf-8")




def _load_fai(reference_fasta: Path) -> dict[str, tuple[int, int, int, int]]:
    fai = Path(f"{reference_fasta}.fai")
    if not fai.is_file() or fai.stat().st_size <= 0:
        raise Hiomr2NicuNormalizeError(f"reference FASTA index is missing: {fai}")
    entries: dict[str, tuple[int, int, int, int]] = {}
    try:
        with fai.open("r", encoding="utf-8") as handle:
            for number, raw_line in enumerate(handle, 1):
                fields = raw_line.rstrip("\n").split("\t")
                if len(fields) < 5:
                    raise Hiomr2NicuNormalizeError(
                        f"malformed reference FASTA index at {fai}:{number}"
                    )
                name = fields[0]
                if not name or name in entries:
                    raise Hiomr2NicuNormalizeError(
                        f"invalid or duplicate reference contig at {fai}:{number}"
                    )
                length, offset, line_bases, line_width = map(int, fields[1:5])
                if (
                    length < 1
                    or offset < 0
                    or line_bases < 1
                    or line_width < line_bases
                ):
                    raise Hiomr2NicuNormalizeError(
                        f"invalid reference FASTA index geometry at {fai}:{number}"
                    )
                entries[name] = (length, offset, line_bases, line_width)
    except ValueError as exc:
        raise Hiomr2NicuNormalizeError(
            f"non-integer reference FASTA index field in {fai}"
        ) from exc
    if not entries:
        raise Hiomr2NicuNormalizeError(f"reference FASTA index is empty: {fai}")
    return entries


def _fetch_reference(
    handle,
    *,
    entry: tuple[int, int, int, int],
    start: int,
    length: int,
) -> str:
    contig_length, offset, line_bases, line_width = entry
    if start < 0 or length < 1 or start + length > contig_length:
        raise Hiomr2NicuNormalizeError("reference allele extends beyond its contig")
    pieces: list[bytes] = []
    position = start
    remaining = length
    while remaining:
        line_number, column = divmod(position, line_bases)
        chunk_length = min(remaining, line_bases - column)
        handle.seek(offset + line_number * line_width + column)
        chunk = handle.read(chunk_length)
        if len(chunk) != chunk_length:
            raise Hiomr2NicuNormalizeError("reference FASTA ended unexpectedly")
        pieces.append(chunk)
        position += chunk_length
        remaining -= chunk_length
    try:
        return b"".join(pieces).decode("ascii")
    except UnicodeDecodeError as exc:
        raise Hiomr2NicuNormalizeError(
            "reference FASTA contains a non-ASCII base"
        ) from exc


def _reference_allele_observation(
    *,
    handle,
    entries: dict[str, tuple[int, int, int, int]],
    chromosome: str,
    position_text: str,
    allele: str,
    source: Path,
    line_number: int,
) -> tuple[str, str, int]:
    if REFERENCE_ALLELE_RE.fullmatch(allele) is None:
        raise Hiomr2NicuNormalizeError(
            f"invalid REF allele at {source}:{line_number}"
        )
    try:
        position = int(position_text)
    except ValueError as exc:
        raise Hiomr2NicuNormalizeError(
            f"invalid VCF position at {source}:{line_number}"
        ) from exc
    if position < 1:
        raise Hiomr2NicuNormalizeError(
            f"invalid VCF position at {source}:{line_number}"
        )
    entry = entries.get(chromosome)
    if entry is None:
        raise Hiomr2NicuNormalizeError(
            f"VCF contig is absent from the reference at {source}:{line_number}: "
            f"{chromosome}"
        )
    observed = _fetch_reference(
        handle,
        entry=entry,
        start=position - 1,
        length=len(allele),
    ).upper()
    expected = allele.upper()
    return observed, expected, position


def _raise_reference_mismatch(
    *,
    observed: str,
    expected: str,
    chromosome: str,
    position: int,
) -> None:
    mismatch = next(
        index
        for index, (reference_base, vcf_base) in enumerate(
            zip(observed, expected, strict=True)
        )
        if reference_base != vcf_base
    )
    raise Hiomr2NicuNormalizeError(
        "VCF REF does not match the reference at "
        f"{chromosome}:{position + mismatch}: "
        f"vcf={expected[mismatch]} reference={observed[mismatch]}"
    )


def _validate_reference_allele(
    *,
    handle,
    entries: dict[str, tuple[int, int, int, int]],
    chromosome: str,
    position_text: str,
    allele: str,
    source: Path,
    line_number: int,
) -> int:
    observed, expected, position = _reference_allele_observation(
        handle=handle,
        entries=entries,
        chromosome=chromosome,
        position_text=position_text,
        allele=allele,
        source=source,
        line_number=line_number,
    )
    if observed != expected:
        _raise_reference_mismatch(
            observed=observed,
            expected=expected,
            chromosome=chromosome,
            position=position,
        )
    return sum(base not in "ACGTN" for base in expected)


def _single_info_value(
    info: str,
    *,
    key: str,
    source: Path,
    line_number: int,
) -> str:
    prefix = f"{key}="
    values = [
        field.split("=", 1)[1]
        for field in info.split(";")
        if field.startswith(prefix) and "=" in field
    ]
    if len(values) != 1 or not values[0]:
        raise Hiomr2NicuNormalizeError(
            f"VCF record must contain exactly one {key} at "
            f"{source}:{line_number}"
        )
    return values[0]


def _validate_tiddit_virtual_telomeric_breakend(
    *,
    entries: dict[str, tuple[int, int, int, int]],
    chromosome: str,
    position_text: str,
    allele: str,
    alt: str,
    info: str,
    source: Path,
    line_number: int,
) -> bool:
    """Validate a TIDDIT BND at a VCF-defined virtual telomeric position."""

    try:
        position = int(position_text)
    except ValueError as exc:
        raise Hiomr2NicuNormalizeError(
            f"invalid VCF position at {source}:{line_number}"
        ) from exc
    entry = entries.get(chromosome)
    if entry is None:
        raise Hiomr2NicuNormalizeError(
            f"VCF contig is absent from the reference at {source}:{line_number}: "
            f"{chromosome}"
        )
    if position not in (0, entry[0] + 1):
        return False
    svtypes = [
        field.split("=", 1)[1]
        for field in info.split(";")
        if field.startswith("SVTYPE=") and "=" in field
    ]
    prefix_anchor = alt.startswith("N")
    suffix_anchor = alt.endswith("N")
    if (
        allele != "N"
        or svtypes != ["BND"]
        or ("[" not in alt and "]" not in alt)
        or prefix_anchor == suffix_anchor
    ):
        raise Hiomr2NicuNormalizeError(
            "malformed TIDDIT virtual telomeric breakend at "
            f"{source}:{line_number}"
        )
    return True


def prepare(
    *,
    source: Path,
    reference_fasta: Path,
    output: Path,
    receipt: Path,
    caller: str,
    sample: str,
) -> dict[str, object]:
    if caller not in CALLERS:
        raise Hiomr2NicuNormalizeError(f"unsupported caller: {caller}")
    if SAFE_SAMPLE_RE.fullmatch(sample) is None:
        raise Hiomr2NicuNormalizeError(f"invalid sample: {sample!r}")
    if source.is_symlink() or not source.is_file() or source.stat().st_size <= 0:
        raise Hiomr2NicuNormalizeError(f"invalid source VCF: {source}")
    if not reference_fasta.is_file() or reference_fasta.stat().st_size <= 0:
        raise Hiomr2NicuNormalizeError(
            f"invalid reference FASTA: {reference_fasta}"
        )
    reference_entries = _load_fai(reference_fasta)
    output.parent.mkdir(parents=True, exist_ok=True)
    receipt.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.name}.{uuid.uuid4().hex}.tmp")
    headers: list[str] = []
    records: list[str] = []
    observed_samples: tuple[str, ...] = ()
    seen_ids: set[str] = set()
    ambiguity_bases = 0
    virtual_telomeric_breakends = 0
    source_record_count = 0
    manta_reference_anchors_repaired = 0
    manta_repaired_source_ids: list[str] = []
    dysgu_reference_anchors_repaired = 0
    dysgu_virtual_source_ids_excluded: list[str] = []
    with reference_fasta.open("rb") as reference_handle, _open_text(source) as handle:
        for number, raw_line in enumerate(handle, 1):
            line = raw_line.rstrip("\n")
            if line.startswith("#CHROM\t"):
                columns = line.split("\t")
                observed_samples = tuple(columns[9:])
                if len(observed_samples) != 1:
                    raise Hiomr2NicuNormalizeError(
                        f"source VCF must contain exactly one sample: {source}"
                    )
                columns[-1] = sample
                headers.append("\t".join(columns))
            elif line.startswith("#"):
                headers.append(line)
            elif line:
                columns = line.split("\t")
                if len(columns) != 10 or not observed_samples:
                    raise Hiomr2NicuNormalizeError(
                        f"malformed source VCF record at {source}:{number}"
                    )
                source_record_count += 1
                source_id = (
                    columns[2]
                    if columns[2] not in {"", "."}
                    else f"record-{source_record_count}"
                )
                dysgu_original_ref: str | None = None
                manta_original_ref: str | None = None
                if caller == "dysgu":
                    method = _single_info_value(
                        columns[7],
                        key="SVMETHOD",
                        source=source,
                        line_number=number,
                    )
                    if method != DYSGU_180_METHOD:
                        raise Hiomr2NicuNormalizeError(
                            "dysgu normalization requires "
                            f"SVMETHOD={DYSGU_180_METHOD} at "
                            f"{source}:{number}: observed={method}"
                        )
                    if REFERENCE_ALLELE_RE.fullmatch(columns[3]) is None:
                        raise Hiomr2NicuNormalizeError(
                            f"invalid REF allele at {source}:{number}"
                        )
                    try:
                        position = int(columns[1])
                    except ValueError as exc:
                        raise Hiomr2NicuNormalizeError(
                            f"invalid VCF position at {source}:{number}"
                        ) from exc
                    if position < 1:
                        raise Hiomr2NicuNormalizeError(
                            f"invalid VCF position at {source}:{number}"
                        )
                    entry = reference_entries.get(columns[0])
                    if entry is None:
                        raise Hiomr2NicuNormalizeError(
                            "VCF contig is absent from the reference at "
                            f"{source}:{number}: {columns[0]}"
                        )
                    if position == entry[0] + 1:
                        svtype = _single_info_value(
                            columns[7],
                            key="SVTYPE",
                            source=source,
                            line_number=number,
                        )
                        kind = _single_info_value(
                            columns[7],
                            key="KIND",
                            source=source,
                            line_number=number,
                        )
                        final_reference_base = _fetch_reference(
                            reference_handle,
                            entry=entry,
                            start=entry[0] - 1,
                            length=1,
                        ).upper()
                        if (
                            len(columns[3]) != 1
                            or columns[3].upper() != final_reference_base
                            or svtype not in DYSGU_180_VIRTUAL_SVTYPES
                            or kind != "extra-regional"
                            or "[" in columns[4]
                            or "]" in columns[4]
                        ):
                            raise Hiomr2NicuNormalizeError(
                                "unexpected dysgu non-BND virtual telomeric "
                                f"record at {source}:{number}"
                            )
                        dysgu_virtual_source_ids_excluded.append(source_id)
                        continue
                    observed = _fetch_reference(
                        reference_handle,
                        entry=entry,
                        start=position - 1,
                        length=len(columns[3]),
                    ).upper()
                    expected = columns[3].upper()
                    if observed != expected:
                        if len(expected) != 1:
                            raise Hiomr2NicuNormalizeError(
                                "dysgu 1.8.0 reference-anchor repair only "
                                f"supports one-base REF alleles at {source}:{number}"
                            )
                        columns[3] = observed
                        dysgu_original_ref = expected
                        dysgu_reference_anchors_repaired += 1
                    ambiguity_bases += sum(
                        base not in "ACGTN" for base in observed
                    )
                else:
                    is_virtual_telomeric_breakend = (
                        caller == "tiddit"
                        and _validate_tiddit_virtual_telomeric_breakend(
                            entries=reference_entries,
                            chromosome=columns[0],
                            position_text=columns[1],
                            allele=columns[3],
                            alt=columns[4],
                            info=columns[7],
                            source=source,
                            line_number=number,
                        )
                    )
                    if is_virtual_telomeric_breakend:
                        virtual_telomeric_breakends += 1
                    else:
                        if caller == "manta":
                            observed, expected, position = _reference_allele_observation(
                                handle=reference_handle,
                                entries=reference_entries,
                                chromosome=columns[0],
                                position_text=columns[1],
                                allele=columns[3],
                                source=source,
                                line_number=number,
                            )
                            mismatch_indexes = [
                                index
                                for index, (reference_base, vcf_base) in enumerate(
                                    zip(observed, expected, strict=True)
                                )
                                if reference_base != vcf_base
                            ]
                            if mismatch_indexes:
                                if any(
                                    expected[index] != "N"
                                    or observed[index]
                                    not in MANTA_REFERENCE_AMBIGUITY_BASES
                                    for index in mismatch_indexes
                                ):
                                    _raise_reference_mismatch(
                                        observed=observed,
                                        expected=expected,
                                        chromosome=columns[0],
                                        position=position,
                                    )
                                columns[3] = observed
                                manta_original_ref = expected
                                manta_reference_anchors_repaired += 1
                                manta_repaired_source_ids.append(source_id)
                            ambiguity_bases += sum(
                                base not in "ACGTN" for base in observed
                            )
                        else:
                            ambiguity_bases += _validate_reference_allele(
                            handle=reference_handle,
                            entries=reference_entries,
                            chromosome=columns[0],
                            position_text=columns[1],
                            allele=columns[3],
                            source=source,
                            line_number=number,
                        )
                normalized_id = f"{caller}.{len(records) + 1:09d}"
                if normalized_id in seen_ids:
                    raise Hiomr2NicuNormalizeError(
                        f"duplicate generated source ID: {normalized_id}"
                    )
                seen_ids.add(normalized_id)
                columns[2] = normalized_id
                additions = [
                    f"DAYOA_SOURCE_CALLER={caller};"
                    f"DAYOA_SOURCE_ID={urllib.parse.quote(source_id, safe='A-Za-z0-9._-')}"
                ]
                if dysgu_original_ref is not None:
                    additions.append(
                        f"DAYOA_DYSGU_ORIGINAL_REF={dysgu_original_ref}"
                    )
                if manta_original_ref is not None:
                    additions.append(
                        f"DAYOA_MANTA_ORIGINAL_REF={manta_original_ref}"
                    )
                addition_text = ";".join(additions)
                columns[7] = (
                    addition_text
                    if columns[7] in {"", "."}
                    else f"{columns[7]};{addition_text}"
                )
                records.append("\t".join(columns))
    if not observed_samples or not any(line.startswith("##fileformat=VCF") for line in headers):
        raise Hiomr2NicuNormalizeError(f"source VCF lacks required headers: {source}")
    chrom_index = next(index for index, line in enumerate(headers) if line.startswith("#CHROM\t"))
    normalization_headers = [
        '##INFO=<ID=DAYOA_SOURCE_CALLER,Number=1,Type=String,Description="Original NICU caller">',
        '##INFO=<ID=DAYOA_SOURCE_ID,Number=1,Type=String,Description="Percent-encoded original caller record ID">',
    ]
    if caller == "manta":
        normalization_headers.extend(
            [
                '##INFO=<ID=DAYOA_MANTA_ORIGINAL_REF,Number=1,Type=String,Description="Original Manta REF anchor containing N at a reference IUPAC ambiguity base">',
                "##dayoa_nicu_manta_ambiguous_reference_anchor_contract="
                "replace_source_n_with_reference_iupac_ambiguity",
                "##dayoa_nicu_manta_ambiguous_reference_anchor_"
                f"records_repaired={manta_reference_anchors_repaired}",
            ]
        )
    if caller == "dysgu":
        normalization_headers.extend(
            [
                '##INFO=<ID=DAYOA_DYSGU_ORIGINAL_REF,Number=1,Type=String,Description="Original Dysgu 1.8.0 REF anchor replaced with the reference base at VCF POS">',
                "##dayoa_nicu_dysgu_180_reference_anchor_contract="
                "replace_ref_with_reference_at_vcf_pos",
                "##dayoa_nicu_dysgu_180_non_bnd_virtual_telomeric_"
                f"records_excluded={len(dysgu_virtual_source_ids_excluded)}",
            ]
        )
    normalization_headers.extend(
        [
            f"##dayoa_nicu_source_caller={caller}",
            f"##dayoa_nicu_source_sample={observed_samples[0]}",
            f"##dayoa_nicu_normalized_sample={sample}",
        ]
    )
    headers[chrom_index:chrom_index] = normalization_headers
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            for line in (*headers, *records):
                handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    actions = ["source-id", "sample", "reference-match"]
    if caller == "tiddit":
        actions.append("virtual-telomeric-breakend-validation")
    if caller == "manta":
        actions.append("manta-ambiguous-reference-anchor-repair")
    if caller == "dysgu":
        actions.extend(
            [
                "dysgu-1.8.0-reference-anchor-repair",
                "exclude-invalid-dysgu-1.8.0-non-bnd-virtual-telomeric-record",
            ]
        )
    payload = {
        "schema": "dayoa.hiomr2_nicu_normalization_receipt/1.2",
        "caller": caller,
        "source_path": str(source.resolve()),
        "source_sha256": None,
        "reference_fasta": str(reference_fasta.resolve()),
        "source_record_count": source_record_count,
        "reference_alleles_validated": len(records) - virtual_telomeric_breakends,
        "virtual_telomeric_breakends_validated": virtual_telomeric_breakends,
        "reference_ambiguity_bases": ambiguity_bases,
        "source_sample": observed_samples[0],
        "normalized_sample": sample,
        "record_count": len(records),
        "prepared_vcf": str(output.resolve()),
        "prepared_vcf_sha256": None,
        "actions": actions,
    }
    if caller == "manta":
        payload.update(
            {
                "manta_ambiguous_reference_anchors_repaired": (
                    manta_reference_anchors_repaired
                ),
                "manta_ambiguous_reference_source_ids": manta_repaired_source_ids,
            }
        )
    if caller == "dysgu":
        payload.update(
            {
                "dysgu_1_8_0_reference_anchors_repaired": (
                    dysgu_reference_anchors_repaired
                ),
                "dysgu_1_8_0_non_bnd_virtual_telomeric_records_excluded": len(
                    dysgu_virtual_source_ids_excluded
                ),
                "dysgu_1_8_0_excluded_source_ids": (
                    dysgu_virtual_source_ids_excluded
                ),
            }
        )
    receipt_temporary = receipt.with_name(f".{receipt.name}.{uuid.uuid4().hex}.tmp")
    try:
        with receipt_temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(receipt_temporary, receipt)
    finally:
        receipt_temporary.unlink(missing_ok=True)
    return payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--reference-fasta", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--caller", required=True, choices=CALLERS)
    parser.add_argument("--sample", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        payload = prepare(
            source=args.source,
            reference_fasta=args.reference_fasta,
            output=args.output,
            receipt=args.receipt,
            caller=args.caller,
            sample=args.sample,
        )
    except (Hiomr2NicuNormalizeError, OSError, UnicodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
