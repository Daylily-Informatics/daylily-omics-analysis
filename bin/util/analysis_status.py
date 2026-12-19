#!/usr/bin/env python3
"""Maintain the durable, clone-resident DayOA execution-status record.

This helper intentionally uses only the Python standard library because it
runs before and after the workflow environment is fully available.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import uuid
from typing import Any, Iterator


SCHEMA_VERSION = "daylily.analysis_status.v2"
STATUS_FILENAME = "status.json"
ORIGINS = frozenset({"dyec_controller", "direct_day_run"})
MODES = frozenset({"dry_run", "live", "unknown"})
RUN_STATES = frozenset({"not_started", "running", "succeeded", "failed"})
ATTEMPT_STATES = frozenset({"running", "succeeded", "failed"})


class StatusError(ValueError):
    """Raised when a status record violates its explicit v2 contract."""


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def _string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise StatusError(f"{label} must be a non-empty string")
    return value


def _timestamp(value: Any, label: str) -> str:
    return _string(value, label)


def _exit_code(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise StatusError(f"{label} must be an integer")
    return value


def _argv(value: Any, label: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise StatusError(f"{label} must be a non-empty argv array")
    if any(not isinstance(item, str) or not item for item in value):
        raise StatusError(f"{label} must contain only non-empty strings")
    return value


def _require_exact_keys(payload: dict[str, Any], keys: set[str], label: str) -> None:
    actual = set(payload)
    if actual != keys:
        unexpected = ", ".join(sorted(actual.difference(keys))) or "none"
        missing = ", ".join(sorted(keys.difference(actual))) or "none"
        raise StatusError(f"{label} has unexpected keys ({unexpected}) or missing keys ({missing})")


def _validate_child(payload: Any, *, label: str, log_fields: bool = False) -> None:
    if not isinstance(payload, dict):
        raise StatusError(f"{label} must be an object")
    keys = {"state", "argv", "started_at", "completed_at", "exit_code"}
    if log_fields:
        keys.update({"log_path", "log_attribution"})
    _require_exact_keys(payload, keys, label)
    state = payload["state"]
    if state not in RUN_STATES:
        raise StatusError(f"{label}.state is invalid")
    argv = payload["argv"]
    started_at = payload["started_at"]
    completed_at = payload["completed_at"]
    exit_code = payload["exit_code"]
    if state == "not_started":
        if any(value is not None for value in (argv, started_at, completed_at, exit_code)):
            raise StatusError(f"{label} not_started state must not carry execution data")
    elif state == "running":
        _argv(argv, f"{label}.argv")
        _timestamp(started_at, f"{label}.started_at")
        if completed_at is not None or exit_code is not None:
            raise StatusError(f"{label} running state must not carry terminal data")
    else:
        _argv(argv, f"{label}.argv")
        _timestamp(started_at, f"{label}.started_at")
        _timestamp(completed_at, f"{label}.completed_at")
        code = _exit_code(exit_code, f"{label}.exit_code")
        if (state == "succeeded") != (code == 0):
            raise StatusError(f"{label}.state does not match its exit code")
    if log_fields:
        log_path = payload["log_path"]
        log_attribution = payload["log_attribution"]
        if log_path is not None:
            _string(log_path, f"{label}.log_path")
        if log_attribution is not None:
            _string(log_attribution, f"{label}.log_attribution")
        if log_path is not None and log_attribution is None:
            raise StatusError(f"{label}.log_path requires log attribution")


def _validate_controller(payload: Any) -> None:
    if not isinstance(payload, dict):
        raise StatusError("controller must be an object")
    _require_exact_keys(
        payload,
        {
            "state",
            "session_name",
            "pid",
            "command",
            "started_at",
            "completed_at",
            "exit_code",
        },
        "controller",
    )
    state = payload["state"]
    if state not in {"running", "succeeded", "failed"}:
        raise StatusError("controller.state is invalid")
    _string(payload["session_name"], "controller.session_name")
    if isinstance(payload["pid"], bool) or not isinstance(payload["pid"], int) or payload["pid"] < 1:
        raise StatusError("controller.pid must be a positive integer")
    _string(payload["command"], "controller.command")
    _timestamp(payload["started_at"], "controller.started_at")
    if state == "running":
        if payload["completed_at"] is not None or payload["exit_code"] is not None:
            raise StatusError("running controller must not carry terminal data")
        return
    _timestamp(payload["completed_at"], "controller.completed_at")
    code = _exit_code(payload["exit_code"], "controller.exit_code")
    if (state == "succeeded") != (code == 0):
        raise StatusError("controller.state does not match its exit code")


def _validate_attempt(payload: Any, expected_sequence: int, seen_ids: set[str]) -> None:
    if not isinstance(payload, dict):
        raise StatusError("attempt must be an object")
    _require_exact_keys(
        payload,
        {
            "attempt_id",
            "sequence",
            "origin",
            "mode",
            "requested_command",
            "started_at",
            "completed_at",
            "state",
            "controller",
            "day_run",
            "snakemake",
        },
        "attempt",
    )
    attempt_id = _string(payload["attempt_id"], "attempt.attempt_id")
    try:
        uuid.UUID(attempt_id)
    except (ValueError, AttributeError) as exc:
        raise StatusError("attempt.attempt_id must be a UUID") from exc
    if attempt_id in seen_ids:
        raise StatusError("attempt.attempt_id is duplicated")
    seen_ids.add(attempt_id)
    if payload["sequence"] != expected_sequence:
        raise StatusError("attempt.sequence must be monotonically increasing from one")
    if payload["origin"] not in ORIGINS:
        raise StatusError("attempt.origin is invalid")
    if payload["mode"] not in MODES:
        raise StatusError("attempt.mode is invalid")
    _string(payload["requested_command"], "attempt.requested_command")
    _timestamp(payload["started_at"], "attempt.started_at")
    state = payload["state"]
    if state not in ATTEMPT_STATES:
        raise StatusError("attempt.state is invalid")
    if state == "running":
        if payload["completed_at"] is not None:
            raise StatusError("running attempt must not have completed_at")
    else:
        _timestamp(payload["completed_at"], "attempt.completed_at")

    controller = payload["controller"]
    if payload["origin"] == "dyec_controller":
        _validate_controller(controller)
        if state != "running" and controller["state"] != state:
            raise StatusError("terminal DYEC attempt must match controller state")
    elif controller is not None:
        raise StatusError("direct_day_run attempt must not have a controller object")
    _validate_child(payload["day_run"], label="day_run")
    _validate_child(payload["snakemake"], label="snakemake", log_fields=True)
    if payload["origin"] == "direct_day_run" and state != "running":
        if payload["day_run"]["state"] != state:
            raise StatusError("terminal direct attempt must match day_run state")


def validate_status(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise StatusError("status payload must be an object")
    _require_exact_keys(payload, {"schema_version", "analysis", "updated_at", "attempts"}, "status")
    if payload["schema_version"] != SCHEMA_VERSION:
        raise StatusError(f"unsupported status schema: {payload['schema_version']!r}")
    analysis = payload["analysis"]
    if not isinstance(analysis, dict):
        raise StatusError("analysis must be an object")
    _require_exact_keys(analysis, {"analysis_root", "repo_path", "created_at"}, "analysis")
    _string(analysis["analysis_root"], "analysis.analysis_root")
    _string(analysis["repo_path"], "analysis.repo_path")
    _timestamp(analysis["created_at"], "analysis.created_at")
    _timestamp(payload["updated_at"], "updated_at")
    attempts = payload["attempts"]
    if not isinstance(attempts, list):
        raise StatusError("attempts must be an array")
    seen_ids: set[str] = set()
    for sequence, attempt in enumerate(attempts, start=1):
        _validate_attempt(attempt, sequence, seen_ids)
    return payload


def _canonical_paths(status_path: str, repo_path: str, analysis_root: str) -> tuple[Path, Path, Path]:
    status = Path(status_path).expanduser().resolve(strict=False)
    repo = Path(repo_path).expanduser().resolve(strict=False)
    root = Path(analysis_root).expanduser().resolve(strict=False)
    if repo.name != "daylily-omics-analysis":
        raise StatusError("repo_path must name the DayOA clone")
    if repo.parent != root:
        raise StatusError("analysis_root must be the direct parent of repo_path")
    if status != repo / STATUS_FILENAME:
        raise StatusError("status_path must be the clone-root status.json")
    if status.is_symlink():
        raise StatusError("status_path must not be a symlink")
    return status, repo, root


@contextlib.contextmanager
def _locked_status(status_path: Path) -> Iterator[None]:
    runtime_dir = status_path.parent / ".dyec"
    runtime_dir.mkdir(mode=0o700, exist_ok=True)
    lock_path = runtime_dir / "status.json.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _load_status(status_path: Path) -> dict[str, Any] | None:
    if not status_path.exists():
        return None
    if status_path.is_symlink():
        raise StatusError("status_path must not be a symlink")
    try:
        payload = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StatusError(f"cannot read status payload: {exc}") from exc
    return validate_status(payload)


def _new_status(*, repo_path: Path, analysis_root: Path) -> dict[str, Any]:
    timestamp = _now()
    return {
        "schema_version": SCHEMA_VERSION,
        "analysis": {
            "analysis_root": str(analysis_root),
            "repo_path": str(repo_path),
            "created_at": timestamp,
        },
        "updated_at": timestamp,
        "attempts": [],
    }


def _validate_identity(payload: dict[str, Any], *, repo_path: Path, analysis_root: Path) -> None:
    analysis = payload["analysis"]
    if analysis["repo_path"] != str(repo_path) or analysis["analysis_root"] != str(analysis_root):
        raise StatusError("status analysis identity does not match the requested clone")


def _write_status(status_path: Path, payload: dict[str, Any]) -> None:
    validate_status(payload)
    runtime_dir = status_path.parent / ".dyec"
    fd, temporary_name = tempfile.mkstemp(prefix="status.json.tmp-", dir=runtime_dir, text=True)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, status_path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _empty_child(*, log_fields: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {
        "state": "not_started",
        "argv": None,
        "started_at": None,
        "completed_at": None,
        "exit_code": None,
    }
    if log_fields:
        result.update({"log_path": None, "log_attribution": None})
    return result


def _new_attempt(
    *,
    attempt_id: str,
    sequence: int,
    origin: str,
    mode: str,
    requested_command: str,
    controller: dict[str, Any] | None,
) -> dict[str, Any]:
    try:
        uuid.UUID(attempt_id)
    except (ValueError, AttributeError) as exc:
        raise StatusError("attempt_id must be a UUID") from exc
    if origin not in ORIGINS:
        raise StatusError("origin is invalid")
    if mode not in MODES:
        raise StatusError("mode is invalid")
    _string(requested_command, "requested_command")
    return {
        "attempt_id": attempt_id,
        "sequence": sequence,
        "origin": origin,
        "mode": mode,
        "requested_command": requested_command,
        "started_at": _now(),
        "completed_at": None,
        "state": "running",
        "controller": controller,
        "day_run": _empty_child(),
        "snakemake": _empty_child(log_fields=True),
    }


def _find_attempt(payload: dict[str, Any], attempt_id: str) -> dict[str, Any]:
    for attempt in payload["attempts"]:
        if attempt["attempt_id"] == attempt_id:
            return attempt
    raise StatusError(f"attempt_id is not present: {attempt_id}")


def _require_active(attempt: dict[str, Any]) -> None:
    if attempt["state"] != "running":
        raise StatusError("terminal attempts cannot be updated")


def _terminal_state(exit_code: int) -> str:
    return "succeeded" if exit_code == 0 else "failed"


def _decode_argv(raw: str) -> list[str]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StatusError("argv-json is not valid JSON") from exc
    return _argv(value, "argv-json")


def _parse_exit_code(raw: str) -> int:
    try:
        return _exit_code(int(raw), "exit-code")
    except ValueError as exc:
        raise StatusError("exit-code must be an integer") from exc


def _mutate(args: argparse.Namespace) -> dict[str, Any]:
    status_path, repo_path, analysis_root = _canonical_paths(
        args.status_path, args.repo_path, args.analysis_root
    )
    with _locked_status(status_path):
        payload = _load_status(status_path)
        if payload is None:
            if args.action not in {"start-controller", "start-direct-day-run"}:
                raise StatusError("clone-root status.json does not exist")
            payload = _new_status(repo_path=repo_path, analysis_root=analysis_root)
        else:
            _validate_identity(payload, repo_path=repo_path, analysis_root=analysis_root)

        if args.action == "start-controller":
            if any(item["attempt_id"] == args.attempt_id for item in payload["attempts"]):
                raise StatusError("attempt_id already exists")
            controller = {
                "state": "running",
                "session_name": args.session_name,
                "pid": args.pid,
                "command": args.command,
                "started_at": _now(),
                "completed_at": None,
                "exit_code": None,
            }
            payload["attempts"].append(
                _new_attempt(
                    attempt_id=args.attempt_id,
                    sequence=len(payload["attempts"]) + 1,
                    origin="dyec_controller",
                    mode=args.mode,
                    requested_command=args.command,
                    controller=controller,
                )
            )
        elif args.action == "start-direct-day-run":
            if any(item["attempt_id"] == args.attempt_id for item in payload["attempts"]):
                raise StatusError("attempt_id already exists")
            argv = _decode_argv(args.argv_json)
            attempt = _new_attempt(
                attempt_id=args.attempt_id,
                sequence=len(payload["attempts"]) + 1,
                origin="direct_day_run",
                mode=args.mode,
                requested_command=shlex.join(argv),
                controller=None,
            )
            attempt["day_run"] = {
                "state": "running",
                "argv": argv,
                "started_at": _now(),
                "completed_at": None,
                "exit_code": None,
            }
            payload["attempts"].append(attempt)
        else:
            attempt = _find_attempt(payload, args.attempt_id)
            _require_active(attempt)
            if args.action == "start-day-run":
                if attempt["day_run"]["state"] != "not_started":
                    raise StatusError("day_run has already started")
                attempt["day_run"] = {
                    "state": "running",
                    "argv": _decode_argv(args.argv_json),
                    "started_at": _now(),
                    "completed_at": None,
                    "exit_code": None,
                }
            elif args.action == "start-snakemake":
                if attempt["day_run"]["state"] != "running":
                    raise StatusError("snakemake requires a running day_run")
                if attempt["snakemake"]["state"] != "not_started":
                    raise StatusError("snakemake has already started")
                attempt["snakemake"].update(
                    {
                        "state": "running",
                        "argv": _decode_argv(args.argv_json),
                        "started_at": _now(),
                        "completed_at": None,
                        "exit_code": None,
                    }
                )
            elif args.action == "finish-snakemake":
                if attempt["snakemake"]["state"] != "running":
                    raise StatusError("snakemake is not running")
                code = _parse_exit_code(args.exit_code)
                attempt["snakemake"].update(
                    {
                        "state": _terminal_state(code),
                        "completed_at": _now(),
                        "exit_code": code,
                    }
                )
            elif args.action == "record-snakemake-log":
                attribution = _string(args.log_attribution, "log-attribution")
                attempt["snakemake"]["log_path"] = args.log_path or None
                attempt["snakemake"]["log_attribution"] = attribution
            elif args.action == "finish-day-run":
                if attempt["day_run"]["state"] != "running":
                    raise StatusError("day_run is not running")
                code = _parse_exit_code(args.exit_code)
                state = _terminal_state(code)
                attempt["day_run"].update(
                    {
                        "state": state,
                        "completed_at": _now(),
                        "exit_code": code,
                    }
                )
                if attempt["origin"] == "direct_day_run":
                    attempt["state"] = state
                    attempt["completed_at"] = _now()
            elif args.action == "finish-controller":
                controller = attempt["controller"]
                if not isinstance(controller, dict) or controller["state"] != "running":
                    raise StatusError("controller is not running")
                code = _parse_exit_code(args.exit_code)
                state = _terminal_state(code)
                controller.update(
                    {
                        "state": state,
                        "completed_at": _now(),
                        "exit_code": code,
                    }
                )
                attempt["state"] = state
                attempt["completed_at"] = _now()
            else:
                raise StatusError(f"unsupported action: {args.action}")
        payload["updated_at"] = _now()
        _write_status(status_path, payload)
        return payload


def _add_identity_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--status-path", required=True)
    parser.add_argument("--repo-path", required=True)
    parser.add_argument("--analysis-root", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--quiet", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="action", required=True)

    controller = subparsers.add_parser("start-controller")
    _add_identity_arguments(controller)
    controller.add_argument("--session-name", required=True)
    controller.add_argument("--pid", required=True, type=int)
    controller.add_argument("--command", required=True)
    controller.add_argument("--mode", choices=sorted(MODES), required=True)

    direct = subparsers.add_parser("start-direct-day-run")
    _add_identity_arguments(direct)
    direct.add_argument("--argv-json", required=True)
    direct.add_argument("--mode", choices=sorted(MODES), required=True)

    day_run = subparsers.add_parser("start-day-run")
    _add_identity_arguments(day_run)
    day_run.add_argument("--argv-json", required=True)

    snakemake = subparsers.add_parser("start-snakemake")
    _add_identity_arguments(snakemake)
    snakemake.add_argument("--argv-json", required=True)

    finish_snakemake = subparsers.add_parser("finish-snakemake")
    _add_identity_arguments(finish_snakemake)
    finish_snakemake.add_argument("--exit-code", required=True)

    log = subparsers.add_parser("record-snakemake-log")
    _add_identity_arguments(log)
    log.add_argument("--log-path", default="")
    log.add_argument("--log-attribution", required=True)

    finish_day_run = subparsers.add_parser("finish-day-run")
    _add_identity_arguments(finish_day_run)
    finish_day_run.add_argument("--exit-code", required=True)

    finish_controller = subparsers.add_parser("finish-controller")
    _add_identity_arguments(finish_controller)
    finish_controller.add_argument("--exit-code", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        payload = _mutate(args)
    except StatusError as exc:
        print(f"DayOA execution status error: {exc}", file=sys.stderr)
        return 2
    if not args.quiet:
        print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
