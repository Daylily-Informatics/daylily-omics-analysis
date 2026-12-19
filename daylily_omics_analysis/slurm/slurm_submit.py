"""Submit ordinary and grouped Snakemake jobs to Slurm."""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..cost_context import CostContext, CostContextError, resolve_cost_context
from .spot_partition_choice import (
    FIRST_ATTEMPT_CHOICE_COUNT,
    PARTITION_CHOICE_LOG,
    SpotPartitionChoiceError,
)
from .spot_partition_choice import (
    resolve_and_log as resolve_partition_choice,
)

JOB_ID_RE = re.compile(r"^[0-9]+$")
PARTITION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
SUBMIT_FAILURE_LOG = Path(".snakemake/slurm_submit_failures.jsonl")
GLOBAL_RULE_WALLTIME_MINUTES = 7 * 60


class SlurmSubmitError(RuntimeError):
    """Raised when a job script cannot be submitted safely."""


def _required_mapping(properties: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = properties.get(key)
    if not isinstance(value, Mapping):
        raise SlurmSubmitError(f"job properties field {key!r} must be a mapping")
    return value


def _required_text(value: Any, description: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise SlurmSubmitError(f"{description} must be non-empty")
    return text


def _required_positive_int(value: Any, description: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise SlurmSubmitError(f"{description} must be an integer") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise SlurmSubmitError(f"{description} must be positive")
    return parsed


def _required_positive_float(value: Any, description: str) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise SlurmSubmitError(f"{description} must be numeric") from exc
    if parsed <= 0:
        raise SlurmSubmitError(f"{description} must be positive")
    return parsed


def _safe_log_token(value: Any, fallback: str) -> str:
    token = str(value or "").strip() or fallback
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", token):
        raise SlurmSubmitError(f"unsafe Slurm log token: {token!r}")
    return token


def _sample_log_token(value: Any) -> str:
    """Require the exact workflow identity to be safe for Slurm paths."""

    token = "nosample" if value is None or value == "" else str(value)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", token):
        raise SlurmSubmitError(
            "unsafe DayOA workflow sample identifier for Slurm job/log paths: "
            f"{token!r}. The Slurm wrapper will not trim or rewrite sample identifiers. "
            "Allowed characters are ASCII letters, digits, underscore, dot, "
            "and hyphen. Correct the analysis-unit identity in analysis_units.tsv "
            "before retrying."
        )
    return token


def _partition_tokens(partition_csv: str, description: str) -> tuple[str, ...]:
    raw_partitions = partition_csv.split(",")
    partitions = tuple(partition.strip() for partition in raw_partitions)
    if not partitions or any(not partition for partition in partitions):
        raise SlurmSubmitError(f"{description} must contain at least one partition")
    if any(raw != partition for raw, partition in zip(raw_partitions, partitions)):
        raise SlurmSubmitError(
            f"{description} must be a whitespace-free comma-separated list"
        )
    if len(set(partitions)) != len(partitions):
        raise SlurmSubmitError(f"{description} contains duplicate partitions")
    invalid = tuple(
        partition
        for partition in partitions
        if not PARTITION_NAME_RE.fullmatch(partition)
    )
    if invalid:
        raise SlurmSubmitError(
            f"{description} contains invalid partition names: {','.join(invalid)}"
        )
    return partitions


def _resource_flag_arguments(resources: Mapping[str, Any]) -> list[str]:
    arguments: list[str] = []
    for key in ("constraint", "exclude", "include"):
        value = str(resources.get(key, "") or "").strip()
        if value:
            try:
                arguments.extend(shlex.split(value))
            except ValueError as exc:
                raise SlurmSubmitError(
                    f"resources.{key} contains malformed Slurm arguments"
                ) from exc

    exclusive = str(resources.get("exclusive", "") or "").strip()
    if exclusive:
        try:
            exclusive_arguments = shlex.split(exclusive)
        except ValueError as exc:
            raise SlurmSubmitError(
                "resources.exclusive contains malformed Slurm arguments"
            ) from exc
        if exclusive_arguments != ["--exclusive"]:
            raise SlurmSubmitError(
                "resources.exclusive must be empty or exactly '--exclusive'"
            )
        arguments.extend(exclusive_arguments)

    for argument in arguments:
        if re.fullmatch(r"--mem(?:-per-(?:cpu|gpu|tres))?(?:=.*)?", argument):
            raise SlurmSubmitError(
                f"Slurm memory request is forbidden in resource pass-through: {argument}"
            )
    return arguments


def _ordinary_identity(
    properties: Mapping[str, Any],
) -> tuple[str, str, str, Path]:
    rule = _safe_log_token(properties.get("rule"), "rule")
    params = properties.get("params")
    wildcards = properties.get("wildcards")
    sample_value: Any = None
    if isinstance(params, Mapping):
        sample_value = params.get("cluster_sample")
    if not sample_value and isinstance(wildcards, Mapping):
        sample_value = wildcards.get("sample")
    sample = _sample_log_token(sample_value)
    jobid = _safe_log_token(properties.get("jobid"), "nojobid")
    stem = f"{rule}.{sample}.{jobid}"
    return rule, sample, f"{rule}-{sample}", Path("logs/slurm") / rule / stem


def _group_identity(
    properties: Mapping[str, Any],
) -> tuple[str, str, str, Path]:
    groupid = _safe_log_token(properties.get("groupid"), "")
    sample = "nosample"
    jobid = _safe_log_token(properties.get("jobid"), "nojobid")
    stem = f"{groupid}.{sample}.{jobid}"
    return (
        groupid,
        sample,
        f"GROUP-{groupid}-{sample}",
        Path("logs/slurm/GROUP") / stem,
    )


def build_sbatch_arguments(
    jobscript: str,
    properties: Mapping[str, Any],
    *,
    cost_center: str,
    cwd: Path | None = None,
) -> tuple[list[str], Path, str | None]:
    """Build one exact sbatch argv for an ordinary or grouped job."""

    job_type = properties.get("type")
    if job_type not in {"single", "group"}:
        raise SlurmSubmitError(f"unsupported Snakemake job type: {job_type!r}")
    resources = _required_mapping(properties, "resources")
    threads = _required_positive_int(properties.get("threads"), "threads")
    _required_positive_int(resources.get("dayoa_attempt"), "resources.dayoa_attempt")
    _required_positive_float(
        resources.get("partition_availability_weight"),
        "resources.partition_availability_weight",
    )
    partition = _required_text(resources.get("partition"), "resources.partition")
    _partition_tokens(partition, "resources.partition")
    # Slurm wall time is a cluster-wide DayOA execution contract, not a
    # rule-level tuning value.  Intentionally do not read resources.time:
    # neither a rule nor a config overlay may override the seven-hour limit.
    walltime = GLOBAL_RULE_WALLTIME_MINUTES
    distribution = _required_text(
        resources.get("distribution"), "resources.distribution"
    )
    resolved_cost_center = _required_text(cost_center, "DYEC_COST_CENTER_NAME")

    if job_type == "group":
        _audit_name, _sample, job_name, log_stem = _group_identity(properties)
    else:
        _audit_name, _sample, job_name, log_stem = _ordinary_identity(properties)
    workdir = (Path.cwd() if cwd is None else cwd).resolve()
    output_log = log_stem.with_suffix(log_stem.suffix + ".out")
    error_log = log_stem.with_suffix(log_stem.suffix + ".err")
    output_log.parent.mkdir(parents=True, exist_ok=True)

    arguments = [
        "sbatch",
        "--parsable",
        f"--cpus-per-task={threads}",
        f"--time={walltime}",
        f"--job-name={job_name}",
        f"--output={output_log}",
        f"--error={error_log}",
        f"--partition={partition}",
        f"--chdir={workdir}",
        f"--comment={resolved_cost_center}",
        f"--distribution={distribution}",
    ]
    if job_type == "group":
        arguments.extend(("--nodes=1", "--ntasks=1"))
    arguments.extend(_resource_flag_arguments(resources))
    arguments.append(jobscript)
    return arguments, log_stem, None


def submit_job(
    jobscript: str,
    *,
    read_properties: Callable[[str], Mapping[str, Any]],
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    partition_chooser: Callable[..., str] = resolve_partition_choice,
    environ: Mapping[str, str] = os.environ,
    cwd: Path | None = None,
) -> str:
    """Read properties, submit the job, and return the numeric Slurm job ID."""

    properties = read_properties(jobscript)
    if not isinstance(properties, Mapping):
        raise SlurmSubmitError("Snakemake job properties must be a mapping")
    try:
        cost_context = resolve_cost_context(environ, execution="slurm")
    except CostContextError as exc:
        raise SlurmSubmitError(f"invalid DYEC cost context: {exc}") from exc
    if cost_context is None:  # pragma: no cover - execution=slurm requires both.
        raise SlurmSubmitError("invalid DYEC cost context: identities are missing")
    resources = _required_mapping(properties, "resources")
    attempt = _required_positive_int(
        resources.get("dayoa_attempt"), "resources.dayoa_attempt"
    )
    availability_weight = _required_positive_float(
        resources.get("partition_availability_weight"),
        "resources.partition_availability_weight",
    )
    threads = _required_positive_int(properties.get("threads"), "threads")
    partition = _required_text(resources.get("partition"), "resources.partition")
    requested_partitions = _partition_tokens(partition, "resources.partition")
    job_type = _required_text(properties.get("type"), "job type")
    if job_type == "group":
        audit_name = _safe_log_token(properties.get("groupid"), "")
    elif job_type == "single":
        audit_name = _safe_log_token(properties.get("rule"), "rule")
    else:
        raise SlurmSubmitError(f"unsupported Snakemake job type: {job_type!r}")
    workdir = (Path.cwd() if cwd is None else cwd).resolve()
    arguments, _log_stem, _warning = build_sbatch_arguments(
        jobscript,
        properties,
        cost_center=cost_context.cost_center,
        cwd=cwd,
    )
    try:
        selected_partition = partition_chooser(
            partition,
            attempt=attempt,
            threads=threads,
            availability_weight=availability_weight,
            job_type=job_type,
            job_name=audit_name,
            env=environ,
            log_path=workdir / PARTITION_CHOICE_LOG,
        )
    except SpotPartitionChoiceError as exc:
        raise SlurmSubmitError(f"partition choice failed: {exc}") from exc
    selected_partitions = _partition_tokens(
        selected_partition,
        "partition chooser result",
    )
    unknown_partitions = tuple(
        candidate
        for candidate in selected_partitions
        if candidate not in requested_partitions
    )
    if unknown_partitions:
        raise SlurmSubmitError(
            "partition chooser returned candidates that were not requested: "
            + ",".join(unknown_partitions)
        )
    if attempt == 1 and len(selected_partitions) > FIRST_ATTEMPT_CHOICE_COUNT:
        raise SlurmSubmitError(
            "partition chooser returned more than "
            f"{FIRST_ATTEMPT_CHOICE_COUNT} candidates on attempt 1"
        )
    if attempt > 1 and set(selected_partitions) != set(requested_partitions):
        raise SlurmSubmitError(
            "partition chooser must return every requested partition after attempt 1"
        )
    original_argument = f"--partition={partition}"
    selected_argument = f"--partition={selected_partition}"
    try:
        partition_index = arguments.index(original_argument)
    except ValueError as exc:
        raise SlurmSubmitError(
            "validated sbatch arguments lost the requested partition"
        ) from exc
    arguments[partition_index] = selected_argument

    # Validate/open the wrapper's invocation-specific receipt before sbatch.
    # The same descriptor records acceptance even for a job that exits before
    # the wrapper's next admission check. No current-queue inference is needed.
    receipt = _open_admission_receipt(environ, workdir)
    try:
        result = run(arguments, text=True, capture_output=True, check=False)
        if result.stderr:
            print(result.stderr, end="", file=sys.stderr)
        if result.returncode != 0:
            raise SlurmSubmitError(
                f"sbatch failed with rc={result.returncode}: {result.stdout.strip()}"
            )
        raw_job_id = result.stdout.strip().split(";", 1)[0]
        if not JOB_ID_RE.fullmatch(raw_job_id):
            raise SlurmSubmitError(f"sbatch returned a malformed job id: {result.stdout!r}")
        if receipt is not None:
            try:
                record = f"{raw_job_id}\n".encode("ascii")
                if receipt.write(record) != len(record):
                    raise OSError("incomplete admission receipt write")
            except OSError as exc:
                # Slurm already accepted the job. Keep its ID attributable to
                # Snakemake; failing submission here would orphan that job.
                # Missing evidence keeps the admission lease closed until exit.
                print(
                    f"ERROR: Slurm accepted job {raw_job_id}, but admission "
                    f"receipt publication failed; admission remains closed: {exc}",
                    file=sys.stderr,
                )
        return raw_job_id
    finally:
        if receipt is not None:
            receipt.close()


def _open_admission_receipt(environ: Mapping[str, str], workdir: Path):
    path = environ.get("DAYOA_ADMISSION_SUBMISSION_FILE")
    if path is None:
        # Explicitly excluded modes/bypass have no admission lease.
        return None
    if not path or not Path(path).is_absolute():
        raise SlurmSubmitError("admission receipt path must be absolute")
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW)
    receipt = os.fdopen(fd, "a+b", buffering=0)
    try:
        metadata = os.fstat(receipt.fileno())
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_mode & 0o077
        ):
            raise SlurmSubmitError("admission receipt must be a private current-user file")
        receipt.seek(0)
        if receipt.readline() != f"{workdir}\n".encode("utf-8"):
            raise SlurmSubmitError("admission receipt does not match the submission root")
        accepted = receipt.readline()
        if accepted:
            if not re.fullmatch(rb"[0-9]+\n", accepted):
                raise SlurmSubmitError("malformed accepted-job admission receipt")
            receipt.close()
            return None
        return receipt
    except BaseException:
        receipt.close()
        raise


def _read_job_properties(jobscript: str) -> Mapping[str, Any]:
    from snakemake.utils import read_job_properties

    return read_job_properties(jobscript)


def _record_submit_failure(
    jobscript: str,
    error: BaseException,
    properties: Mapping[str, Any] | None,
    *,
    path: Path = SUBMIT_FAILURE_LOG,
    cost_context: CostContext | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "datetime": datetime.now(UTC).isoformat(),
        "error": str(error),
        "jobscript": jobscript,
        "properties": properties,
    }
    if cost_context is not None:
        record.update(
            {
                "cluster_budget": cost_context.cluster_budget,
                "cost_center": cost_context.cost_center,
                "context_sha256": cost_context.context_sha256,
            }
        )
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, default=str, sort_keys=True) + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 1:
        print("usage: slurm_submit.py JOBSCRIPT", file=sys.stderr)
        return 2
    properties: Mapping[str, Any] | None = None
    cost_context: CostContext | None = None
    try:
        properties = _read_job_properties(arguments[0])
        try:
            cost_context = resolve_cost_context(os.environ, execution="slurm")
        except CostContextError:
            # Preserve the original validation failure in the error record
            # without manufacturing an identity for an incomplete context.
            cost_context = None
        job_id = submit_job(arguments[0], read_properties=lambda _jobscript: properties)
    except Exception as exc:  # noqa: BLE001 - every submit failure must be recorded.
        try:
            _record_submit_failure(
                arguments[0], exc, properties, cost_context=cost_context
            )
        except OSError as log_exc:
            print(
                f"ERROR: could not record Slurm submit failure: {log_exc}",
                file=sys.stderr,
            )
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(job_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
