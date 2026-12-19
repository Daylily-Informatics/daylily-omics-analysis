"""Translate one analytical Truvari terminal record into a delivery receipt."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from daylily_omics_analysis.truvari_profiles import resolve_profile

from daylily_omics_analysis.hiomr2_component_status import (
    Hiomr2ComponentStatusError,
    artifact_record,
    load_component_receipt,
    make_component_receipt,
    write_component_receipt,
)


class Hiomr2TruvariComponentStatusError(RuntimeError):
    """Raised when a Truvari result cannot be represented truthfully."""


def _file(path: Path, label: str) -> Path:
    if path.is_symlink() or not path.is_file() or path.stat().st_size <= 0:
        raise Hiomr2TruvariComponentStatusError(
            f"{label} must be a non-empty regular file: {path}"
        )
    return path.resolve()


def create_receipt(
    *,
    query_root: Path,
    output: Path,
    analysis_unit_uid: str,
    sample_id: str,
    query_name: str,
) -> dict[str, object]:
    root = query_root.resolve()
    terminal_path = _file(root / "terminal_receipt.json", "Truvari terminal receipt")
    parameters_path = _file(root / "parameters.json", "Truvari parameters")
    execution_log = _file(root / "truvari.log", "Truvari execution log")
    try:
        terminal = json.loads(terminal_path.read_text(encoding="utf-8"))
        parameters = json.loads(parameters_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise Hiomr2TruvariComponentStatusError(
            f"cannot parse Truvari terminal or parameters record in {root}: {exc}"
        ) from exc
    if not isinstance(terminal, dict) or not isinstance(parameters, dict):
        raise Hiomr2TruvariComponentStatusError(
            "Truvari terminal receipt and parameters must be JSON objects"
        )
    if (
        parameters.get("query_sample") != analysis_unit_uid
        or parameters.get("sample_id") != sample_id
    ):
        raise Hiomr2TruvariComponentStatusError(
            "Truvari parameters identity does not match the analysis unit/sample"
        )
    if terminal.get("query_name") != query_name:
        raise Hiomr2TruvariComponentStatusError(
            "Truvari terminal receipt query_name does not match the requested query"
        )
    if terminal.get("query_sample") != analysis_unit_uid:
        raise Hiomr2TruvariComponentStatusError(
            "Truvari terminal receipt query_sample does not match the analysis unit"
        )
    attempted_command = terminal.get("attempted_command")
    if not isinstance(attempted_command, list) or not all(
        isinstance(token, str) and token for token in attempted_command
    ):
        raise Hiomr2TruvariComponentStatusError(
            "Truvari terminal receipt attempted_command is malformed"
        )
    attempted = bool(attempted_command)
    try:
        profile = resolve_profile(terminal.get("profile"), query_name)
    except ValueError as exc:
        raise Hiomr2TruvariComponentStatusError(str(exc)) from exc
    if (
        profile.name not in root.parts
        or terminal.get("parameters") != profile.parameters()
        or parameters.get("profile") != profile.name
        or parameters.get("parameters") != profile.parameters()
    ):
        raise Hiomr2TruvariComponentStatusError("Truvari profile path/receipt/parameters mismatch")
    if attempted and attempted_command[-len(profile.arguments()):] != list(profile.arguments()):
        raise Hiomr2TruvariComponentStatusError("Truvari command does not match the recorded profile")
    exit_code = terminal.get("exit_code")
    if attempted and (not isinstance(exit_code, int) or isinstance(exit_code, bool)):
        raise Hiomr2TruvariComponentStatusError(
            "attempted Truvari terminal receipt requires an integer exit_code"
        )
    if not attempted:
        exit_code = None

    artifacts = [
        artifact_record("terminal_receipt", terminal_path),
        artifact_record("parameters", parameters_path),
        artifact_record("execution_log", execution_log),
    ]
    terminal_status = str(terminal.get("status") or "")
    upstream_component_ids: tuple[str, ...] = ()
    upstream_metadata: dict[str, object] = {}
    if terminal_status == "SUCCESS":
        refined = terminal.get("profile") == "nist_b_refined_dup_to_ins_v1"
        summary = _file(root / "truvari" / ("refine.variant_summary.json" if refined else "summary.json"), "Truvari summary")
        native_log = _file(root / "truvari" / "log.txt", "Truvari native log")
        benchmark_exclusions = _file(
            root / ("preparation/receipt.json" if refined else "benchmark_exclusions.tsv"), "Truvari preparation/exclusion receipt"
        )
        artifacts.extend(
            (
                artifact_record("summary", summary),
                artifact_record("native_log", native_log),
                artifact_record("benchmark_exclusions", benchmark_exclusions),
            )
        )
        status = "PASS"
        outcome = "called"
        reason_code = "CALLED"
        reason_message = f"Truvari {query_name} benchmark completed and validated"
        completion_evidence = ("terminal_status=SUCCESS", "summary_and_log_validated")
        source_return_code = 0
    elif terminal_status == "EMPTY_DOMAIN":
        status, outcome = "NO_CALL", "no_call"
        reason_code, reason_message = "EMPTY_EVALUATION_DOMAIN", terminal["reason"]
        completion_evidence = ("terminal_status=EMPTY_DOMAIN",)
        source_return_code = None
    elif terminal_status == "DIAGNOSTIC_FAILED":
        status = "FAIL"
        outcome = "benchmark_failed" if attempted else "not_attempted"
        reason_code = "CALLER_NONZERO_EXIT" if attempted else "BENCHMARK_NOT_ATTEMPTED"
        reason_message = str(terminal.get("error") or "Truvari benchmark failed").strip()
        if not reason_message:
            reason_message = "Truvari benchmark failed without an error message"
        completion_evidence = ("terminal_status=DIAGNOSTIC_FAILED",)
        source_return_code = int(exit_code) if attempted else None
        if attempted and source_return_code == 0:
            source_return_code = 1
        upstream_path_value = terminal.get("upstream_component_receipt")
        if not attempted and upstream_path_value and terminal.get("upstream_component_status") != "PASS":
            upstream_path = Path(str(upstream_path_value)).resolve()
            expected_component = str(
                parameters.get("upstream_component_id")
                or terminal.get("upstream_component_id")
                or ""
            ).strip()
            if not expected_component:
                raise Hiomr2TruvariComponentStatusError(
                    "non-attempted Truvari terminal receipt omits upstream_component_id"
                )
            try:
                upstream = load_component_receipt(
                    upstream_path,
                    validate_artifacts=True,
                    expected_analysis_unit_uid=analysis_unit_uid,
                    expected_sample_id=sample_id,
                    expected_component_id=expected_component,
                )
            except Hiomr2ComponentStatusError as exc:
                raise Hiomr2TruvariComponentStatusError(str(exc)) from exc
            terminal_upstream_status = str(
                terminal.get("upstream_component_status") or ""
            )
            if terminal_upstream_status != upstream["status"]:
                raise Hiomr2TruvariComponentStatusError(
                    "Truvari terminal upstream status differs from its component receipt"
                )
            if upstream["status"] == "PASS":
                raise Hiomr2TruvariComponentStatusError(
                    "non-attempted Truvari benchmark cannot cite a PASS upstream receipt"
                )
            upstream_component_ids = (expected_component,)
            reason_code = "UPSTREAM_COMPONENT_FAILED"
            reason_message = (
                f"upstream {expected_component} status={upstream['status']} "
                f"reason={upstream['reason']['code']}: {reason_message}"
            )
            upstream_metadata = {
                "upstream_component_receipt": str(upstream_path),
                "upstream_component_status": upstream["status"],
                "upstream_component_reason_code": upstream["reason"]["code"],
            }
    else:
        raise Hiomr2TruvariComponentStatusError(
            f"unsupported Truvari terminal status: {terminal_status!r}"
        )

    payload = make_component_receipt(
        analysis_unit_uid=analysis_unit_uid,
        sample_id=sample_id,
        component_id=f"truvari:{query_name}:" + terminal["assessment"]["assessment_id"],
        status=status,
        outcome=outcome,
        execution_attempted=attempted,
        tool_name="truvari",
        tool_version="not_observed",
        source_return_code=source_return_code,
        reason_code=reason_code,
        reason_message=reason_message,
        command=attempted_command,
        upstream_component_ids=upstream_component_ids,
        completion_kind="truvari_terminal_receipt_validation",
        completion_evidence=completion_evidence,
        artifacts=artifacts,
        metadata={
            "query_name": query_name,
            "assessment": terminal["assessment"],
            "profile": profile.name,
            "profile_status": profile.status,
            "parameters": profile.parameters(),
            "terminal_status": terminal_status,
            **upstream_metadata,
        },
    )
    write_component_receipt(output, payload)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--query-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--analysis-unit-uid", required=True)
    parser.add_argument("--sample-id", required=True)
    parser.add_argument("--query-name", required=True)
    args = parser.parse_args(argv)
    create_receipt(
        query_root=args.query_root,
        output=args.output,
        analysis_unit_uid=args.analysis_unit_uid,
        sample_id=args.sample_id,
        query_name=args.query_name,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
