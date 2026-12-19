"""Quarantine canonical failed HIOMR2 receipts and their failed artifacts."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from daylily_omics_analysis.hiomr2_component_status import (
    COMPONENT_SCHEMA,
    Hiomr2ComponentStatusError,
    load_component_receipt,
)

PRUNE_SCHEMA = "dayoa.pruned_failed_components/1.0"
EXCLUDED_PARTS = frozenset(("deliveries", "reports", ".dayoa_agent"))


class FailedComponentPruningError(RuntimeError):
    """Raised before mutation when the failed-component set is unsafe."""


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _atomic_json(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(dict(payload), handle, indent=2, sort_keys=True, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _within(path: Path, root: Path, label: str) -> Path:
    candidate = path.resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise FailedComponentPruningError(
            f"{label} escapes the active results tree: {candidate}"
        ) from exc
    return candidate


def canonical_receipts(results_root: Path) -> tuple[Path, ...]:
    """Return only producer receipts, excluding package/report copies."""

    root = results_root.resolve()
    if results_root.is_symlink() or not root.is_dir():
        raise FailedComponentPruningError(
            f"results root must be a materialized directory: {results_root}"
        )
    receipts = []
    for path in root.rglob("*component-status.json"):
        relative = path.relative_to(root)
        if EXCLUDED_PARTS.intersection(relative.parts):
            continue
        if path.is_symlink() or not path.is_file():
            raise FailedComponentPruningError(
                f"canonical receipt candidate is not a regular file: {path}"
            )
        receipts.append(path.resolve())
    return tuple(sorted(receipts))


def _stats_failed_result_roots(
    receipt_path: Path,
    receipt: Mapping[str, object],
    results_root: Path,
) -> tuple[Path, ...]:
    index_artifacts = [
        artifact
        for artifact in receipt["artifacts"]  # type: ignore[index]
        if artifact["role"] == "vcf_statistics_index"  # type: ignore[index]
    ]
    if len(index_artifacts) != 1:
        raise FailedComponentPruningError(
            f"failed vcf_statistics receipt requires one index: {receipt_path}"
        )
    index_path = _within(
        Path(str(index_artifacts[0]["path"])),  # type: ignore[index]
        results_root,
        "vcf_statistics index",
    )
    if index_path.is_symlink() or not index_path.is_file():
        raise FailedComponentPruningError(
            f"vcf_statistics index is missing or unsafe: {index_path}"
        )
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FailedComponentPruningError(
            f"cannot parse vcf_statistics index: {index_path}"
        ) from exc
    rows = index.get("results") if isinstance(index, dict) else None
    if not isinstance(rows, list):
        raise FailedComponentPruningError(
            f"vcf_statistics index has no result matrix: {index_path}"
        )
    roots: list[Path] = []
    seen_roles: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise FailedComponentPruningError(
                f"vcf_statistics result row is malformed: {index_path}"
            )
        role = str(row.get("callset_role") or "")
        if not role or role in seen_roles or "/" in role or role in {".", ".."}:
            raise FailedComponentPruningError(
                f"vcf_statistics result role is unsafe or duplicated: {role!r}"
            )
        seen_roles.add(role)
        if row.get("status") == "FAIL" or row.get("upstream_status") == "FAIL":
            result_root = _within(
                index_path.parent / "results" / role,
                results_root,
                "failed vcf_statistics result root",
            )
            if result_root.is_symlink() or not result_root.is_dir():
                raise FailedComponentPruningError(
                    f"failed statistics result root is missing or unsafe: {result_root}"
                )
            roots.append(result_root)
    return tuple(roots)


def plan_prune(
    analysis_root: Path,
    *,
    expected_failure_count: int | None = None,
) -> dict[str, object]:
    root = analysis_root.resolve()
    if analysis_root.is_symlink() or not root.is_dir():
        raise FailedComponentPruningError(
            f"analysis root must be a materialized directory: {analysis_root}"
        )
    results_root = root / "daylily-omics-analysis" / "results" / "day"
    receipts = canonical_receipts(results_root)
    failures: list[tuple[Path, dict[str, object]]] = []
    identities: set[tuple[str, str, str]] = set()
    for path in receipts:
        try:
            receipt = load_component_receipt(path, validate_artifacts=False)
        except Hiomr2ComponentStatusError as exc:
            raise FailedComponentPruningError(str(exc)) from exc
        identity = (
            str(receipt["analysis_unit_uid"]),
            str(receipt["sample_id"]),
            str(receipt["component_id"]),
        )
        if identity in identities:
            raise FailedComponentPruningError(
                f"duplicate canonical component identity: {identity!r}"
            )
        identities.add(identity)
        if receipt["status"] == "FAIL":
            failures.append((path, receipt))
    if expected_failure_count is not None and len(failures) != expected_failure_count:
        raise FailedComponentPruningError(
            "canonical failure count changed: "
            f"expected={expected_failure_count}, observed={len(failures)}"
        )

    move_sources: list[Path] = []
    failure_rows: list[dict[str, object]] = []
    for receipt_path, receipt in failures:
        sources = [receipt_path]
        component_id = str(receipt["component_id"])
        if component_id == "vcf_statistics":
            index = next(
                Path(str(artifact["path"]))
                for artifact in receipt["artifacts"]  # type: ignore[index]
                if artifact["role"] == "vcf_statistics_index"  # type: ignore[index]
            )
            sources.append(_within(index, results_root, "vcf_statistics index"))
            sources.extend(_stats_failed_result_roots(receipt_path, receipt, results_root))
        else:
            for artifact in receipt["artifacts"]:  # type: ignore[index]
                sources.append(
                    _within(
                        Path(str(artifact["path"])),  # type: ignore[index]
                        results_root,
                        f"{component_id} failed artifact",
                    )
                )
        for source in sources:
            if source.is_symlink() or not source.exists():
                raise FailedComponentPruningError(
                    f"planned quarantine source is missing or unsafe: {source}"
                )
        move_sources.extend(sources)
        failure_rows.append(
            {
                "analysis_unit_uid": receipt["analysis_unit_uid"],
                "sample_id": receipt["sample_id"],
                "component_id": component_id,
                "receipt": str(receipt_path),
                "reason_code": receipt["reason"]["code"],  # type: ignore[index]
                "sources": [str(source) for source in sources],
            }
        )

    unique_sources: list[Path] = []
    seen: set[Path] = set()
    for source in move_sources:
        canonical = source.resolve()
        if canonical in seen:
            raise FailedComponentPruningError(
                f"duplicate quarantine source across failure receipts: {canonical}"
            )
        seen.add(canonical)
        unique_sources.append(canonical)
    return {
        "schema": PRUNE_SCHEMA,
        "analysis_root": str(root),
        "results_root": str(results_root.resolve()),
        "canonical_receipt_count": len(receipts),
        "canonical_failure_count": len(failures),
        "failures": failure_rows,
        "move_sources": [str(source) for source in unique_sources],
    }


def execute_prune(
    analysis_root: Path,
    *,
    expected_failure_count: int | None = None,
) -> dict[str, object]:
    plan = plan_prune(analysis_root)
    root = Path(str(plan["analysis_root"]))
    results_root = Path(str(plan["results_root"]))
    observed_failure_count = int(plan["canonical_failure_count"])
    if (
        expected_failure_count is not None
        and observed_failure_count != expected_failure_count
    ):
        prior_exact_prune = False
        if observed_failure_count == 0:
            manifests_root = root / ".dayoa_agent" / "pruned_failures"
            for manifest_path in sorted(manifests_root.glob("*/manifest.json")):
                try:
                    prior = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    raise FailedComponentPruningError(
                        f"cannot validate prior prune manifest {manifest_path}: {exc}"
                    ) from exc
                if (
                    prior.get("schema") == PRUNE_SCHEMA
                    and prior.get("status") == "SUCCEEDED"
                    and prior.get("analysis_root") == str(root)
                    and prior.get("canonical_failure_count") == expected_failure_count
                ):
                    prior_exact_prune = True
                    break
        if not prior_exact_prune:
            raise FailedComponentPruningError(
                "canonical failure count changed: "
                f"expected={expected_failure_count}, observed={observed_failure_count}"
            )
    operation_id = f"{_utc_stamp()}-{uuid.uuid4().hex[:12]}"
    operation_root = root / ".dayoa_agent" / "pruned_failures" / operation_id
    quarantine_root = operation_root / "quarantine"
    manifest_path = operation_root / "manifest.json"
    move_rows = []
    for source_text in plan["move_sources"]:  # type: ignore[union-attr]
        source = Path(str(source_text))
        relative = source.relative_to(results_root)
        destination = quarantine_root / relative
        if destination.exists() or destination.is_symlink():
            raise FailedComponentPruningError(
                f"quarantine destination already exists: {destination}"
            )
        move_rows.append(
            {"source": str(source), "destination": str(destination), "status": "PLANNED"}
        )
    manifest = {
        **plan,
        "operation_id": operation_id,
        "status": "PLANNED",
        "moves": move_rows,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _atomic_json(manifest_path, manifest)
    try:
        for row in move_rows:
            source = Path(str(row["source"]))
            destination = Path(str(row["destination"]))
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(destination))
            row["status"] = "QUARANTINED"
            _atomic_json(manifest_path, manifest)
    except Exception:
        manifest["status"] = "PARTIAL_FAILURE"
        _atomic_json(manifest_path, manifest)
        raise
    manifest["status"] = "SUCCEEDED"
    _atomic_json(manifest_path, manifest)
    return manifest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analysis-root", type=Path, required=True)
    parser.add_argument("--expected-failure-count", type=int)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = execute_prune(
            args.analysis_root,
            expected_failure_count=args.expected_failure_count,
        )
    except FailedComponentPruningError as exc:
        raise SystemExit(f"ERROR: {exc}") from exc
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
