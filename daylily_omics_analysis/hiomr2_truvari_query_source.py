"""Gate and publish a receipt-backed tagged TrusSV benchmark query."""

from __future__ import annotations

import argparse
import json
import os
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

from daylily_omics_analysis.hiomr2_component_status import (
    Hiomr2ComponentStatusError,
    artifact_record,
    load_component_receipt,
    make_component_receipt,
    write_component_receipt,
)

GATE_SCHEMA = "dayoa.hiomr2_tagged_trussv_query_gate/1.0"
COMPONENT_ID = "tagged_trussv_query_source"


class Hiomr2TruvariQuerySourceError(RuntimeError):
    """Raised when the tagged TrusSV query source contract is invalid."""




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


def _component_paths(values: Sequence[str]) -> list[tuple[str, Path]]:
    parsed: list[tuple[str, Path]] = []
    for value in values:
        component_id, separator, raw_path = value.partition("=")
        if not separator or not component_id or not raw_path:
            raise Hiomr2TruvariQuerySourceError(
                "--upstream-receipt must be COMPONENT_ID=PATH"
            )
        if any(existing == component_id for existing, _path in parsed):
            raise Hiomr2TruvariQuerySourceError(
                f"duplicate upstream component: {component_id!r}"
            )
        parsed.append((component_id, Path(raw_path).resolve()))
    expected = ("sniffles2", "slim_longreadsv_normalization", "tiddit")
    if tuple(component for component, _path in parsed) != expected:
        raise Hiomr2TruvariQuerySourceError(
            f"upstream components must use exact order {expected!r}"
        )
    return parsed


def create_gate(
    *,
    upstream_receipts: Sequence[str],
    output: Path,
    analysis_unit_uid: str,
    sample_id: str,
) -> dict[str, object]:
    upstream = []
    for component_id, path in _component_paths(upstream_receipts):
        try:
            receipt = load_component_receipt(
                path,
                validate_artifacts=True,
                expected_analysis_unit_uid=analysis_unit_uid,
                expected_sample_id=sample_id,
                expected_component_id=component_id,
            )
        except Hiomr2ComponentStatusError as exc:
            raise Hiomr2TruvariQuerySourceError(str(exc)) from exc
        upstream.append(
            {
                "component_id": component_id,
                "receipt": str(path),
                "receipt_sha256": None,
                "status": receipt["status"],
                "reason_code": receipt["reason"]["code"],
                "reason_message": receipt["reason"]["message"],
            }
        )
    failed = [item for item in upstream if item["status"] != "PASS"]
    payload: dict[str, object] = {
        "schema": GATE_SCHEMA,
        "analysis_unit_uid": analysis_unit_uid,
        "sample_id": sample_id,
        "status": "FAIL" if failed else "PASS",
        "upstream": upstream,
    }
    _atomic_json(output, payload)
    return payload


def load_gate(
    path: Path, *, analysis_unit_uid: str, sample_id: str
) -> dict[str, object]:
    source = path.resolve()
    if source.is_symlink() or not source.is_file() or source.stat().st_size <= 0:
        raise Hiomr2TruvariQuerySourceError(
            f"tagged TrusSV query gate must be a non-empty regular file: {source}"
        )
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise Hiomr2TruvariQuerySourceError(f"cannot parse query gate: {source}") from exc
    if not isinstance(payload, dict) or set(payload) != {
        "schema",
        "analysis_unit_uid",
        "sample_id",
        "status",
        "upstream",
    }:
        raise Hiomr2TruvariQuerySourceError("tagged TrusSV query gate fields differ")
    if (
        payload["schema"] != GATE_SCHEMA
        or payload["analysis_unit_uid"] != analysis_unit_uid
        or payload["sample_id"] != sample_id
        or payload["status"] not in {"PASS", "FAIL"}
    ):
        raise Hiomr2TruvariQuerySourceError(
            "tagged TrusSV query gate identity or status is invalid"
        )
    upstream = payload["upstream"]
    if not isinstance(upstream, list) or len(upstream) != 3:
        raise Hiomr2TruvariQuerySourceError(
            "tagged TrusSV query gate requires three upstream components"
        )
    for item in upstream:
        if not isinstance(item, dict):
            raise Hiomr2TruvariQuerySourceError("query gate upstream rows must be objects")
        receipt_path = Path(str(item.get("receipt") or "")).resolve()
        try:
            receipt = load_component_receipt(
                receipt_path,
                validate_artifacts=True,
                expected_analysis_unit_uid=analysis_unit_uid,
                expected_sample_id=sample_id,
                expected_component_id=str(item.get("component_id") or ""),
            )
        except Hiomr2ComponentStatusError as exc:
            raise Hiomr2TruvariQuerySourceError(str(exc)) from exc
        if (
            receipt["status"] != item.get("status")
            or receipt["reason"]["code"] != item.get("reason_code")
        ):
            raise Hiomr2TruvariQuerySourceError(
                "query gate upstream status differs from its receipt"
            )
    observed = "PASS" if all(item["status"] == "PASS" for item in upstream) else "FAIL"
    if payload["status"] != observed:
        raise Hiomr2TruvariQuerySourceError(
            "query gate status differs from the upstream receipt states"
        )
    return payload


def publish_receipt(
    *,
    gate_path: Path,
    output: Path,
    analysis_unit_uid: str,
    sample_id: str,
    query_vcf: Path,
    query_tbi: Path,
) -> dict[str, object]:
    gate = load_gate(
        gate_path, analysis_unit_uid=analysis_unit_uid, sample_id=sample_id
    )
    upstream = gate["upstream"]
    upstream_ids = tuple(str(item["component_id"]) for item in upstream)
    artifacts = ()
    if gate["status"] == "PASS":
        if (
            query_vcf.is_symlink()
            or query_tbi.is_symlink()
            or not query_vcf.is_file()
            or not query_tbi.is_file()
            or query_vcf.stat().st_size <= 0
            or query_tbi.stat().st_size <= 0
        ):
            raise Hiomr2TruvariQuerySourceError(
                "PASS tagged TrusSV gate requires its VCF and index"
            )
        status = "PASS"
        outcome = "called"
        reason_code = "CALLED"
        reason_message = "Tagged TrusSV query VCF and index validated"
        artifacts = (
            artifact_record("query_vcf", query_vcf),
            artifact_record("query_vcf_index", query_tbi),
        )
    else:
        status = "FAIL"
        outcome = "not_attempted"
        reason_code = "UPSTREAM_COMPONENT_FAILED"
        failures = [
            f"{item['component_id']}={item['status']}:{item['reason_code']}"
            for item in upstream
            if item["status"] != "PASS"
        ]
        reason_message = "Tagged TrusSV query unavailable: " + ", ".join(failures)
    payload = make_component_receipt(
        analysis_unit_uid=analysis_unit_uid,
        sample_id=sample_id,
        component_id=COMPONENT_ID,
        status=status,
        outcome=outcome,
        execution_attempted=gate["status"] == "PASS",
        tool_name="DayOA tagged TrusSV query gate",
        tool_version="1.0",
        source_return_code=0 if status == "PASS" else None,
        reason_code=reason_code,
        reason_message=reason_message,
        upstream_component_ids=upstream_ids,
        command=(
            ("dayoa-tagged-trussv-query-source", "publish")
            if status == "PASS"
            else ()
        ),
        completion_kind="upstream_receipt_gate_and_artifact_validation",
        completion_evidence=(f"gate_status={gate['status']}",),
        artifacts=artifacts,
        metadata={"gate": str(gate_path.resolve()), "upstream": upstream},
    )
    write_component_receipt(output, payload)
    return payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    gate = subparsers.add_parser("gate")
    gate.add_argument("--upstream-receipt", action="append", required=True)
    gate.add_argument("--output", type=Path, required=True)
    publish = subparsers.add_parser("publish")
    publish.add_argument("--gate", type=Path, required=True)
    publish.add_argument("--query-vcf", type=Path, required=True)
    publish.add_argument("--query-tbi", type=Path, required=True)
    publish.add_argument("--output", type=Path, required=True)
    for command in (gate, publish):
        command.add_argument("--analysis-unit-uid", required=True)
        command.add_argument("--sample-id", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "gate":
        payload = create_gate(
            upstream_receipts=args.upstream_receipt,
            output=args.output,
            analysis_unit_uid=args.analysis_unit_uid,
            sample_id=args.sample_id,
        )
    else:
        payload = publish_receipt(
            gate_path=args.gate,
            output=args.output,
            analysis_unit_uid=args.analysis_unit_uid,
            sample_id=args.sample_id,
            query_vcf=args.query_vcf,
            query_tbi=args.query_tbi,
        )
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
