"""Read-only Slurm status bridge for Snakemake 7's three-token protocol."""

import argparse
import json
import os
import re
import subprocess
import sys
import time


ACTIVE = frozenset({
    "PENDING", "RUNNING", "COMPLETING", "CONFIGURING", "SUSPENDED",
    "RESIZING", "REQUEUED", "REQUEUE_FED", "REQUEUE_HOLD", "SPECIAL_EXIT",
    "SIGNALING", "STAGE_OUT", "STOPPED",
})
FAILED = frozenset({
    "BOOT_FAIL", "CANCELLED", "DEADLINE", "FAILED", "NODE_FAIL",
    "OUT_OF_MEMORY", "PREEMPTED", "REVOKED", "TIMEOUT",
})


def query(argv, timeout):
    """Bound every read; unavailable evidence is not a job failure."""
    env = dict(os.environ)
    # These checks belong to the submitting cluster, never an ambient -M target.
    env.pop("SLURM_CLUSTERS", None)
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False, env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, "{}: {}".format(argv[0], type(exc).__name__)
    if result.returncode:
        return None, "{}: exit {}".format(argv[0], result.returncode)
    return result.stdout, None


def current_state(text, job_id):
    records = []
    for line in (text or "").splitlines():
        fields = dict(re.findall(r"(\w+)=([^\s]+)", line))
        if fields.get("JobId") == job_id:
            records.append(fields)
    if len(records) == 1:
        return records[0].get("JobState")
    return None


def accounting_status(text, job_id):
    """Ignore steps/other jobs; never guess which duplicate allocation is ours."""
    if text is None:
        return None, "ACCOUNTING_UNAVAILABLE"
    records = []
    for line in text.splitlines():
        fields = [field.strip() for field in line.split("|")]
        if fields[0] == job_id:
            records.append(fields)
    if not records:
        return None, "EXACT_ACCOUNTING_RECORD_MISSING"
    if len(records) != 1:
        return None, "AMBIGUOUS_ACCOUNTING_RECORDS"
    fields = records[0]
    if len(fields) != 3:
        return None, "MALFORMED_ACCOUNTING_RECORD"
    # CANCELLED may include 'by <uid>'; a truncated state ending '+' is unknown.
    state = fields[1].split()[0] if fields[1] else ""
    if state in ACTIVE:
        return "running", None
    if state not in FAILED and state != "COMPLETED":
        return None, "UNKNOWN_ACCOUNTING_STATE"
    if not re.fullmatch(r"[0-9]+:[0-9]+", fields[2]):
        return None, "MISSING_OR_INVALID_EXIT_CODE"
    exit_code, signal = map(int, fields[2].split(":"))
    if state == "COMPLETED" and exit_code == 0 and signal == 0:
        return "success", None
    return "failed", None


def resolve(job_id, attempts=2, retry_delay=1.0, query_timeout=5.0):
    """Retry evidence reads only, never the Slurm job or scientific command."""
    errors = []
    for attempt in range(1, attempts + 1):
        current, error = query(
            ["scontrol", "--local", "-o", "show", "job", job_id], query_timeout,
        )
        if error:
            errors.append(error)
        if current_state(current, job_id) in ACTIVE:
            return "running", None
        accounting, error = query([
            "sacct", "--local", "--allocations", "--noheader", "--parsable2",
            "--jobs", job_id,
            "--format=JobIDRaw,State%40,ExitCode%32",
        ], query_timeout)
        if error:
            errors.append(error)
        status, reason = accounting_status(accounting, job_id)
        if status is not None:
            return status, None
        if attempt < attempts:
            time.sleep(retry_delay)
    return "running", {
        "schema_version": "dayoa.slurm_job_status.v1",
        "job_id": job_id,
        "status": "UNRESOLVED",
        "reason": reason,
        "attempts": attempts,
        "query_errors": errors,
        "snakemake_status": "running",
        "terminal": False,
    }


def positive_job_id(value):
    # DayOA submits individual allocations, not array selectors or job steps.
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise argparse.ArgumentTypeError("expected an exact positive numeric Slurm allocation ID")
    return value


def bounded_seconds(value):
    value = float(value)
    if not 0 < value <= 5:
        raise argparse.ArgumentTypeError("seconds must be greater than zero and at most five")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job_id", type=positive_job_id)
    parser.add_argument("--attempts", type=int, choices=(1, 2, 3), default=2)
    parser.add_argument("--retry-delay", type=bounded_seconds, default=1.0)
    parser.add_argument("--query-timeout", type=bounded_seconds, default=5.0)
    args = parser.parse_args(argv)
    status, diagnostic = resolve(
        args.job_id, args.attempts, args.retry_delay, args.query_timeout,
    )
    if diagnostic is not None:
        print(json.dumps(diagnostic, sort_keys=True), file=sys.stderr)
    print(status)
    # 'running' covers unresolved as well: nonzero would abort Snakemake 7.
    return 0


if __name__ == "__main__":
    sys.exit(main())
