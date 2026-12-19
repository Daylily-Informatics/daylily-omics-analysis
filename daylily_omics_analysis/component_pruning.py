"""Plan and quarantine receipt- and rule-scoped recoverable components."""

from __future__ import annotations

import base64
import csv
import hashlib
import json
import os
import re
import shutil
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path

from daylily_omics_analysis.failed_component_pruning import (
    FailedComponentPruningError,
    canonical_receipts,
)
from daylily_omics_analysis.hiomr2_component_status import (
    Hiomr2ComponentStatusError,
    load_component_receipt,
)

PRUNE_SCHEMA = "dayoa.pruned_components/2.0"
ALLOWED_RECEIPT_STATUSES = frozenset(("FAIL", "NO_CALL"))
RULE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SUMMARY_REQUIRED_COLUMNS = frozenset(("output_file", "rule"))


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
    root = root.resolve()
    lexical = Path(os.path.abspath(path))
    try:
        relative = lexical.relative_to(root)
    except ValueError as exc:
        raise FailedComponentPruningError(
            f"{label} escapes the active results tree: {lexical}"
        ) from exc
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise FailedComponentPruningError(f"{label} uses a symlink: {current}")
    candidate = lexical.resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise FailedComponentPruningError(
            f"{label} resolves outside the active results tree: {candidate}"
        ) from exc
    return candidate


def parse_rule_csv(value: str) -> tuple[str, ...]:
    """Parse one strict comma-separated exact-rule list."""

    if not value or value != value.strip() or any(char.isspace() for char in value):
        raise FailedComponentPruningError(
            "--prune-zero-len-components requires a non-empty comma-separated "
            "rule list without whitespace"
        )
    rules = value.split(",")
    if any(not RULE_NAME_RE.fullmatch(rule) for rule in rules):
        raise FailedComponentPruningError(
            f"zero-length prune rule list contains an invalid rule name: {value!r}"
        )
    if len(set(rules)) != len(rules):
        raise FailedComponentPruningError(
            f"zero-length prune rule list contains a duplicate: {value!r}"
        )
    return tuple(rules)


def _load_summary(path: Path) -> tuple[dict[str, str], ...]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size <= 0:
        raise FailedComponentPruningError(
            f"Snakemake summary must be a non-empty regular file: {path}"
        )
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            if reader.fieldnames is None or not SUMMARY_REQUIRED_COLUMNS.issubset(
                reader.fieldnames
            ):
                raise FailedComponentPruningError(
                    f"Snakemake summary has an invalid header: {path}"
                )
            rows = tuple(dict(row) for row in reader)
    except (OSError, UnicodeError, csv.Error) as exc:
        raise FailedComponentPruningError(
            f"cannot read Snakemake summary {path}: {exc}"
        ) from exc
    if not rows:
        raise FailedComponentPruningError(f"Snakemake summary has no rows: {path}")
    return rows


def _metadata_path(checkout: Path, output_text: str) -> Path:
    raw = Path(output_text)
    candidates = [output_text]
    if raw.is_absolute():
        try:
            candidates.append(str(raw.resolve().relative_to(checkout)))
        except ValueError:
            pass
    for candidate in dict.fromkeys(candidates):
        encoded = base64.urlsafe_b64encode(candidate.encode("utf-8")).decode("ascii")
        path = checkout / ".snakemake" / "metadata" / encoded
        if path.is_file() and not path.is_symlink():
            return path
    raise FailedComponentPruningError(
        f"existing rule output lacks safe Snakemake metadata: {output_text}"
    )


def _load_metadata(checkout: Path, output_text: str, rule: str) -> dict[str, object]:
    path = _metadata_path(checkout, output_text)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FailedComponentPruningError(
            f"cannot parse Snakemake metadata {path}: {exc}"
        ) from exc
    if (
        not isinstance(payload, dict)
        or payload.get("rule") != rule
        or isinstance(payload.get("job_hash"), bool)
        or not isinstance(payload.get("job_hash"), (int, str))
        or str(payload.get("job_hash")) == ""
    ):
        raise FailedComponentPruningError(
            f"Snakemake metadata rule/job identity mismatch: {path}"
        )
    return payload


def _stats_selected_result_roots(
    receipt_path: Path,
    receipt: Mapping[str, object],
    results_root: Path,
    statuses: frozenset[str],
) -> tuple[Path, ...]:
    artifacts = receipt["artifacts"]  # type: ignore[index]
    indexes = [
        artifact
        for artifact in artifacts
        if artifact["role"] == "vcf_statistics_index"  # type: ignore[index]
    ]
    if len(indexes) != 1:
        raise FailedComponentPruningError(
            f"selected vcf_statistics receipt requires one index: {receipt_path}"
        )
    index_path = _within(
        Path(str(indexes[0]["path"])),  # type: ignore[index]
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
        if row.get("status") in statuses or row.get("upstream_status") in statuses:
            result_root = _within(
                index_path.parent / "results" / role,
                results_root,
                "selected vcf_statistics result root",
            )
            if result_root.is_symlink() or not result_root.is_dir():
                raise FailedComponentPruningError(
                    f"selected statistics result root is missing or unsafe: {result_root}"
                )
            roots.append(result_root)
    return tuple(roots)


def _receipt_selection(
    results_root: Path,
    statuses: frozenset[str],
) -> tuple[list[dict[str, object]], list[tuple[Path, str]]]:
    selected_rows: list[dict[str, object]] = []
    sources: list[tuple[Path, str]] = []
    identities: set[tuple[str, str, str]] = set()
    for receipt_path in canonical_receipts(results_root):
        try:
            receipt = load_component_receipt(receipt_path, validate_artifacts=False)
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
        status = str(receipt["status"])
        if status not in statuses:
            continue
        component_id = str(receipt["component_id"])
        selected_sources = [receipt_path.resolve()]
        if component_id == "vcf_statistics":
            index = next(
                Path(str(artifact["path"]))
                for artifact in receipt["artifacts"]  # type: ignore[index]
                if artifact["role"] == "vcf_statistics_index"  # type: ignore[index]
            )
            selected_sources.append(
                _within(index, results_root, "vcf_statistics index")
            )
            selected_sources.extend(
                _stats_selected_result_roots(
                    receipt_path, receipt, results_root, statuses
                )
            )
        else:
            for artifact in receipt["artifacts"]:  # type: ignore[index]
                selected_sources.append(
                    _within(
                        Path(str(artifact["path"])),  # type: ignore[index]
                        results_root,
                        f"{component_id} selected artifact",
                    )
                )
        for source in selected_sources:
            if source.is_symlink() or not source.exists():
                raise FailedComponentPruningError(
                    f"planned quarantine source is missing or unsafe: {source}"
                )
            sources.append((source.resolve(), f"receipt_status:{status}"))
        selected_rows.append(
            {
                "analysis_unit_uid": receipt["analysis_unit_uid"],
                "sample_id": receipt["sample_id"],
                "component_id": component_id,
                "status": status,
                "receipt": str(receipt_path.resolve()),
                "sources": [str(source) for source in selected_sources],
            }
        )
    return selected_rows, sources


def _zero_length_selection(
    checkout: Path,
    results_root: Path,
    rules: tuple[str, ...],
    summary_path: Path | None,
) -> tuple[list[dict[str, object]], list[tuple[Path, str]]]:
    if not rules:
        return [], []
    if summary_path is None:
        raise FailedComponentPruningError(
            "zero-length rule pruning requires a Snakemake summary"
        )
    summary = _load_summary(summary_path)
    rows_by_rule = {rule: [] for rule in rules}
    for row in summary:
        rule = str(row.get("rule") or "")
        if rule in rows_by_rule:
            rows_by_rule[rule].append(row)
    absent = [rule for rule, rows in rows_by_rule.items() if not rows]
    if absent:
        raise FailedComponentPruningError(
            "zero-length prune rules are unknown or absent from the requested target DAG: "
            + ",".join(absent)
        )

    groups: dict[tuple[str, str], list[dict[str, object]]] = {}
    for rule, rows in rows_by_rule.items():
        for row in rows:
            output_text = str(row.get("output_file") or "")
            if not output_text:
                raise FailedComponentPruningError(
                    f"Snakemake summary has a blank output for rule {rule}"
                )
            output = Path(output_text)
            if not output.is_absolute():
                output = checkout / output
            output = _within(output, results_root, f"{rule} output")
            if not output.exists():
                continue
            if output.is_symlink():
                raise FailedComponentPruningError(
                    f"rule output may not be a symlink: {output}"
                )
            if not output.is_file() and not output.is_dir():
                raise FailedComponentPruningError(
                    f"rule output is not a regular file or directory: {output}"
                )
            metadata = _load_metadata(checkout, output_text, rule)
            key = (rule, str(metadata["job_hash"]))
            groups.setdefault(key, []).append(
                {
                    "path": output,
                    "kind": "directory" if output.is_dir() else "file",
                    "size_bytes": output.stat().st_size if output.is_file() else None,
                    "metadata": str(_metadata_path(checkout, output_text)),
                }
            )

    selected_jobs: list[dict[str, object]] = []
    sources: list[tuple[Path, str]] = []
    for (rule, job_hash), outputs in sorted(groups.items()):
        outputs.sort(key=lambda row: str(row["path"]))
        file_outputs = [row for row in outputs if row["kind"] == "file"]
        if not file_outputs:
            raise FailedComponentPruningError(
                f"zero-length rule job has directory-only outputs: {rule}:{job_hash}"
            )
        triggers = [row for row in file_outputs if row["size_bytes"] == 0]
        if not triggers:
            continue
        selected_jobs.append(
            {
                "rule": rule,
                "job_hash": job_hash,
                # Snakemake persistence v7 records the concrete job hash but
                # not the source wildcard mapping. Preserve a deterministic
                # concrete identity without inventing wildcard values.
                "wildcards": {"_snakemake_job_hash": job_hash},
                "triggering_zero_length_outputs": [
                    str(row["path"]) for row in triggers
                ],
                "outputs": [str(row["path"]) for row in outputs],
            }
        )
        for row in outputs:
            sources.append(
                (Path(str(row["path"])), f"zero_length_rule:{rule}:{job_hash}")
            )
    return selected_jobs, sources


def _stable_plan_digest(plan: Mapping[str, object]) -> str:
    encoded = json.dumps(
        dict(plan), sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _path_state(path: Path) -> dict[str, object]:
    """Freeze enough materialized state for dry/live drift detection."""

    if path.is_symlink():
        raise FailedComponentPruningError(
            f"selected source may not be a symlink: {path}"
        )
    if path.is_file():
        stat = path.stat()
        return {
            "kind": "file",
            "size_bytes": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
        }
    if not path.is_dir():
        raise FailedComponentPruningError(
            f"selected source is not a regular file or directory: {path}"
        )
    entries: list[dict[str, object]] = []
    for entry in sorted(path.rglob("*")):
        if entry.is_symlink():
            raise FailedComponentPruningError(
                f"selected directory contains a symlink: {entry}"
            )
        relative = str(entry.relative_to(path))
        stat = entry.stat()
        if entry.is_file():
            entries.append(
                {
                    "path": relative,
                    "kind": "file",
                    "size_bytes": stat.st_size,
                    "mtime_ns": stat.st_mtime_ns,
                }
            )
        elif entry.is_dir():
            entries.append(
                {"path": relative, "kind": "directory", "mtime_ns": stat.st_mtime_ns}
            )
        else:
            raise FailedComponentPruningError(
                f"selected directory contains an unsafe filesystem entry: {entry}"
            )
    return {"kind": "directory", "entries": entries}


def plan_component_prune(
    analysis_root: Path,
    *,
    receipt_statuses: Sequence[str] = (),
    zero_rules: Sequence[str] = (),
    snakemake_summary: Path | None = None,
    expected_failure_count: int | None = None,
    expected_no_call_count: int | None = None,
) -> dict[str, object]:
    root = analysis_root.resolve()
    if analysis_root.is_symlink() or not root.is_dir():
        raise FailedComponentPruningError(
            f"analysis root must be a materialized directory: {analysis_root}"
        )
    checkout = root / "daylily-omics-analysis"
    results_root = checkout / "results" / "day"
    if not checkout.is_dir() or not results_root.is_dir():
        raise FailedComponentPruningError(
            f"analysis checkout/results tree is missing under {root}"
        )
    statuses = frozenset(receipt_statuses)
    if not statuses.issubset(ALLOWED_RECEIPT_STATUSES):
        raise FailedComponentPruningError(
            f"unsupported receipt prune statuses: {sorted(statuses)}"
        )
    rules = tuple(zero_rules)
    if len(set(rules)) != len(rules) or any(
        RULE_NAME_RE.fullmatch(rule) is None for rule in rules
    ):
        raise FailedComponentPruningError("zero-length prune rules are invalid")
    if not statuses and not rules:
        raise FailedComponentPruningError(
            "at least one component prune mode is required"
        )

    receipt_rows, receipt_sources = _receipt_selection(results_root, statuses)
    status_counts = {
        status: sum(row["status"] == status for row in receipt_rows)
        for status in sorted(statuses)
    }
    if (
        expected_failure_count is not None
        and status_counts.get("FAIL", 0) != expected_failure_count
    ):
        raise FailedComponentPruningError(
            "canonical failure count changed: "
            f"expected={expected_failure_count}, observed={status_counts.get('FAIL', 0)}"
        )
    if (
        expected_no_call_count is not None
        and status_counts.get("NO_CALL", 0) != expected_no_call_count
    ):
        raise FailedComponentPruningError(
            "canonical no-call count changed: "
            f"expected={expected_no_call_count}, observed={status_counts.get('NO_CALL', 0)}"
        )
    zero_jobs, zero_sources = _zero_length_selection(
        checkout, results_root, rules, snakemake_summary
    )

    source_reasons: dict[Path, list[str]] = {}
    for source, reason in (*receipt_sources, *zero_sources):
        canonical = source.resolve()
        source_reasons.setdefault(canonical, []).append(reason)
    ordered_sources = sorted(source_reasons)
    for index, source in enumerate(ordered_sources):
        for other in ordered_sources[index + 1 :]:
            if source in other.parents or other in source.parents:
                raise FailedComponentPruningError(
                    f"selected quarantine paths overlap: {source} and {other}"
                )

    plan: dict[str, object] = {
        "schema": PRUNE_SCHEMA,
        "analysis_root": str(root),
        "checkout": str(checkout.resolve()),
        "results_root": str(results_root.resolve()),
        "receipt_statuses": sorted(statuses),
        "zero_length_rules": list(rules),
        "receipt_status_counts": status_counts,
        "selected_receipt_count": len(receipt_rows),
        "selected_receipts": receipt_rows,
        "selected_zero_length_job_count": len(zero_jobs),
        "selected_zero_length_jobs": zero_jobs,
        "selected_source_count": len(ordered_sources),
        "move_sources": [
            {
                "source": str(source),
                "reasons": sorted(set(source_reasons[source])),
                "state": _path_state(source),
            }
            for source in ordered_sources
        ],
    }
    plan["plan_digest_sha256"] = _stable_plan_digest(plan)
    return plan


def execute_component_prune(
    analysis_root: Path,
    *,
    expected_plan_sha256: str,
    receipt_statuses: Sequence[str] = (),
    zero_rules: Sequence[str] = (),
    snakemake_summary: Path | None = None,
    expected_failure_count: int | None = None,
    expected_no_call_count: int | None = None,
) -> dict[str, object]:
    if not re.fullmatch(r"[0-9a-f]{64}", expected_plan_sha256):
        raise FailedComponentPruningError(
            "live component pruning requires a lowercase SHA-256 dry-plan digest"
        )
    try:
        plan = plan_component_prune(
            analysis_root,
            receipt_statuses=receipt_statuses,
            zero_rules=zero_rules,
            snakemake_summary=snakemake_summary,
            expected_failure_count=expected_failure_count,
            expected_no_call_count=expected_no_call_count,
        )
    except FailedComponentPruningError:
        # A controller can repeat its exact live command after a successful
        # quarantine. Recognize only the safe empty-current-plan case and only
        # when a completed manifest proves the reviewed digest and same modes.
        current = plan_component_prune(
            analysis_root,
            receipt_statuses=receipt_statuses,
            zero_rules=zero_rules,
            snakemake_summary=snakemake_summary,
        )
        root = Path(str(current["analysis_root"]))
        if int(current["selected_source_count"]) != 0:
            raise
        manifests_root = root / ".dayoa_agent" / "pruned_components"
        for path in sorted(manifests_root.glob("*/manifest.json")):
            try:
                prior = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise FailedComponentPruningError(
                    f"cannot validate prior component-prune manifest {path}: {exc}"
                ) from exc
            if (
                isinstance(prior, dict)
                and prior.get("schema") == PRUNE_SCHEMA
                and prior.get("status") == "SUCCEEDED"
                and prior.get("analysis_root") == str(root)
                and prior.get("plan_digest_sha256") == expected_plan_sha256
                and prior.get("receipt_statuses") == sorted(receipt_statuses)
                and prior.get("zero_length_rules") == list(zero_rules)
            ):
                return {**prior, "repeat_status": "ALREADY_QUARANTINED"}
        raise
    observed = str(plan["plan_digest_sha256"])
    if observed != expected_plan_sha256:
        if int(plan["selected_source_count"]) == 0:
            root = Path(str(plan["analysis_root"]))
            manifests_root = root / ".dayoa_agent" / "pruned_components"
            for path in sorted(manifests_root.glob("*/manifest.json")):
                try:
                    prior = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                    raise FailedComponentPruningError(
                        f"cannot validate prior component-prune manifest {path}: {exc}"
                    ) from exc
                if (
                    isinstance(prior, dict)
                    and prior.get("schema") == PRUNE_SCHEMA
                    and prior.get("status") == "SUCCEEDED"
                    and prior.get("analysis_root") == str(root)
                    and prior.get("plan_digest_sha256") == expected_plan_sha256
                    and prior.get("receipt_statuses") == sorted(receipt_statuses)
                    and prior.get("zero_length_rules") == list(zero_rules)
                ):
                    return {**prior, "repeat_status": "ALREADY_QUARANTINED"}
        raise FailedComponentPruningError(
            f"component prune plan changed: expected={expected_plan_sha256}, observed={observed}"
        )
    root = Path(str(plan["analysis_root"]))
    results_root = Path(str(plan["results_root"]))
    operation_id = f"{_utc_stamp()}-{uuid.uuid4().hex[:12]}"
    operation_root = root / ".dayoa_agent" / "pruned_components" / operation_id
    quarantine_root = operation_root / "quarantine"
    manifest_path = operation_root / "manifest.json"
    moves: list[dict[str, object]] = []
    for item in plan["move_sources"]:  # type: ignore[union-attr]
        source = Path(str(item["source"]))  # type: ignore[index]
        relative = source.relative_to(results_root)
        destination = quarantine_root / relative
        if destination.exists() or destination.is_symlink():
            raise FailedComponentPruningError(
                f"quarantine destination already exists: {destination}"
            )
        moves.append(
            {
                **item,  # type: ignore[arg-type]
                "destination": str(destination),
                "status": "PLANNED",
            }
        )
    manifest: dict[str, object] = {
        **plan,
        "operation_id": operation_id,
        "status": "PLANNED",
        "moves": moves,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _atomic_json(manifest_path, manifest)
    try:
        for row in moves:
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
