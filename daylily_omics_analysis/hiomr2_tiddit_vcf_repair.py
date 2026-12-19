"""Repair TIDDIT 3.9.7 placeholder VCF anchors against an indexed reference.

TIDDIT 3.9.7 emits ``REF=N`` for every SV record, including symbolic alleles
and breakends. This module preserves the native VCF and creates a separate,
reference-faithful copy for normalization, comparison, and merger workflows.
VCF virtual telomeric breakends at positions 0 and contig-length + 1 have no
reference base; their required ``N`` anchor is therefore validated and
preserved rather than replaced.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO, TextIO

REPORT_SCHEMA = "dayoa.hiomr2_tiddit_vcf_reference_repair/1.1"
TIDDIT_SOURCE_HEADER = "##source=TIDDIT-3.9.7"
TIDDIT_SYMBOLIC_SVTYPES = frozenset(
    {"DEL", "DUP", "DUP:INV", "DUP:TANDEM", "INS", "INV"}
)
SAFE_SAMPLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
BASE_STRING_RE = re.compile(r"^[A-Za-z]+$")


class TidditVcfRepairError(RuntimeError):
    """Raised when a native TIDDIT VCF cannot be repaired unambiguously."""


def _regular_file(path: Path, description: str) -> Path:
    if path.is_symlink() or not path.is_file() or path.stat().st_size <= 0:
        raise TidditVcfRepairError(
            f"{description} must be a nonempty regular non-symlink file: {path}"
        )
    return path.resolve()


def _open_text(path: Path) -> TextIO:
    with path.open("rb") as probe:
        compressed = probe.read(2) == b"\x1f\x8b"
    if compressed:
        return gzip.open(path, "rt", encoding="utf-8", newline="")
    return path.open("r", encoding="utf-8", newline="")




def _load_fai(
    reference_fasta: Path,
) -> tuple[Path, dict[str, tuple[int, int, int, int]]]:
    fai = _regular_file(Path(f"{reference_fasta}.fai"), "reference FASTA index")
    entries: dict[str, tuple[int, int, int, int]] = {}
    try:
        with fai.open("r", encoding="utf-8") as handle:
            for number, raw_line in enumerate(handle, 1):
                fields = raw_line.rstrip("\n").split("\t")
                if len(fields) < 5:
                    raise TidditVcfRepairError(
                        f"malformed reference FASTA index at {fai}:{number}"
                    )
                name = fields[0]
                if not name or name in entries:
                    raise TidditVcfRepairError(
                        f"invalid or duplicate reference contig at {fai}:{number}"
                    )
                length, offset, line_bases, line_width = map(int, fields[1:5])
                if (
                    length < 1
                    or offset < 0
                    or line_bases < 1
                    or line_width < line_bases
                ):
                    raise TidditVcfRepairError(
                        f"invalid reference FASTA index geometry at {fai}:{number}"
                    )
                entries[name] = (length, offset, line_bases, line_width)
    except ValueError as exc:
        raise TidditVcfRepairError(
            f"non-integer reference FASTA index field in {fai}"
        ) from exc
    if not entries:
        raise TidditVcfRepairError(f"reference FASTA index is empty: {fai}")
    return fai, entries


def _fetch_reference_base(
    handle: BinaryIO,
    *,
    entry: tuple[int, int, int, int],
    position: int,
) -> str:
    contig_length, offset, line_bases, line_width = entry
    if position < 1 or position > contig_length:
        raise TidditVcfRepairError("VCF position is outside its reference contig")
    zero_based = position - 1
    line_number, column = divmod(zero_based, line_bases)
    handle.seek(offset + line_number * line_width + column)
    base = handle.read(1)
    if len(base) != 1:
        raise TidditVcfRepairError("reference FASTA ended unexpectedly")
    try:
        observed = base.decode("ascii").upper()
    except UnicodeDecodeError as exc:
        raise TidditVcfRepairError(
            "reference FASTA contains a non-ASCII base"
        ) from exc
    if BASE_STRING_RE.fullmatch(observed) is None:
        raise TidditVcfRepairError(
            f"reference FASTA contains an invalid base at position {position}: "
            f"{observed!r}"
        )
    return observed


def _svtype(info: str, *, source: Path, line_number: int) -> str:
    values = [
        field.split("=", 1)[1]
        for field in info.split(";")
        if field.startswith("SVTYPE=") and "=" in field
    ]
    if len(values) != 1 or not values[0]:
        raise TidditVcfRepairError(
            f"TIDDIT record must contain exactly one SVTYPE at "
            f"{source}:{line_number}"
        )
    return values[0]


def _repair_alt(
    *,
    alt: str,
    svtype: str,
    reference_base: str,
    source: Path,
    line_number: int,
) -> tuple[str, str]:
    if "," in alt:
        raise TidditVcfRepairError(
            f"multiallelic TIDDIT ALT is unsupported at {source}:{line_number}"
        )
    if alt.startswith("<") and alt.endswith(">"):
        if svtype not in TIDDIT_SYMBOLIC_SVTYPES or alt != f"<{svtype}>":
            raise TidditVcfRepairError(
                f"TIDDIT symbolic ALT/SVTYPE mismatch at {source}:{line_number}: "
                f"ALT={alt} SVTYPE={svtype}"
            )
        return alt, "symbolic"
    if "[" in alt or "]" in alt:
        if svtype != "BND":
            raise TidditVcfRepairError(
                f"TIDDIT breakend ALT has SVTYPE={svtype} at "
                f"{source}:{line_number}"
            )
        prefix_anchor = alt.startswith("N")
        suffix_anchor = alt.endswith("N")
        if prefix_anchor == suffix_anchor:
            raise TidditVcfRepairError(
                f"TIDDIT BND must have exactly one terminal N anchor at "
                f"{source}:{line_number}: {alt}"
            )
        if prefix_anchor:
            return reference_base + alt[1:], "breakend"
        return alt[:-1] + reference_base, "breakend"
    raise TidditVcfRepairError(
        f"unsupported TIDDIT ALT at {source}:{line_number}: {alt!r}"
    )


def _atomic_json(path: Path, payload: dict[str, object]) -> None:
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


def repair(
    *,
    source: Path,
    reference_fasta: Path,
    output: Path,
    receipt: Path,
    source_sample: str,
) -> dict[str, object]:
    if SAFE_SAMPLE_RE.fullmatch(source_sample) is None:
        raise TidditVcfRepairError(f"invalid native TIDDIT sample: {source_sample!r}")
    source = _regular_file(source, "native TIDDIT VCF")
    reference_fasta = _regular_file(reference_fasta, "reference FASTA")
    reference_fai, reference_entries = _load_fai(reference_fasta)
    source_sha256 = None

    output.parent.mkdir(parents=True, exist_ok=True)
    receipt.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.name}.{uuid.uuid4().hex}.tmp")
    record_count = 0
    placeholder_count = 0
    changed_reference_count = 0
    virtual_telomeric_breakend_count = 0
    form_counts = {"symbolic": 0, "breakend": 0}
    saw_source_header = False
    saw_chrom_header = False

    try:
        with (
            reference_fasta.open("rb") as reference_handle,
            _open_text(source) as source_handle,
            temporary.open("w", encoding="utf-8") as output_handle,
        ):
            for line_number, raw_line in enumerate(source_handle, 1):
                line = raw_line.rstrip("\r\n")
                if line == TIDDIT_SOURCE_HEADER:
                    saw_source_header = True
                if line.startswith("##"):
                    if saw_chrom_header:
                        raise TidditVcfRepairError(
                            f"VCF metadata appears after #CHROM at "
                            f"{source}:{line_number}"
                        )
                    output_handle.write(line + "\n")
                    continue
                if line.startswith("#CHROM\t"):
                    if saw_chrom_header:
                        raise TidditVcfRepairError(
                            f"duplicate #CHROM header at {source}:{line_number}"
                        )
                    columns = line.split("\t")
                    if len(columns) != 10 or columns[9] != source_sample:
                        raise TidditVcfRepairError(
                            f"native TIDDIT VCF sample mismatch at "
                            f"{source}:{line_number}: expected={source_sample!r} "
                            f"observed={columns[9:]!r}"
                        )
                    if not saw_source_header:
                        raise TidditVcfRepairError(
                            f"native VCF lacks exact {TIDDIT_SOURCE_HEADER} header: "
                            f"{source}"
                        )
                    output_handle.write(
                        f"##dayoa_tiddit_reference_repair_schema={REPORT_SCHEMA}\n"
                    )
                    output_handle.write(
                        "##dayoa_tiddit_reference_repair_actions="
                        "replace_ref_placeholder,replace_breakend_anchor,"
                        "preserve_virtual_telomeric_breakend\n"
                    )
                    output_handle.write(line + "\n")
                    saw_chrom_header = True
                    continue
                if line.startswith("#"):
                    raise TidditVcfRepairError(
                        f"unsupported VCF header line at {source}:{line_number}"
                    )
                if not line:
                    continue
                if not saw_chrom_header:
                    raise TidditVcfRepairError(
                        f"VCF record appears before #CHROM at {source}:{line_number}"
                    )
                columns = line.split("\t")
                if len(columns) != 10:
                    raise TidditVcfRepairError(
                        f"malformed TIDDIT VCF record at {source}:{line_number}"
                    )
                if columns[3] != "N":
                    raise TidditVcfRepairError(
                        f"TIDDIT 3.9.7 REF placeholder contract changed at "
                        f"{source}:{line_number}: REF={columns[3]!r}"
                    )
                try:
                    position = int(columns[1])
                except ValueError as exc:
                    raise TidditVcfRepairError(
                        f"invalid VCF position at {source}:{line_number}"
                    ) from exc
                entry = reference_entries.get(columns[0])
                if entry is None:
                    raise TidditVcfRepairError(
                        f"VCF contig is absent from the reference at "
                        f"{source}:{line_number}: {columns[0]}"
                    )
                svtype = _svtype(columns[7], source=source, line_number=line_number)
                contig_length = entry[0]
                virtual_telomeric_breakend = position in (0, contig_length + 1)
                if virtual_telomeric_breakend:
                    if svtype != "BND":
                        raise TidditVcfRepairError(
                            "only TIDDIT BND records may use a virtual telomeric "
                            f"position at {source}:{line_number}"
                        )
                    reference_base = "N"
                    virtual_telomeric_breakend_count += 1
                else:
                    reference_base = _fetch_reference_base(
                        reference_handle,
                        entry=entry,
                        position=position,
                    )
                columns[4], form = _repair_alt(
                    alt=columns[4],
                    svtype=svtype,
                    reference_base=reference_base,
                    source=source,
                    line_number=line_number,
                )
                columns[3] = reference_base
                output_handle.write("\t".join(columns) + "\n")
                record_count += 1
                placeholder_count += 1
                changed_reference_count += int(reference_base != "N")
                form_counts[form] += 1
            if not saw_chrom_header:
                raise TidditVcfRepairError(f"native VCF lacks #CHROM header: {source}")
            if record_count < 1:
                raise TidditVcfRepairError(f"native VCF has no records: {source}")
            output_handle.flush()
            os.fsync(output_handle.fileno())
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)

    payload: dict[str, object] = {
        "schema": REPORT_SCHEMA,
        "status": "SUCCESS",
        "source_sample": source_sample,
        "source_path": str(source),
        "source_sha256": source_sha256,
        "source_version": "TIDDIT-3.9.7",
        "reference_fasta": str(reference_fasta),
        "reference_fai": str(reference_fai),
        "reference_fai_sha256": None,
        "output_path": str(output.resolve()),
        "output_sha256": None,
        "record_count": record_count,
        "source_ref_n_placeholders": placeholder_count,
        "reference_bases_replaced": changed_reference_count,
        "virtual_telomeric_breakend_records": virtual_telomeric_breakend_count,
        "symbolic_records": form_counts["symbolic"],
        "breakend_records": form_counts["breakend"],
        "actions": [
            "replace-ref-placeholder",
            "replace-breakend-anchor",
            "preserve-virtual-telomeric-breakend",
        ],
    }
    _atomic_json(receipt, payload)
    return payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--reference-fasta", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--source-sample", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        payload = repair(
            source=args.source,
            reference_fasta=args.reference_fasta,
            output=args.output,
            receipt=args.receipt,
            source_sample=args.source_sample,
        )
    except (TidditVcfRepairError, OSError, UnicodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
