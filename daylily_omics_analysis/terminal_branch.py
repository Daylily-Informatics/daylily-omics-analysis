"""Execution-time contracts for statically declared conditional branches.

No scientific receipt is opened while constructing the graph. At execution,
receipts authorize explicit artifact paths; stale files never confer eligibility.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from daylily_omics_analysis.hiomr2_component_status import load_component_receipt

SCHEMA = "dayoa.terminal_branch/1.0"
STATUSES = {"PASS", "FAIL", "NO_CALL", "NOT_CONFIGURED"}


class TerminalBranchError(ValueError):
    """Malformed evidence or incomplete publication, not a scientific no-call."""


class RequiredArtifactsError(TerminalBranchError):
    """A failed command or required artifact branch must fail the scheduler job."""

    def __init__(self, message, return_code=1):
        super().__init__(message)
        self.return_code = return_code if 1 <= return_code <= 255 else 1


def _required_outputs(spec):
    paths = spec.get("required_outputs", [])
    if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
        raise TerminalBranchError("required_outputs must be an explicit list of paths")
    if set(paths) - {str(output["path"]) for output in spec["outputs"]}:
        raise TerminalBranchError("required_outputs differ from declared branch artifacts")
    return paths


def _failure_audit(spec, payload, event, detail):
    """Preserve the first failure per invocation outside scheduler-cleaned outputs."""
    clone = Path(spec["analysis_clone"]).resolve()
    receipt = Path(spec["receipt"])
    receipt = receipt if receipt.is_absolute() else clone / receipt
    if not receipt.resolve().is_relative_to(clone):
        raise TerminalBranchError("terminal failure audit must remain inside the analysis clone")
    identity = {
        "controller_attempt_id": os.environ.get("DAYLILY_STATUS_ATTEMPT_ID"),
        "controller_session": os.environ.get("DAYOA_TMUX_SESSION"),
        "slurm_job_id": os.environ.get("SLURM_JOB_ID"),
        "invocation_id": os.environ.get("DAYOA_TERMINAL_INVOCATION_ID") or uuid.uuid4().hex,
    }
    tokens = [re.sub(r"[^A-Za-z0-9_.-]", "_", str(value or "unattributed"))
              for value in (identity["controller_attempt_id"], identity["slurm_job_id"],
                            identity["invocation_id"], event)]
    directory = clone / ".dayoa_agent" / "terminal-failures"
    if not directory.resolve().is_relative_to(clone):
        raise TerminalBranchError("terminal failure audit directory escapes the analysis clone")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (".".join(tokens) + ".json")
    record = {"schema": "dayoa.terminal_failure_event/1.0", "event": event,
              "identity": identity, "detail": detail, "receipt": str(receipt),
              "required_outputs": _required_outputs(spec), "terminal": payload}
    fd, temporary = tempfile.mkstemp(prefix=".terminal-failure.", dir=directory)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(record, handle, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass  # An invocation retry must never replace its first failure.
    finally:
        os.unlink(temporary)
    return path


def _required_failure(spec, payload, event, detail, return_code=1):
    audit = _failure_audit(spec, payload, event, detail)
    raise RequiredArtifactsError(
        f"{spec['branch']}: {detail}; status={payload['status']} "
        f"reason={payload['reason']}; failure audit: {audit}", return_code
    )


def _file_record(path):
    path = Path(path).absolute()
    if path.is_symlink() or not path.exists():
        raise TerminalBranchError(f"missing materialized branch artifact: {path}")
    if not (path.is_file() or path.is_dir()):
        raise TerminalBranchError(f"invalid branch artifact type: {path}")
    return {"path": str(path), "kind": "directory" if path.is_dir() else "file",
            "bytes": None if path.is_dir() else path.stat().st_size}


def read_terminal(binding):
    """Read the owning conditional result and its declared artifact identities.

    The producer owns publication. A consumer does not repeat its file/size
    checks; mandatory files are ordinary Snakemake dependencies instead.
    """
    path = Path(binding["receipt"])
    payload = json.loads(path.read_text())
    if not isinstance(payload, dict):
        raise TerminalBranchError(f"receipt is not an object: {path}")
    if payload.get("schema") != binding["schema"]:
        raise TerminalBranchError(f"receipt schema differs from declared owner: {path}")
    if payload.get("schema") == "dayoa.hiomr2_component_result/1.0":
        payload = load_component_receipt(
            path, validate_artifacts=False,
            expected_analysis_unit_uid=binding["analysis_unit_uid"],
            expected_sample_id=binding["sample_id"],
            expected_component_id=binding["owner"],
        )
        records = payload["artifacts"]
        if payload["status"] == "PASS" and payload["outcome"] != "called":
            raise TerminalBranchError(f"PASS component does not authorize called artifacts: {path}")
    elif payload.get("schema") == SCHEMA:
        if payload.get("branch") != binding["owner"]:
            raise TerminalBranchError(f"branch owner mismatch: {path}")
        if payload.get("analysis_unit_uid") != binding["analysis_unit_uid"]:
            raise TerminalBranchError(f"analysis-unit mismatch: {path}")
        if payload.get("sample_id") != binding["sample_id"]:
            raise TerminalBranchError(f"sample identity mismatch: {path}")
        if payload.get("status") not in STATUSES:
            raise TerminalBranchError(f"invalid branch status: {path}")
        if payload.get("execution") not in {"EXECUTED", "NOT_APPLICABLE"}:
            raise TerminalBranchError(f"invalid execution state: {path}")
        records = payload.get("artifacts")
        if not isinstance(records, list) or any(not isinstance(x, dict) for x in records):
            raise TerminalBranchError(f"invalid branch artifacts: {path}")
        if payload["status"] != "PASS" and records:
            raise TerminalBranchError(f"non-PASS branch authorizes artifacts: {path}")
        if payload["status"] == "PASS" and (
            payload["execution"] != "EXECUTED" or payload.get("return_code") != 0
        ):
            raise TerminalBranchError(f"invalid successful execution: {path}")
    else:
        raise TerminalBranchError(f"unsupported terminal receipt: {path}")
    if payload["status"] == "PASS":
        published = {str(Path(x["path"]).absolute()): x for x in records}
        for artifact in binding["artifacts"]:
            expected = str(Path(artifact).absolute())
            record = published.get(expected)
            if record is None:
                raise TerminalBranchError(f"PASS receipt does not authorize {expected}: {path}")
            if artifact in binding["roles"] and record.get("role") != binding["roles"][artifact]:
                raise TerminalBranchError(f"component artifact role mismatch: {expected}")
    return payload


def write_terminal(path, payload):
    """Publish atomically after validation."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _payload(spec):
    receipts = [read_terminal(binding) for binding in spec["upstream"]]
    states = {receipt["status"] for receipt in receipts}
    blocked = next((s for s in ("FAIL", "NO_CALL", "NOT_CONFIGURED") if s in states), None)
    return {
        "schema": SCHEMA, "branch": spec["branch"],
        "analysis_unit_uid": spec["analysis_unit_uid"], "sample_id": spec["sample_id"],
        "status": blocked or "PASS",
        "execution": "NOT_APPLICABLE" if blocked else "EXECUTED",
        "reason": "UPSTREAM_NOT_PASS" if blocked else "COMPLETED",
        "upstream": [dict(binding, status=receipt["status"])
                     for binding, receipt in zip(spec["upstream"], receipts)],
        "return_code": None, "artifacts": [],
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
    }


def prepare(spec):
    """Return eligibility; publish a terminal N/A receipt when blocked."""
    if not spec["branch"] or not spec["receipt"] or not spec["outputs"]:
        raise TerminalBranchError("branch requires a name, receipt and explicit outputs")
    payload = _payload(spec)
    if payload["execution"] == "NOT_APPLICABLE":
        if spec.get("outcome_directory"):
            # This declared directory is a completed outcome envelope, not a
            # fabricated scientific package. No manifest or data is invented.
            write_terminal(Path(spec["outcome_directory"]) / ".dayoa-outcome.json", payload)
        write_terminal(spec["receipt"], payload)
        if _required_outputs(spec):
            _required_failure(spec, payload, "required_outputs_blocked",
                              "upstream terminal state does not authorize required physical outputs")
        return False
    # A rerun must not leave an old PASS authorizing a partial new publication
    # if the tool is interrupted or artifact validation fails.
    Path(spec["receipt"]).unlink(missing_ok=True)
    return True


def finish(spec, return_code):
    payload = _payload(spec)
    if payload["execution"] != "EXECUTED":
        raise TerminalBranchError("upstream state changed during execution")
    payload["return_code"] = return_code
    if return_code:
        payload.update(status="FAIL", reason="COMMAND_FAILED")
    elif _required_outputs(spec):
        # Snakemake owns existence, directory markers, touch semantics and temp
        # lifetimes for declared physical outputs. Record native success here;
        # do not add a second post-command artifact validation gate.
        payload["artifacts"] = [
            {"path": str(Path(output["path"]).absolute()),
             "kind": "directory" if output.get("directory") else "file",
             "bytes": None}
            for output in spec["outputs"]
        ]
    else:
        for output in spec["outputs"]:
            if output["touch"]:
                Path(output["path"]).parent.mkdir(parents=True, exist_ok=True)
                Path(output["path"]).touch()
        payload["artifacts"] = [_file_record(x["path"]) for x in spec["outputs"]]
    write_terminal(spec["receipt"], payload)
    if return_code:
        _required_failure(spec, payload, "command_failed",
                          f"branch command exited {return_code}", return_code)
    return payload


def run_branch(spec, command):
    if not command:
        raise TerminalBranchError("empty branch command")
    if prepare(spec):
        return finish(spec, subprocess.run(command, check=False).returncode)
    return json.loads(Path(spec["receipt"]).read_text())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "finish"))
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--spec")
    source.add_argument("--spec-file", type=Path)
    parser.add_argument("--return-code", type=int)
    args = parser.parse_args(argv)
    if args.spec is not None:
        spec = json.loads(base64.b64decode(args.spec, validate=True))
    else:
        spec = json.loads(args.spec_file.read_text())
    try:
        if args.action == "prepare":
            return 0 if prepare(spec) else 10
        if args.return_code is None:
            parser.error("finish requires --return-code")
        finish(spec, args.return_code)
        return 0
    except RequiredArtifactsError as exc:
        print(str(exc), file=sys.stderr)
        return exc.return_code


if __name__ == "__main__":
    raise SystemExit(main())
