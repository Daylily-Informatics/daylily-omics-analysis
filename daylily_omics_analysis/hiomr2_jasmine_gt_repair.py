"""Normalize generated HIOMR2 Jasmine VCF genotypes to a biallelic contract.

The generated integration VCFs emit one ALT allele per record while retaining
exact native FORMAT payloads in INFO/SOURCE_FORMAT_B64. Native genotype indexes
that exceed the emitted ALT count collapse to non-reference allele 1; indexes
that remain valid for a multiallelic output are preserved.
The repair entry point stages every rewritten VCF and index on scratch before
atomically replacing already-published generated products on FSx. Raw sources
and the native pre-split Jasmine VCF are never modified.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Sequence


REPAIR_SCHEMA = "dayoa.hiomr2_jasmine_biallelic_gt_repair/1.0"
GT_HEADER = (
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Output-allele-normalized '
    'genotype; exact native genotypes are retained in INFO/SOURCE_FORMAT_B64">'
)
SAFE_SAMPLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")


class Hiomr2JasmineGtRepairError(RuntimeError):
    """Raised when a generated Jasmine VCF cannot be repaired losslessly."""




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


def _required_regular_file(path: Path, label: str) -> Path:
    if path.is_symlink() or not path.is_file() or path.stat().st_size <= 0:
        raise Hiomr2JasmineGtRepairError(
            f"{label} must be a nonempty materialized regular file: {path}"
        )
    return path


def _required_executable(name: str) -> str:
    resolved = shutil.which(name)
    if not resolved:
        raise Hiomr2JasmineGtRepairError(
            f"required executable is unavailable in the selected environment: {name}"
        )
    return resolved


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
        + "\nstderr:\n"
        + completed.stderr
        + "\n",
        encoding="utf-8",
    )
    if completed.returncode != 0:
        diagnostic = completed.stderr.strip() or completed.stdout.strip()
        if diagnostic:
            diagnostic = f"; output tail: {diagnostic[-4000:]}"
        raise Hiomr2JasmineGtRepairError(
            f"command failed with RC {completed.returncode}; see {log_path}: "
            + " ".join(command)
            + diagnostic
        )


def normalize_genotype_for_alt_count(genotype: str, *, alt_count: int) -> str:
    """Ensure genotype allele indexes are valid for the emitted ALT columns."""

    if alt_count < 1:
        raise Hiomr2JasmineGtRepairError(
            f"ALT count must be positive; observed {alt_count}"
        )
    if genotype in {"", "."}:
        return "."
    parts = re.split(r"([/|])", genotype)
    if not parts or len(parts) % 2 == 0:
        raise Hiomr2JasmineGtRepairError(
            f"malformed VCF genotype cannot be normalized: {genotype!r}"
        )
    normalized: list[str] = []
    for index, token in enumerate(parts):
        if index % 2:
            if token not in {"/", "|"}:
                raise Hiomr2JasmineGtRepairError(
                    f"malformed VCF genotype separator in {genotype!r}"
                )
            normalized.append(token)
        elif token == ".":
            normalized.append(token)
        elif token.isdigit():
            allele = int(token)
            normalized.append(str(allele) if allele <= alt_count else "1")
        else:
            raise Hiomr2JasmineGtRepairError(
                f"malformed VCF genotype allele in {genotype!r}"
            )
    return "".join(normalized)


def normalize_biallelic_genotype(genotype: str) -> str:
    """Collapse every non-reference allele index to 1, preserving phasing."""

    return normalize_genotype_for_alt_count(genotype, alt_count=1)


def _generated_vcf_paths(integrated_root: Path) -> tuple[Path, ...]:
    complete_path = _required_regular_file(
        integrated_root / "complete.json", "integration completion receipt"
    )
    try:
        completion = json.loads(complete_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise Hiomr2JasmineGtRepairError(
            f"integration completion receipt is invalid JSON: {complete_path}"
        ) from exc
    samples = completion.get("sample_order")
    if not isinstance(samples, list) or not samples:
        raise Hiomr2JasmineGtRepairError(
            "integration completion receipt must declare nonempty sample_order"
        )
    if any(
        not isinstance(sample, str) or not SAFE_SAMPLE_RE.fullmatch(sample)
        for sample in samples
    ):
        raise Hiomr2JasmineGtRepairError(
            f"integration completion receipt has unsafe sample_order: {samples!r}"
        )

    relative_paths = [
        Path("final/jasmine.final.vcf.gz"),
        Path("companion/jasmine.companion.vcf.gz"),
        Path("diagnostics/le50/jasmine.le50.vcf.gz"),
        Path("diagnostics/le50/jasmine.le50.sequence_resolved.vcf.gz"),
    ]
    for sample in samples:
        relative_paths.extend(
            (
                Path("per_sample") / sample / "jasmine.final.vcf.gz",
                Path("per_sample") / sample / "jasmine.companion.vcf.gz",
                Path("diagnostics/le50/per_sample")
                / sample
                / "jasmine.le50.vcf.gz",
                Path("diagnostics/le50/per_sample")
                / sample
                / "jasmine.le50.sequence_resolved.vcf.gz",
            )
        )
    resolved: list[Path] = []
    for relative in relative_paths:
        vcf = _required_regular_file(integrated_root / relative, "generated VCF")
        _required_regular_file(Path(str(vcf) + ".tbi"), "generated VCF index")
        resolved.append(vcf)
    return tuple(resolved)


def _rewrite_vcf(source: Path, plain: Path) -> dict[str, int]:
    plain.parent.mkdir(parents=True, exist_ok=True)
    header_count = 0
    record_count = 0
    changed_record_count = 0
    changed_genotype_count = 0
    sample_count: int | None = None
    with gzip.open(source, "rt", encoding="utf-8") as reader, plain.open(
        "w", encoding="utf-8"
    ) as writer:
        for raw in reader:
            line = raw.rstrip("\n")
            if line.startswith("##FORMAT=<ID=GT,"):
                header_count += 1
                writer.write(GT_HEADER + "\n")
                continue
            if line.startswith("##"):
                writer.write(line + "\n")
                continue
            if line.startswith("#CHROM"):
                columns = line.split("\t")
                if len(columns) < 10:
                    raise Hiomr2JasmineGtRepairError(
                        f"generated VCF has no sample columns: {source}"
                    )
                sample_count = len(columns) - 9
                writer.write(line + "\n")
                continue
            if line.startswith("#"):
                raise Hiomr2JasmineGtRepairError(
                    f"unexpected VCF header line in {source}: {line!r}"
                )
            if sample_count is None:
                raise Hiomr2JasmineGtRepairError(
                    f"generated VCF has no #CHROM header before records: {source}"
                )
            columns = line.split("\t")
            if len(columns) != 9 + sample_count:
                raise Hiomr2JasmineGtRepairError(
                    f"generated VCF record/sample arity mismatch in {source}: {line!r}"
                )
            alt_alleles = columns[4].split(",")
            if any(allele in {"", "."} for allele in alt_alleles):
                raise Hiomr2JasmineGtRepairError(
                    f"generated integration record has invalid ALT in {source}: "
                    f"{columns[0]}:{columns[1]}"
                )
            format_keys = columns[8].split(":")
            if format_keys.count("GT") != 1:
                raise Hiomr2JasmineGtRepairError(
                    f"generated VCF FORMAT must contain exactly one GT in {source}: "
                    f"{columns[0]}:{columns[1]}"
                )
            gt_index = format_keys.index("GT")
            record_changed = False
            for column_index in range(9, len(columns)):
                values = columns[column_index].split(":")
                if len(values) != len(format_keys):
                    raise Hiomr2JasmineGtRepairError(
                        f"generated VCF FORMAT/sample arity mismatch in {source}: "
                        f"{columns[0]}:{columns[1]}"
                    )
                normalized = normalize_genotype_for_alt_count(
                    values[gt_index], alt_count=len(alt_alleles)
                )
                if normalized != values[gt_index]:
                    values[gt_index] = normalized
                    columns[column_index] = ":".join(values)
                    changed_genotype_count += 1
                    record_changed = True
            changed_record_count += int(record_changed)
            record_count += 1
            writer.write("\t".join(columns) + "\n")
    if header_count != 1 or sample_count is None:
        raise Hiomr2JasmineGtRepairError(
            f"generated VCF header contract failed in {source}: "
            f"GT_headers={header_count}, sample_count={sample_count}"
        )
    return {
        "record_count": record_count,
        "changed_record_count": changed_record_count,
        "changed_genotype_count": changed_genotype_count,
    }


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


def _atomic_copy_replace(source: Path, destination: Path) -> None:
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    try:
        shutil.copy2(source, temporary)
        with temporary.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def repair_integrated_vcfs(
    integrated_root: Path, work_root: Path, receipt_path: Path
) -> dict[str, Any]:
    integrated_root = integrated_root.resolve()
    work_root = work_root.resolve()
    if not integrated_root.is_dir() or integrated_root.is_symlink():
        raise Hiomr2JasmineGtRepairError(
            f"--integrated-root must be a materialized directory: {integrated_root}"
        )
    if not work_root.is_dir() or work_root.is_symlink():
        raise Hiomr2JasmineGtRepairError(
            f"--work-root must be a materialized scratch directory: {work_root}"
        )
    if work_root == integrated_root or integrated_root in work_root.parents:
        raise Hiomr2JasmineGtRepairError(
            "--work-root must not be inside the integration output root"
        )
    targets = _generated_vcf_paths(integrated_root)
    staging = work_root / f"dayoa-jasmine-biallelic-gt-{uuid.uuid4().hex}"
    patched_root = staging / "patched"
    backup_root = staging / "backup"
    rows: list[dict[str, Any]] = []
    try:
        for target in targets:
            relative = target.relative_to(integrated_root)
            plain = patched_root / relative.with_suffix("").with_suffix(".vcf")
            staged_vcf = patched_root / relative
            counts = _rewrite_vcf(target, plain)
            _compress_and_index(plain, staged_vcf)
            rows.append(
                {
                    "relative_vcf": str(relative),
                    "old_vcf_sha256": None,
                    "old_tbi_sha256": None,
                    **counts,
                    "staged_vcf": staged_vcf,
                    "staged_tbi": Path(str(staged_vcf) + ".tbi"),
                }
            )

        for target in targets:
            relative = target.relative_to(integrated_root)
            backup_vcf = backup_root / relative
            backup_vcf.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, backup_vcf)
            shutil.copy2(
                Path(str(target) + ".tbi"), Path(str(backup_vcf) + ".tbi")
            )

        try:
            for target, row in zip(targets, rows, strict=True):
                _atomic_copy_replace(row["staged_vcf"], target)
                _atomic_copy_replace(row["staged_tbi"], Path(str(target) + ".tbi"))
                row["new_vcf_sha256"] = None
                row["new_tbi_sha256"] = None
        except Exception:
            for target in targets:
                backup_vcf = backup_root / target.relative_to(integrated_root)
                backup_tbi = Path(str(backup_vcf) + ".tbi")
                if backup_vcf.is_file() and backup_tbi.is_file():
                    _atomic_copy_replace(backup_vcf, target)
                    _atomic_copy_replace(backup_tbi, Path(str(target) + ".tbi"))
            raise

        public_rows = [
            {key: value for key, value in row.items() if not key.startswith("staged_")}
            for row in rows
        ]
        payload = {
            "schema": REPAIR_SCHEMA,
            "status": "SUCCESS",
            "integrated_root": str(integrated_root),
            "file_count": len(public_rows),
            "record_count": sum(row["record_count"] for row in public_rows),
            "changed_record_count": sum(
                row["changed_record_count"] for row in public_rows
            ),
            "changed_genotype_count": sum(
                row["changed_genotype_count"] for row in public_rows
            ),
            "files": public_rows,
        }
        _json_write(receipt_path, payload)
        return payload
    except Hiomr2JasmineGtRepairError:
        raise
    except Exception as exc:
        raise Hiomr2JasmineGtRepairError(str(exc)) from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--integrated-root", required=True, type=Path)
    parser.add_argument("--work-root", required=True, type=Path)
    parser.add_argument("--receipt", required=True, type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = repair_integrated_vcfs(
            args.integrated_root, args.work_root, args.receipt
        )
    except Hiomr2JasmineGtRepairError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
