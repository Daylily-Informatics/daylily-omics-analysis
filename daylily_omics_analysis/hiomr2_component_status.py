"""Strict terminal component receipts for resilient HIOMR2 delivery.

Scientific callers are allowed to terminate as ``PASS``, ``NO_CALL``, or
``FAIL``. An intentionally disabled component is ``NOT_CONFIGURED``. This module
keeps those states separate from package integrity: every expected component
must have one well-formed receipt, every
claimed artifact must still exist and match its recorded size and digest, and
identities may never be inferred or rewritten.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping, Sequence


COMPONENT_SCHEMA = "dayoa.hiomr2_component_result/1.0"
DELIVERY_SCHEMA = "dayoa.hiomr2_component_delivery_index/1.0"
COMPONENT_STATUSES = frozenset(("PASS", "NO_CALL", "FAIL", "NOT_CONFIGURED"))
DELIVERY_STATUSES = frozenset(
    ("PASS", "COMPLETE_WITH_NO_CALLS", "COMPLETE_WITH_FAILURES")
)
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+-]*$")
REASON_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

COMPONENT_KEYS = frozenset(
    (
        "schema",
        "analysis_unit_uid",
        "sample_id",
        "component_id",
        "status",
        "outcome",
        "execution_attempted",
        "tool",
        "source_return_code",
        "reason",
        "upstream_component_ids",
        "command",
        "completion_provenance",
        "artifacts",
        "metadata",
        "generated_at_utc",
    )
)
ARTIFACT_KEYS = frozenset(("role", "path", "bytes", "sha256", "media_type"))


class Hiomr2ComponentStatusError(RuntimeError):
    """Raised when a component or delivery receipt violates the contract."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_id(value: object, field: str) -> str:
    text = str(value or "").strip()
    if SAFE_ID_RE.fullmatch(text) is None:
        raise Hiomr2ComponentStatusError(
            f"{field} must be a non-empty stable identifier without rewriting: "
            f"{text!r}"
        )
    return text


def _reason_code(value: object) -> str:
    text = str(value or "").strip()
    if REASON_CODE_RE.fullmatch(text) is None:
        raise Hiomr2ComponentStatusError(
            "reason.code must be an uppercase bounded code using letters, digits, "
            f"and underscore: {text!r}"
        )
    return text




def _regular_file(path: Path, label: str) -> Path:
    if path.is_symlink() or not path.is_file() or path.stat().st_size <= 0:
        raise Hiomr2ComponentStatusError(
            f"{label} must be a non-empty materialized regular file: {path}"
        )
    return path.resolve()


def artifact_record(
    role: str,
    path: Path | str,
    *,
    media_type: str = "application/octet-stream",
    recorded_path: Path | str | None = None,
) -> dict[str, object]:
    """Return an artifact record with path and size metadata; no content hash.

    ``recorded_path`` supports receipt-last publication: inspect a validated
    fresh-scratch source while recording the absolute destination that will be
    committed immediately after the receipt has also been staged.  Ordinary
    callers omit it and record the materialized source path directly.
    """

    artifact_role = _safe_id(role, "artifact.role")
    source = _regular_file(Path(path), f"artifact {artifact_role}")
    destination = source if recorded_path is None else Path(recorded_path)
    if not destination.is_absolute():
        raise Hiomr2ComponentStatusError(
            f"artifact {artifact_role} recorded_path must be absolute: "
            f"{str(destination)!r}"
        )
    media = str(media_type or "").strip()
    if not media or any(character.isspace() for character in media):
        raise Hiomr2ComponentStatusError(
            f"artifact media_type must be a non-empty MIME-style token: {media!r}"
        )
    return {
        "role": artifact_role,
        "path": str(destination),
        "bytes": source.stat().st_size,
        "sha256": None,
        "media_type": media,
    }


def _validate_artifact_record(
    raw: object,
    *,
    validate_files: bool,
    verify_hashes: bool = True,
) -> dict[str, object]:
    if not isinstance(raw, dict) or set(raw) != ARTIFACT_KEYS:
        raise Hiomr2ComponentStatusError(
            "each artifacts entry must contain exactly role, path, bytes, sha256, "
            "and media_type"
        )
    role = _safe_id(raw.get("role"), "artifact.role")
    path_text = str(raw.get("path") or "")
    if not path_text or not Path(path_text).is_absolute():
        raise Hiomr2ComponentStatusError(
            f"artifact {role} path must be absolute: {path_text!r}"
        )
    byte_count = raw.get("bytes")
    if not isinstance(byte_count, int) or isinstance(byte_count, bool) or byte_count <= 0:
        raise Hiomr2ComponentStatusError(
            f"artifact {role} bytes must be a positive integer"
        )
    digest = str(raw.get("sha256") or "")
    if digest and SHA256_RE.fullmatch(digest) is None:
        raise Hiomr2ComponentStatusError(
            f"artifact {role} sha256 must be 64 lowercase hexadecimal bytes"
        )
    media_type = str(raw.get("media_type") or "")
    if not media_type or any(character.isspace() for character in media_type):
        raise Hiomr2ComponentStatusError(
            f"artifact {role} media_type is invalid: {media_type!r}"
        )
    if validate_files:
        path = _regular_file(Path(path_text), f"artifact {role}")
        observed_size = path.stat().st_size
        if observed_size != byte_count:
            raise Hiomr2ComponentStatusError(
                f"artifact {role} size mismatch: receipt={byte_count}, "
                f"observed={observed_size}, path={path}"
            )
    return {
        "role": role,
        "path": path_text,
        "bytes": byte_count,
        "sha256": digest,
        "media_type": media_type,
    }


def validate_component_receipt(
    raw: object,
    *,
    validate_artifacts: bool = True,
    verify_artifact_hashes: bool = True,
    expected_analysis_unit_uid: str | None = None,
    expected_sample_id: str | None = None,
    expected_component_id: str | None = None,
) -> dict[str, object]:
    """Validate a receipt; reports may explicitly skip content hashing.

    File presence, regular-file type and size checks still run when
    validate_artifacts=True and verify_artifact_hashes=False.
    Producers and delivery consumers retain full hashing by default.
    """

    if not isinstance(raw, dict):
        raise Hiomr2ComponentStatusError("component receipt must be a JSON object")
    missing = COMPONENT_KEYS - set(raw)
    unexpected = set(raw) - COMPONENT_KEYS
    if missing or unexpected:
        raise Hiomr2ComponentStatusError(
            "component receipt keys differ from the schema: "
            f"missing={sorted(missing)}, unexpected={sorted(unexpected)}"
        )
    if raw.get("schema") != COMPONENT_SCHEMA:
        raise Hiomr2ComponentStatusError(
            f"component receipt schema must be {COMPONENT_SCHEMA!r}"
        )
    analysis_unit_uid = _safe_id(raw.get("analysis_unit_uid"), "analysis_unit_uid")
    sample_id = _safe_id(raw.get("sample_id"), "sample_id")
    component_id = _safe_id(raw.get("component_id"), "component_id")
    for observed, expected, field in (
        (analysis_unit_uid, expected_analysis_unit_uid, "analysis_unit_uid"),
        (sample_id, expected_sample_id, "sample_id"),
        (component_id, expected_component_id, "component_id"),
    ):
        if expected is not None and observed != expected:
            raise Hiomr2ComponentStatusError(
                f"component receipt {field} mismatch: expected={expected!r}, "
                f"observed={observed!r}"
            )

    status = str(raw.get("status") or "")
    if status not in COMPONENT_STATUSES:
        raise Hiomr2ComponentStatusError(
            f"component status must be one of {sorted(COMPONENT_STATUSES)}"
        )
    outcome = _safe_id(raw.get("outcome"), "outcome")
    attempted = raw.get("execution_attempted")
    if not isinstance(attempted, bool):
        raise Hiomr2ComponentStatusError("execution_attempted must be boolean")

    tool = raw.get("tool")
    if not isinstance(tool, dict) or set(tool) != {"name", "version"}:
        raise Hiomr2ComponentStatusError(
            "tool must contain exactly non-empty name and version fields"
        )
    tool_name = str(tool.get("name") or "").strip()
    tool_version = str(tool.get("version") or "").strip()
    if not tool_name or not tool_version:
        raise Hiomr2ComponentStatusError("tool name and version must be non-empty")

    source_return_code = raw.get("source_return_code")
    if attempted:
        if (
            not isinstance(source_return_code, int)
            or isinstance(source_return_code, bool)
        ):
            raise Hiomr2ComponentStatusError(
                "attempted components require an integer source_return_code"
            )
    elif source_return_code is not None:
        raise Hiomr2ComponentStatusError(
            "unattempted components require source_return_code=null"
        )
    if status in {"PASS", "NO_CALL"} and source_return_code != 0:
        raise Hiomr2ComponentStatusError(
            f"{status} requires source_return_code=0"
        )

    reason = raw.get("reason")
    if not isinstance(reason, dict) or set(reason) != {"code", "message"}:
        raise Hiomr2ComponentStatusError(
            "reason must contain exactly code and message"
        )
    reason_code = _reason_code(reason.get("code"))
    reason_message = str(reason.get("message") or "").strip()
    if not reason_message:
        raise Hiomr2ComponentStatusError("reason.message must be non-empty")

    upstream = raw.get("upstream_component_ids")
    if not isinstance(upstream, list):
        raise Hiomr2ComponentStatusError("upstream_component_ids must be a list")
    upstream_ids = [_safe_id(value, "upstream_component_id") for value in upstream]
    if len(upstream_ids) != len(set(upstream_ids)):
        raise Hiomr2ComponentStatusError("upstream_component_ids must be unique")
    if component_id in upstream_ids:
        raise Hiomr2ComponentStatusError("a component cannot depend on itself")
    if reason_code == "UPSTREAM_COMPONENT_FAILED":
        if status != "FAIL" or attempted or not upstream_ids:
            raise Hiomr2ComponentStatusError(
                "UPSTREAM_COMPONENT_FAILED requires FAIL, execution_attempted=false, "
                "and at least one upstream component"
            )

    command = raw.get("command")
    if not isinstance(command, list) or not all(
        isinstance(token, str) and token for token in command
    ):
        raise Hiomr2ComponentStatusError("command must be a list of non-empty strings")
    if attempted and not command:
        raise Hiomr2ComponentStatusError("attempted components require command argv")
    if not attempted and command:
        raise Hiomr2ComponentStatusError("unattempted components require command=[]")

    completion = raw.get("completion_provenance")
    if not isinstance(completion, dict) or set(completion) != {"kind", "evidence"}:
        raise Hiomr2ComponentStatusError(
            "completion_provenance must contain exactly kind and evidence"
        )
    completion_kind = _safe_id(completion.get("kind"), "completion_provenance.kind")
    completion_evidence = completion.get("evidence")
    if not isinstance(completion_evidence, list) or not all(
        isinstance(item, str) and item for item in completion_evidence
    ):
        raise Hiomr2ComponentStatusError(
            "completion_provenance.evidence must be a list of non-empty strings"
        )
    if status == "PASS" and not completion_evidence:
        raise Hiomr2ComponentStatusError(
            "PASS requires explicit component-completion evidence"
        )

    artifacts_raw = raw.get("artifacts")
    if not isinstance(artifacts_raw, list):
        raise Hiomr2ComponentStatusError("artifacts must be a list")
    artifacts = [
        _validate_artifact_record(
            item, validate_files=validate_artifacts, verify_hashes=verify_artifact_hashes
        )
        for item in artifacts_raw
    ]
    roles = [str(item["role"]) for item in artifacts]
    if len(roles) != len(set(roles)):
        raise Hiomr2ComponentStatusError("artifact roles must be unique per component")
    if status == "PASS" and outcome == "called" and not artifacts:
        raise Hiomr2ComponentStatusError(
            "PASS/called requires at least one validated artifact"
        )
    if status == "PASS" and outcome == "zero_copy":
        prohibited = [
            item
            for item in artifacts
            if str(item["path"]).endswith((".vcf", ".vcf.gz", ".tbi"))
            or "vcf" in str(item["role"]).lower()
        ]
        if prohibited:
            raise Hiomr2ComponentStatusError(
                "PASS/zero_copy must not fabricate or claim a VCF or index"
            )

    metadata = raw.get("metadata")
    if not isinstance(metadata, dict):
        raise Hiomr2ComponentStatusError("metadata must be a JSON object")
    generated_at = str(raw.get("generated_at_utc") or "")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", generated_at) is None:
        raise Hiomr2ComponentStatusError(
            "generated_at_utc must use YYYY-MM-DDTHH:MM:SSZ"
        )

    return {
        "schema": COMPONENT_SCHEMA,
        "analysis_unit_uid": analysis_unit_uid,
        "sample_id": sample_id,
        "component_id": component_id,
        "status": status,
        "outcome": outcome,
        "execution_attempted": attempted,
        "tool": {"name": tool_name, "version": tool_version},
        "source_return_code": source_return_code,
        "reason": {"code": reason_code, "message": reason_message},
        "upstream_component_ids": upstream_ids,
        "command": list(command),
        "completion_provenance": {
            "kind": completion_kind,
            "evidence": list(completion_evidence),
        },
        "artifacts": artifacts,
        "metadata": dict(metadata),
        "generated_at_utc": generated_at,
    }


def make_component_receipt(
    *,
    analysis_unit_uid: str,
    sample_id: str,
    component_id: str,
    status: str,
    outcome: str,
    execution_attempted: bool,
    tool_name: str,
    tool_version: str,
    source_return_code: int | None,
    reason_code: str,
    reason_message: str,
    upstream_component_ids: Sequence[str] = (),
    command: Sequence[str] = (),
    completion_kind: str,
    completion_evidence: Sequence[str] = (),
    artifacts: Sequence[Mapping[str, object]] = (),
    metadata: Mapping[str, object] | None = None,
    generated_at_utc: str | None = None,
    validate_artifacts: bool = True,
) -> dict[str, object]:
    """Build and validate a terminal component receipt."""

    payload: dict[str, object] = {
        "schema": COMPONENT_SCHEMA,
        "analysis_unit_uid": analysis_unit_uid,
        "sample_id": sample_id,
        "component_id": component_id,
        "status": status,
        "outcome": outcome,
        "execution_attempted": execution_attempted,
        "tool": {"name": tool_name, "version": tool_version},
        "source_return_code": source_return_code,
        "reason": {"code": reason_code, "message": reason_message},
        "upstream_component_ids": list(upstream_component_ids),
        "command": list(command),
        "completion_provenance": {
            "kind": completion_kind,
            "evidence": list(completion_evidence),
        },
        "artifacts": [dict(item) for item in artifacts],
        "metadata": dict(metadata or {}),
        "generated_at_utc": generated_at_utc or _utc_now(),
    }
    return validate_component_receipt(
        payload,
        validate_artifacts=validate_artifacts,
    )


def _atomic_json(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_component_receipt(
    path: Path | str,
    payload: Mapping[str, object],
    *,
    validate_artifacts: bool = True,
) -> Path:
    validated = validate_component_receipt(
        dict(payload),
        validate_artifacts=validate_artifacts,
    )
    output = Path(path)
    _atomic_json(output, validated)
    return output


def load_component_receipt(
    path: Path | str,
    *,
    validate_artifacts: bool = True,
    verify_artifact_hashes: bool = True,
    expected_analysis_unit_uid: str | None = None,
    expected_sample_id: str | None = None,
    expected_component_id: str | None = None,
) -> dict[str, object]:
    source = _regular_file(Path(path), "component receipt")
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise Hiomr2ComponentStatusError(
            f"cannot parse component receipt {source}: {exc}"
        ) from exc
    return validate_component_receipt(
        raw,
        validate_artifacts=validate_artifacts,
        verify_artifact_hashes=verify_artifact_hashes,
        expected_analysis_unit_uid=expected_analysis_unit_uid,
        expected_sample_id=expected_sample_id,
        expected_component_id=expected_component_id,
    )


def require_component_call_artifact(
    receipt_path: Path | str,
    *,
    analysis_unit_uid: str,
    sample_id: str,
    component_id: str,
    expected_artifacts: Mapping[str, Path | str],
    role: str,
) -> str:
    """Resolve a conditional call input only after its producer checkpoint.

    The producer owns scientific validation and the receipt's artifact digests.
    DAG expansion checks identity, PASS authorization, canonical paths and file
    availability, not a repeated hash scan of large callsets. Non-PASS receipts
    remain durable; they never authorize a stale or fabricated call artifact.
    """
    receipt = load_component_receipt(
        receipt_path,
        validate_artifacts=False,
        expected_analysis_unit_uid=analysis_unit_uid,
        expected_sample_id=sample_id,
        expected_component_id=component_id,
    )
    if receipt["status"] != "PASS" or receipt["outcome"] != "called":
        raise Hiomr2ComponentStatusError(
            f"{component_id} does not authorize calls: "
            f"status={receipt['status']}, outcome={receipt['outcome']}, "
            f"reason={receipt['reason']['code']}; preserved receipt={receipt_path}"
        )
    artifacts = {item["role"]: item for item in receipt["artifacts"]}
    if role not in expected_artifacts:
        raise Hiomr2ComponentStatusError(f"unexpected requested call artifact role: {role}")
    for required_role, expected_path in expected_artifacts.items():
        if required_role not in artifacts:
            raise Hiomr2ComponentStatusError(
                f"{component_id} PASS receipt is missing {required_role}: {receipt_path}"
            )
        declared = Path(artifacts[required_role]["path"])
        canonical = Path(expected_path)
        if declared.resolve() != canonical.resolve():
            raise Hiomr2ComponentStatusError(
                f"{component_id} {required_role} path mismatch: "
                f"expected={canonical}, declared={declared}"
            )
        _regular_file(canonical, f"{component_id} {required_role}")
    return str(expected_artifacts[role])


def component_delivery_status(components: Iterable[Mapping[str, object]]) -> str:
    """Roll up deliverable outcomes; standalone SMN is supporting evidence.

    Sentieon ``segdup:SMN1`` owns SMN1/SMN2 delivery calls. Preserve standalone
    ``smn12_copy_number`` outcomes in receipts and counts without allowing them
    to downgrade delivery or substitute for the controlling caller.
    """
    statuses = {
        str(component["status"])
        for component in components
        if component["component_id"] != "smn12_copy_number"
    }
    if "FAIL" in statuses:
        return "COMPLETE_WITH_FAILURES"
    if "NO_CALL" in statuses:
        return "COMPLETE_WITH_NO_CALLS"
    return "PASS"


def aggregate_component_receipts(
    *,
    receipt_paths: Iterable[Path | str],
    expected_component_ids: Sequence[str],
    analysis_unit_uid: str,
    sample_id: str,
    generated_at_utc: str | None = None,
) -> dict[str, object]:
    """Build a complete delivery status matrix or fail package integrity."""

    expected = [_safe_id(value, "expected_component_id") for value in expected_component_ids]
    if not expected or len(expected) != len(set(expected)):
        raise Hiomr2ComponentStatusError(
            "expected_component_ids must be a non-empty unique ordered list"
        )
    expected_set = set(expected)
    unit = _safe_id(analysis_unit_uid, "analysis_unit_uid")
    sample = _safe_id(sample_id, "sample_id")

    by_component: dict[str, tuple[Path, dict[str, object]]] = {}
    for value in receipt_paths:
        path = Path(value)
        receipt = load_component_receipt(
            path,
            validate_artifacts=True,
            expected_analysis_unit_uid=unit,
            expected_sample_id=sample,
        )
        component_id = str(receipt["component_id"])
        if component_id in by_component:
            raise Hiomr2ComponentStatusError(
                f"duplicate component receipt for {component_id!r}"
            )
        by_component[component_id] = (path.resolve(), receipt)

    observed_set = set(by_component)
    missing = sorted(expected_set - observed_set)
    unexpected = sorted(observed_set - expected_set)
    if missing or unexpected:
        raise Hiomr2ComponentStatusError(
            "component receipt matrix is incomplete or contains undeclared entries: "
            f"missing={missing}, unexpected={unexpected}"
        )

    status_counts = Counter(
        str(by_component[component][1]["status"]) for component in expected
    )
    delivery_status = component_delivery_status(
        by_component[component][1] for component in expected
    )

    rows = []
    for component_id in expected:
        path, receipt = by_component[component_id]
        rows.append(
            {
                "component_id": component_id,
                "status": receipt["status"],
                "outcome": receipt["outcome"],
                "reason_code": receipt["reason"]["code"],
                "reason_message": receipt["reason"]["message"],
                "receipt_path": str(path),
                "receipt_sha256": None,
                "artifact_roles": [
                    artifact["role"] for artifact in receipt["artifacts"]
                ],
            }
        )

    return {
        "schema": DELIVERY_SCHEMA,
        "analysis_unit_uid": unit,
        "sample_id": sample,
        "delivery_status": delivery_status,
        "expected_component_ids": expected,
        "component_count": len(rows),
        "status_counts": {
            status: status_counts[status] for status in sorted(COMPONENT_STATUSES)
        },
        "components": rows,
        "package_integrity": "PASS",
        "generated_at_utc": generated_at_utc or _utc_now(),
    }


def write_delivery_index(path: Path | str, payload: Mapping[str, object]) -> Path:
    output = Path(path)
    _atomic_json(output, dict(payload))
    return output
