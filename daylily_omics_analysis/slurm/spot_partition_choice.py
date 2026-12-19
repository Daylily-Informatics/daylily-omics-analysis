"""Choose a bounded Spot partition set immediately before Slurm submission.

The first Snakemake attempt uses current EC2 Spot cost and Spot Placement Score
evidence. Later attempts deliberately widen to every requested partition.  A
comma-separated Slurm partition argument is an eligible set, not a preference
order; the audit record therefore keeps the ranking separate from the exact set
submitted to Slurm.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import statistics
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..cost_context import CostContext, CostContextError, resolve_cost_context


class SpotPartitionChoiceError(RuntimeError):
    """Raised when an auditable partition decision cannot be produced."""


CommandRunner = Callable[[Sequence[str]], str]

PARALLELCLUSTER_CONFIG = Path("/opt/parallelcluster/shared/cluster-config.yaml")
HEADNODE_MARKET_IDENTITY = Path("/var/lib/daylily/spot_lifecycle/metadata.env")
MARKET_CACHE = Path.home() / ".config/dayoa/partition_market_cache.json"
PARTITION_CHOICE_LOG = Path("logs/slurm/partition_choice.jsonl")

CACHE_SCHEMA_VERSION = "dayoa.partition_market_cache.v1"
AUDIT_SCHEMA_VERSION = "dayoa.partition_choice.v1"
MARKET_CACHE_TTL_SECONDS = 1800
PRICE_CACHE_TTL_SECONDS = MARKET_CACHE_TTL_SECONDS
PLACEMENT_CACHE_TTL_SECONDS = MARKET_CACHE_TTL_SECONDS
FIRST_ATTEMPT_CHOICE_COUNT = 2
INSTANCE_TYPE_BATCH_SIZE = 100

PARTITION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
REGION_RE = re.compile(r"^[a-z]{2}(?:-gov)?-[a-z]+-\d+$")


@dataclass(frozen=True)
class QueueSpec:
    partition: str
    allocation_strategy: str
    instance_spot_caps: tuple[tuple[str, float], ...]


@dataclass(frozen=True)
class PriceSample:
    instance_type: str
    vcpus: int
    spot_usd_per_hour: float
    spot_usd_per_vcpu_hour: float
    max_spot_usd_per_hour: float

    @property
    def within_spot_cap(self) -> bool:
        return self.spot_usd_per_hour <= self.max_spot_usd_per_hour


@dataclass(frozen=True)
class PartitionPriceSnapshot:
    partition: str
    captured_at_epoch: float
    samples: tuple[PriceSample, ...]


@dataclass(frozen=True)
class PartitionMarketSignal:
    partition: str
    allocation_strategy: str
    price_age_seconds: float
    job_capable_instance_types: tuple[str, ...]
    launchable_instance_types: tuple[str, ...]
    price_gated_instance_types: tuple[str, ...]
    median_all_usd_per_vcpu_hour: float
    median_launchable_usd_per_vcpu_hour: float | None
    placement_target_vcpus: int | None
    spot_placement_score: int | None
    placement_age_seconds: float | None
    availability_adjusted_usd_per_vcpu_hour: float | None


@dataclass(frozen=True)
class PartitionChoiceDecision:
    attempt: int
    requested_partitions: tuple[str, ...]
    cost_order: tuple[str, ...]
    weighted_order: tuple[str, ...]
    submitted_partitions: tuple[str, ...]
    selection_mode: str
    availability_weight: float
    signals: tuple[PartitionMarketSignal, ...]
    decision_reason: str


def _run_command(args: Sequence[str]) -> str:
    result = subprocess.run(args, text=True, capture_output=True, check=False)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise SpotPartitionChoiceError(
            f"read-only command failed rc={result.returncode}: {' '.join(args)}"
            + (f"\n{detail}" if detail else "")
        )
    return result.stdout


def _partition_tokens(partition_csv: str) -> tuple[str, ...]:
    raw = str(partition_csv or "")
    raw_tokens = raw.split(",")
    tokens = tuple(token.strip() for token in raw_tokens)
    if not tokens or any(not token for token in tokens):
        raise SpotPartitionChoiceError(
            "resources.partition must contain at least one partition"
        )
    if any(raw_token != token for raw_token, token in zip(raw_tokens, tokens)):
        raise SpotPartitionChoiceError(
            "resources.partition must be a whitespace-free comma-separated list"
        )
    if len(set(tokens)) != len(tokens):
        raise SpotPartitionChoiceError("resources.partition contains duplicates")
    invalid = tuple(token for token in tokens if not PARTITION_NAME_RE.fullmatch(token))
    if invalid:
        raise SpotPartitionChoiceError(
            "resources.partition contains invalid names: " + ",".join(invalid)
        )
    return tokens


def _read_market_identity(path: Path) -> tuple[str, str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError as exc:
        raise SpotPartitionChoiceError(
            f"headnode market identity is missing: {path}"
        ) from exc

    values: dict[str, str] = {}
    for line_number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        if "=" not in line:
            raise SpotPartitionChoiceError(
                f"malformed headnode market identity at {path}:{line_number}"
            )
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or key in values:
            raise SpotPartitionChoiceError(
                f"malformed headnode market identity at {path}:{line_number}"
            )
        values[key] = value

    region = values.get("REGION", "")
    availability_zone = values.get("AVAILABILITY_ZONE", "")
    if not REGION_RE.fullmatch(region):
        raise SpotPartitionChoiceError(
            f"headnode market identity has invalid REGION: {region!r}"
        )
    if not re.fullmatch(re.escape(region) + r"[a-z]", availability_zone):
        raise SpotPartitionChoiceError(
            "headnode market identity has invalid or cross-region "
            f"AVAILABILITY_ZONE: {availability_zone!r}"
        )
    return region, availability_zone


def _positive_float(value: Any, description: str) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise SpotPartitionChoiceError(f"{description} must be numeric") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise SpotPartitionChoiceError(f"{description} must be positive")
    return parsed


def _nonnegative_int(value: Any, description: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise SpotPartitionChoiceError(f"{description} must be an integer") from exc
    if parsed < 0:
        raise SpotPartitionChoiceError(f"{description} must be nonnegative")
    return parsed


def _load_queue_specs(
    path: Path,
    partitions: Sequence[str],
    *,
    expected_region: str,
) -> tuple[str, dict[str, QueueSpec]]:
    try:
        import yaml
    except ImportError as exc:
        raise SpotPartitionChoiceError(
            "PyYAML is required to read the live ParallelCluster configuration"
        ) from exc

    try:
        raw = path.read_bytes()
    except FileNotFoundError as exc:
        raise SpotPartitionChoiceError(
            f"live ParallelCluster configuration is missing: {path}"
        ) from exc
    try:
        payload = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise SpotPartitionChoiceError(
            f"live ParallelCluster configuration is invalid YAML: {path}"
        ) from exc
    if not isinstance(payload, Mapping):
        raise SpotPartitionChoiceError(
            f"live ParallelCluster configuration must be a mapping: {path}"
        )
    region = str(payload.get("Region") or "").strip()
    if region != expected_region:
        raise SpotPartitionChoiceError(
            "live ParallelCluster configuration region does not match headnode "
            f"identity: config={region!r} identity={expected_region!r}"
        )
    scheduling = payload.get("Scheduling")
    if not isinstance(scheduling, Mapping):
        raise SpotPartitionChoiceError(
            f"live ParallelCluster configuration has no Scheduling mapping: {path}"
        )
    queues = scheduling.get("SlurmQueues")
    if not isinstance(queues, list):
        raise SpotPartitionChoiceError(
            f"live ParallelCluster configuration has no SlurmQueues list: {path}"
        )

    by_name: dict[str, Mapping[str, Any]] = {}
    for queue in queues:
        if not isinstance(queue, Mapping):
            raise SpotPartitionChoiceError("SlurmQueues contains a malformed entry")
        name = str(queue.get("Name") or "").strip()
        if not name:
            raise SpotPartitionChoiceError("SlurmQueues contains an unnamed queue")
        if name in by_name:
            raise SpotPartitionChoiceError(
                f"live ParallelCluster configuration has duplicate queue {name!r}"
            )
        by_name[name] = queue

    missing = tuple(partition for partition in partitions if partition not in by_name)
    if missing:
        raise SpotPartitionChoiceError(
            "requested partition is absent from the live ParallelCluster configuration: "
            + ",".join(missing)
        )

    specs: dict[str, QueueSpec] = {}
    for partition in partitions:
        queue = by_name[partition]
        capacity_type = str(queue.get("CapacityType") or "ONDEMAND").strip().upper()
        if capacity_type != "SPOT":
            raise SpotPartitionChoiceError(
                f"multi-partition market choice requires SPOT queue {partition!r}; "
                f"observed CapacityType={capacity_type!r}"
            )
        allocation_strategy = str(queue.get("AllocationStrategy") or "").strip()
        if not allocation_strategy:
            raise SpotPartitionChoiceError(
                f"SPOT queue {partition!r} has no AllocationStrategy"
            )
        resources = queue.get("ComputeResources")
        if not isinstance(resources, list) or not resources:
            raise SpotPartitionChoiceError(
                f"SPOT queue {partition!r} has no ComputeResources"
            )

        caps_by_type: dict[str, list[float]] = {}
        for resource_index, resource in enumerate(resources):
            if not isinstance(resource, Mapping):
                raise SpotPartitionChoiceError(
                    f"queue {partition!r} has malformed ComputeResources[{resource_index}]"
                )
            max_count = _nonnegative_int(
                resource.get("MaxCount"),
                f"queue {partition!r} ComputeResources[{resource_index}].MaxCount",
            )
            if max_count == 0:
                continue
            spot_cap = _positive_float(
                resource.get("SpotPrice"),
                f"queue {partition!r} ComputeResources[{resource_index}].SpotPrice",
            )
            instances = resource.get("Instances")
            if not isinstance(instances, list) or not instances:
                raise SpotPartitionChoiceError(
                    f"queue {partition!r} ComputeResources[{resource_index}] has no Instances"
                )
            for instance_index, instance in enumerate(instances):
                if not isinstance(instance, Mapping):
                    raise SpotPartitionChoiceError(
                        f"queue {partition!r} has malformed instance entry "
                        f"at resource {resource_index}, index {instance_index}"
                    )
                instance_type = str(instance.get("InstanceType") or "").strip()
                if not instance_type:
                    raise SpotPartitionChoiceError(
                        f"queue {partition!r} has an instance entry without InstanceType"
                    )
                caps_by_type.setdefault(instance_type, []).append(spot_cap)
        if not caps_by_type:
            raise SpotPartitionChoiceError(
                f"SPOT queue {partition!r} has no active instance types"
            )
        specs[partition] = QueueSpec(
            partition=partition,
            allocation_strategy=allocation_strategy,
            instance_spot_caps=tuple(
                (instance_type, max(caps))
                for instance_type, caps in sorted(caps_by_type.items())
            ),
        )
    stat = path.stat()
    return f"{path.resolve()}:{stat.st_size}:{stat.st_mtime_ns}", specs


def _aws_base(region: str, profile: str | None) -> list[str]:
    args = ["aws"]
    if profile:
        args.extend(("--profile", profile))
    args.extend(("ec2", "--region", region))
    return args


def _aws_json(args: Sequence[str], *, runner: CommandRunner) -> Mapping[str, Any]:
    try:
        payload = json.loads(runner(args))
    except json.JSONDecodeError as exc:
        raise SpotPartitionChoiceError(
            f"read-only command returned invalid JSON: {' '.join(args)}"
        ) from exc
    if not isinstance(payload, Mapping):
        raise SpotPartitionChoiceError(
            f"read-only command returned a non-object JSON value: {' '.join(args)}"
        )
    return payload


def _chunked(values: Sequence[str], size: int) -> Sequence[Sequence[str]]:
    return tuple(values[index : index + size] for index in range(0, len(values), size))


def _vcpu_counts(
    instance_types: Sequence[str],
    *,
    region: str,
    profile: str | None,
    runner: CommandRunner,
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for chunk in _chunked(tuple(sorted(set(instance_types))), INSTANCE_TYPE_BATCH_SIZE):
        args = _aws_base(region, profile)
        args.extend(
            ("describe-instance-types", "--instance-types", *chunk, "--output", "json")
        )
        payload = _aws_json(args, runner=runner)
        for item in payload.get("InstanceTypes", []):
            if not isinstance(item, Mapping):
                continue
            instance_type = str(item.get("InstanceType") or "").strip()
            vcpus = (
                item.get("VCpuInfo", {}).get("DefaultVCpus")
                if isinstance(item.get("VCpuInfo"), Mapping)
                else None
            )
            if instance_type and isinstance(vcpus, int) and vcpus > 0:
                counts[instance_type] = vcpus
    missing = tuple(
        instance_type
        for instance_type in sorted(set(instance_types))
        if instance_type not in counts
    )
    if missing:
        raise SpotPartitionChoiceError(
            "AWS returned no positive vCPU metadata for: " + ",".join(missing)
        )
    return counts


def _current_spot_prices(
    instance_types: Sequence[str],
    *,
    region: str,
    availability_zone: str,
    profile: str | None,
    runner: CommandRunner,
) -> dict[str, float]:
    prices: dict[str, float] = {}
    for instance_type in sorted(set(instance_types)):
        args = _aws_base(region, profile)
        args.extend(
            (
                "describe-spot-price-history",
                "--availability-zone",
                availability_zone,
                "--instance-types",
                instance_type,
                "--product-descriptions",
                "Linux/UNIX",
                "--max-results",
                "1",
                "--output",
                "json",
            )
        )
        payload = _aws_json(args, runner=runner)
        history = payload.get("SpotPriceHistory")
        if (
            not isinstance(history, list)
            or len(history) != 1
            or not isinstance(history[0], Mapping)
        ):
            raise SpotPartitionChoiceError(
                f"AWS returned no single current Spot price for {instance_type} in {availability_zone}"
            )
        try:
            price = float(history[0]["SpotPrice"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SpotPartitionChoiceError(
                f"AWS returned a malformed Spot price for {instance_type} in {availability_zone}"
            ) from exc
        if price <= 0:
            raise SpotPartitionChoiceError(
                f"AWS returned a non-positive Spot price for {instance_type} in {availability_zone}"
            )
        prices[instance_type] = price
    return prices


def _availability_zone_id(
    *,
    region: str,
    availability_zone: str,
    profile: str | None,
    runner: CommandRunner,
) -> str:
    args = _aws_base(region, profile)
    args.extend(
        (
            "describe-availability-zones",
            "--zone-names",
            availability_zone,
            "--output",
            "json",
        )
    )
    payload = _aws_json(args, runner=runner)
    zones = payload.get("AvailabilityZones")
    if (
        not isinstance(zones, list)
        or len(zones) != 1
        or not isinstance(zones[0], Mapping)
    ):
        raise SpotPartitionChoiceError(
            f"AWS did not resolve exactly one Availability Zone for {availability_zone}"
        )
    zone_name = str(zones[0].get("ZoneName") or "").strip()
    zone_id = str(zones[0].get("ZoneId") or "").strip()
    if zone_name != availability_zone or not zone_id:
        raise SpotPartitionChoiceError(
            f"AWS returned malformed Availability Zone metadata for {availability_zone}"
        )
    return zone_id


def _spot_placement_score(
    *,
    partition: str,
    instance_types: Sequence[str],
    target_capacity_vcpus: int,
    region: str,
    availability_zone_id: str,
    profile: str | None,
    runner: CommandRunner,
) -> int:
    args = _aws_base(region, profile)
    args.extend(
        (
            "get-spot-placement-scores",
            "--instance-types",
            *sorted(set(instance_types)),
            "--target-capacity",
            str(target_capacity_vcpus),
            "--target-capacity-unit-type",
            "vcpu",
            "--single-availability-zone",
            "--region-names",
            region,
            "--max-results",
            "1000",
            "--output",
            "json",
        )
    )
    payload = _aws_json(args, runner=runner)
    matches: list[int] = []
    for item in payload.get("SpotPlacementScores", []):
        if not isinstance(item, Mapping):
            continue
        if str(item.get("Region") or "").strip() != region:
            continue
        if str(item.get("AvailabilityZoneId") or "").strip() != availability_zone_id:
            continue
        score = item.get("Score")
        if not isinstance(score, int) or not 1 <= score <= 10:
            raise SpotPartitionChoiceError(
                f"AWS returned an invalid Spot Placement Score for {partition!r}: {score!r}"
            )
        matches.append(score)
    if len(matches) != 1:
        raise SpotPartitionChoiceError(
            "AWS did not return exactly one Spot Placement Score for "
            f"partition={partition!r} zone_id={availability_zone_id!r}"
        )
    return matches[0]


def _empty_cache(
    *, config_file_identity: str, region: str, availability_zone: str
) -> dict[str, Any]:
    return {
        "schema_version": CACHE_SCHEMA_VERSION,
        "cluster_config_file_identity": config_file_identity,
        "region": region,
        "availability_zone": availability_zone,
        "price_snapshots": {},
        "placement_scores": {},
    }


def _load_cache(
    path: Path,
    *,
    config_file_identity: str,
    region: str,
    availability_zone: str,
) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _empty_cache(
            config_file_identity=config_file_identity,
            region=region,
            availability_zone=availability_zone,
        )
    except json.JSONDecodeError as exc:
        raise SpotPartitionChoiceError(
            f"partition market cache is invalid JSON: {path}"
        ) from exc
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != CACHE_SCHEMA_VERSION
    ):
        raise SpotPartitionChoiceError(
            f"partition market cache has an unsupported schema: {path}"
        )
    identity = (
        payload.get("cluster_config_file_identity"),
        payload.get("region"),
        payload.get("availability_zone"),
    )
    expected = (config_file_identity, region, availability_zone)
    if identity != expected:
        return _empty_cache(
            config_file_identity=config_file_identity,
            region=region,
            availability_zone=availability_zone,
        )
    if not isinstance(payload.get("price_snapshots"), dict) or not isinstance(
        payload.get("placement_scores"), dict
    ):
        raise SpotPartitionChoiceError(
            f"partition market cache has malformed collections: {path}"
        )
    return payload


def _cache_age(captured_at_epoch: Any, *, now: float, description: str) -> float:
    try:
        age = now - float(captured_at_epoch)
    except (TypeError, ValueError) as exc:
        raise SpotPartitionChoiceError(
            f"{description} has an invalid timestamp"
        ) from exc
    if not math.isfinite(age):
        raise SpotPartitionChoiceError(f"{description} has a non-finite timestamp")
    if age < 0:
        raise SpotPartitionChoiceError(f"{description} has a future timestamp")
    return age


def _price_snapshot_from_cache(
    partition: str, payload: Mapping[str, Any]
) -> PartitionPriceSnapshot:
    try:
        samples = tuple(
            PriceSample(
                instance_type=str(sample["instance_type"]),
                vcpus=int(sample["vcpus"]),
                spot_usd_per_hour=float(sample["spot_usd_per_hour"]),
                spot_usd_per_vcpu_hour=float(sample["spot_usd_per_vcpu_hour"]),
                max_spot_usd_per_hour=float(sample["max_spot_usd_per_hour"]),
            )
            for sample in payload["samples"]
        )
        snapshot = PartitionPriceSnapshot(
            partition=partition,
            captured_at_epoch=float(payload["captured_at_epoch"]),
            samples=samples,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise SpotPartitionChoiceError(
            f"partition market cache has malformed price data for {partition!r}"
        ) from exc
    if not snapshot.samples or any(
        sample.vcpus <= 0
        or sample.spot_usd_per_hour <= 0
        or sample.spot_usd_per_vcpu_hour <= 0
        or sample.max_spot_usd_per_hour <= 0
        for sample in snapshot.samples
    ):
        raise SpotPartitionChoiceError(
            f"partition market cache has non-positive price data for {partition!r}"
        )
    return snapshot


def _write_cache(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=path.parent,
        prefix=path.name + ".",
        suffix=".tmp",
        delete=False,
    ) as handle:
        temporary = Path(handle.name)
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, path)


def _placement_cache_key(
    partition: str,
    instance_types: Sequence[str],
    target_capacity_vcpus: int,
) -> str:
    payload = json.dumps(
        {
            "partition": partition,
            "instance_types": sorted(set(instance_types)),
            "target_capacity_vcpus": target_capacity_vcpus,
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _market_signals(
    partitions: Sequence[str],
    *,
    threads: int,
    collect_placement: bool,
    availability_weight: float,
    env: Mapping[str, str],
    now: float,
    config_path: Path,
    identity_path: Path,
    cache_path: Path,
    runner: CommandRunner,
) -> tuple[PartitionMarketSignal, ...]:
    region, availability_zone = _read_market_identity(identity_path)
    config_file_identity, specs = _load_queue_specs(
        config_path,
        partitions,
        expected_region=region,
    )
    profile = str(env.get("AWS_PROFILE") or "").strip() or None
    lock_path = cache_path.with_name(cache_path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with lock_path.open("w", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        cache = _load_cache(
            cache_path,
            config_file_identity=config_file_identity,
            region=region,
            availability_zone=availability_zone,
        )
        price_payloads = cache["price_snapshots"]
        snapshots: dict[str, PartitionPriceSnapshot] = {}
        stale_partitions: list[str] = []
        for partition in partitions:
            raw_snapshot = price_payloads.get(partition)
            if isinstance(raw_snapshot, Mapping):
                snapshot = _price_snapshot_from_cache(partition, raw_snapshot)
                age = _cache_age(
                    snapshot.captured_at_epoch,
                    now=now,
                    description=f"price cache for {partition!r}",
                )
                if age < PRICE_CACHE_TTL_SECONDS:
                    snapshots[partition] = snapshot
                    continue
            stale_partitions.append(partition)

        cache_changed = bool(stale_partitions)
        if stale_partitions:
            instance_types = sorted(
                {
                    instance_type
                    for partition in stale_partitions
                    for instance_type, _spot_cap in specs[partition].instance_spot_caps
                }
            )
            vcpus = _vcpu_counts(
                instance_types,
                region=region,
                profile=profile,
                runner=runner,
            )
            prices = _current_spot_prices(
                instance_types,
                region=region,
                availability_zone=availability_zone,
                profile=profile,
                runner=runner,
            )
            for partition in stale_partitions:
                samples = tuple(
                    PriceSample(
                        instance_type=instance_type,
                        vcpus=vcpus[instance_type],
                        spot_usd_per_hour=prices[instance_type],
                        spot_usd_per_vcpu_hour=(
                            prices[instance_type] / vcpus[instance_type]
                        ),
                        max_spot_usd_per_hour=spot_cap,
                    )
                    for instance_type, spot_cap in specs[partition].instance_spot_caps
                )
                snapshot = PartitionPriceSnapshot(
                    partition=partition,
                    captured_at_epoch=now,
                    samples=samples,
                )
                snapshots[partition] = snapshot
                price_payloads[partition] = {
                    "captured_at_epoch": now,
                    "samples": [asdict(sample) for sample in samples],
                }

        prepared: dict[str, dict[str, Any]] = {}
        missing_placements: list[tuple[str, str, tuple[str, ...], int]] = []
        for partition in partitions:
            snapshot = snapshots[partition]
            capable = tuple(
                sample for sample in snapshot.samples if sample.vcpus >= threads
            )
            if not capable:
                raise SpotPartitionChoiceError(
                    f"partition {partition!r} has no configured instance type capable of {threads} threads"
                )
            launchable = tuple(sample for sample in capable if sample.within_spot_cap)
            median_all = statistics.median(
                sample.spot_usd_per_vcpu_hour for sample in capable
            )
            target = min((sample.vcpus for sample in launchable), default=None)
            launchable_types = tuple(sample.instance_type for sample in launchable)
            placement_key = None
            placement_record = None
            if collect_placement and launchable:
                assert target is not None
                placement_key = _placement_cache_key(
                    partition,
                    launchable_types,
                    target,
                )
                placement_records = cache["placement_scores"]
                if placement_key in placement_records:
                    candidate_record = placement_records[placement_key]
                    if not isinstance(candidate_record, Mapping):
                        raise SpotPartitionChoiceError(
                            f"placement cache for {partition!r} is malformed"
                        )
                    age = _cache_age(
                        candidate_record.get("captured_at_epoch"),
                        now=now,
                        description=f"placement cache for {partition!r}",
                    )
                    score = candidate_record.get("score")
                    if not isinstance(score, int) or not 1 <= score <= 10:
                        raise SpotPartitionChoiceError(
                            f"placement cache for {partition!r} has an invalid score"
                        )
                    if age < PLACEMENT_CACHE_TTL_SECONDS:
                        placement_record = candidate_record
                if placement_record is None:
                    missing_placements.append(
                        (placement_key, partition, launchable_types, target)
                    )
            prepared[partition] = {
                "snapshot": snapshot,
                "capable": capable,
                "launchable": launchable,
                "median_all": median_all,
                "target": target,
                "placement_key": placement_key,
            }

        if missing_placements:
            zone_id = _availability_zone_id(
                region=region,
                availability_zone=availability_zone,
                profile=profile,
                runner=runner,
            )
            for (
                placement_key,
                partition,
                launchable_types,
                target,
            ) in missing_placements:
                score = _spot_placement_score(
                    partition=partition,
                    instance_types=launchable_types,
                    target_capacity_vcpus=target,
                    region=region,
                    availability_zone_id=zone_id,
                    profile=profile,
                    runner=runner,
                )
                cache["placement_scores"][placement_key] = {
                    "captured_at_epoch": now,
                    "partition": partition,
                    "instance_types": list(launchable_types),
                    "target_capacity_vcpus": target,
                    "score": score,
                }
            cache_changed = True

        if cache_changed:
            _write_cache(cache_path, cache)
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

    signals: list[PartitionMarketSignal] = []
    for partition in partitions:
        values = prepared[partition]
        snapshot = values["snapshot"]
        capable: tuple[PriceSample, ...] = values["capable"]
        launchable: tuple[PriceSample, ...] = values["launchable"]
        median_launchable = (
            statistics.median(sample.spot_usd_per_vcpu_hour for sample in launchable)
            if launchable
            else None
        )
        score = None
        placement_age = None
        adjusted = None
        placement_key = values["placement_key"]
        if collect_placement and placement_key is not None:
            record = cache["placement_scores"].get(placement_key)
            if not isinstance(record, Mapping):
                raise SpotPartitionChoiceError(
                    f"placement evidence disappeared for partition {partition!r}"
                )
            score = record.get("score")
            if not isinstance(score, int) or not 1 <= score <= 10:
                raise SpotPartitionChoiceError(
                    f"placement evidence is malformed for partition {partition!r}"
                )
            placement_age = _cache_age(
                record.get("captured_at_epoch"),
                now=now,
                description=f"placement evidence for {partition!r}",
            )
            if median_launchable is None:
                raise SpotPartitionChoiceError(
                    f"partition {partition!r} has placement evidence but no launchable price samples"
                )
            adjusted = median_launchable / ((score / 10.0) ** availability_weight)

        signals.append(
            PartitionMarketSignal(
                partition=partition,
                allocation_strategy=specs[partition].allocation_strategy,
                price_age_seconds=_cache_age(
                    snapshot.captured_at_epoch,
                    now=now,
                    description=f"price evidence for {partition!r}",
                ),
                job_capable_instance_types=tuple(
                    sample.instance_type for sample in capable
                ),
                launchable_instance_types=tuple(
                    sample.instance_type for sample in launchable
                ),
                price_gated_instance_types=tuple(
                    sample.instance_type
                    for sample in capable
                    if not sample.within_spot_cap
                ),
                median_all_usd_per_vcpu_hour=values["median_all"],
                median_launchable_usd_per_vcpu_hour=median_launchable,
                placement_target_vcpus=values["target"],
                spot_placement_score=score,
                placement_age_seconds=placement_age,
                availability_adjusted_usd_per_vcpu_hour=adjusted,
            )
        )
    return tuple(signals)


def choose_partitions(
    partition_csv: str,
    *,
    attempt: int,
    threads: int,
    availability_weight: float,
    env: Mapping[str, str] | None = None,
    now: float | None = None,
    config_path: Path = PARALLELCLUSTER_CONFIG,
    identity_path: Path = HEADNODE_MARKET_IDENTITY,
    cache_path: Path = MARKET_CACHE,
    runner: CommandRunner = _run_command,
) -> PartitionChoiceDecision:
    """Return the exact attempt-aware partition decision without writing its audit."""

    requested = _partition_tokens(partition_csv)
    if attempt < 1:
        raise SpotPartitionChoiceError("Snakemake attempt must be positive")
    if threads < 1:
        raise SpotPartitionChoiceError("threads must be positive")
    if not math.isfinite(availability_weight) or availability_weight <= 0:
        raise SpotPartitionChoiceError("availability weight must be positive")
    if len(requested) == 1:
        return PartitionChoiceDecision(
            attempt=attempt,
            requested_partitions=requested,
            cost_order=requested,
            weighted_order=requested,
            submitted_partitions=requested,
            selection_mode="single_candidate",
            availability_weight=availability_weight,
            signals=(),
            decision_reason="single requested partition; no market choice required",
        )

    signals = _market_signals(
        requested,
        threads=threads,
        collect_placement=(attempt == 1),
        availability_weight=availability_weight,
        env=os.environ if env is None else env,
        now=time.time() if now is None else now,
        config_path=config_path,
        identity_path=identity_path,
        cache_path=cache_path,
        runner=runner,
    )
    requested_index = {partition: index for index, partition in enumerate(requested)}
    signal_by_partition = {signal.partition: signal for signal in signals}
    cost_order = tuple(
        sorted(
            requested,
            key=lambda partition: (
                signal_by_partition[partition].median_all_usd_per_vcpu_hour,
                requested_index[partition],
            ),
        )
    )

    if attempt > 1:
        return PartitionChoiceDecision(
            attempt=attempt,
            requested_partitions=requested,
            cost_order=cost_order,
            weighted_order=(),
            submitted_partitions=cost_order,
            selection_mode="retry_all_cost_order",
            availability_weight=availability_weight,
            signals=signals,
            decision_reason=(
                "attempt greater than 1; submit every requested partition and retain "
                "median cost order for deterministic audit only"
            ),
        )

    viable = tuple(
        signal
        for signal in signals
        if signal.availability_adjusted_usd_per_vcpu_hour is not None
    )
    if not viable:
        raise SpotPartitionChoiceError(
            "attempt 1 has no partition with a job-capable instance type at or below "
            "its configured Spot price cap"
        )
    weighted_order = tuple(
        signal.partition
        for signal in sorted(
            viable,
            key=lambda signal: (
                signal.availability_adjusted_usd_per_vcpu_hour,
                signal.median_launchable_usd_per_vcpu_hour,
                requested_index[signal.partition],
            ),
        )
    )
    submitted = weighted_order[:FIRST_ATTEMPT_CHOICE_COUNT]
    return PartitionChoiceDecision(
        attempt=attempt,
        requested_partitions=requested,
        cost_order=cost_order,
        weighted_order=weighted_order,
        submitted_partitions=submitted,
        selection_mode="first_attempt_top_weighted",
        availability_weight=availability_weight,
        signals=signals,
        decision_reason=(
            f"attempt 1; submit up to {FIRST_ATTEMPT_CHOICE_COUNT} partitions with the "
            "lowest availability-adjusted median Spot cost per vCPU"
        ),
    )


def append_choice_audit(
    decision: PartitionChoiceDecision,
    *,
    job_type: str,
    job_name: str,
    threads: int,
    path: Path = PARTITION_CHOICE_LOG,
    logged_at: datetime | None = None,
    cost_context: CostContext | None = None,
) -> None:
    """Append one durable JSON audit record before the corresponding sbatch call."""

    timestamp = datetime.now(UTC) if logged_at is None else logged_at
    if timestamp.tzinfo is None:
        raise SpotPartitionChoiceError(
            "partition-choice audit datetime must be timezone-aware"
        )
    record = {
        "schema_version": AUDIT_SCHEMA_VERSION,
        "datetime": timestamp.isoformat(),
        "job_type": job_type,
        "job_name": job_name,
        "threads": threads,
        "attempt": decision.attempt,
        "availability_weight": decision.availability_weight,
        "availability_formula": (
            "median_launchable_usd_per_vcpu_hour / "
            "(spot_placement_score / 10) ** availability_weight"
        ),
        "first_attempt_choice_count": FIRST_ATTEMPT_CHOICE_COUNT,
        "price_cache_ttl_seconds": PRICE_CACHE_TTL_SECONDS,
        "placement_cache_ttl_seconds": PLACEMENT_CACHE_TTL_SECONDS,
        "price_source": "aws_ec2_describe_spot_price_history_current_linux_unix",
        "availability_source": "aws_ec2_get_spot_placement_scores",
        "requested_partitions": list(decision.requested_partitions),
        "cost_order": list(decision.cost_order),
        "weighted_order": list(decision.weighted_order),
        "submitted_partitions": list(decision.submitted_partitions),
        "selection_mode": decision.selection_mode,
        "decision_reason": decision.decision_reason,
        "slurm_partition_order_enforced": False,
        "slurm_selection_semantics": "eligible_set_earliest_start",
        "signals": [asdict(signal) for signal in decision.signals],
    }
    if cost_context is not None:
        record.update(
            {
                "cluster_budget": cost_context.cluster_budget,
                "cost_center": cost_context.cost_center,
                "context_sha256": cost_context.context_sha256,
            }
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("a", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            handle.write(json.dumps(record, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError as exc:
        raise SpotPartitionChoiceError(
            f"could not append partition-choice audit: {path}: {exc}"
        ) from exc


def resolve_and_log(
    partition_csv: str,
    *,
    attempt: int,
    threads: int,
    availability_weight: float,
    job_type: str,
    job_name: str,
    env: Mapping[str, str] | None = None,
    now: float | None = None,
    config_path: Path = PARALLELCLUSTER_CONFIG,
    identity_path: Path = HEADNODE_MARKET_IDENTITY,
    cache_path: Path = MARKET_CACHE,
    log_path: Path = PARTITION_CHOICE_LOG,
    runner: CommandRunner = _run_command,
) -> str:
    """Choose, audit, and return the exact comma-separated Slurm eligible set."""

    cost_context = None
    if env is not None and any(
        name in env
        for name in (
            "DYEC_CLUSTER_BUDGET_NAME",
            "DYEC_COST_CENTER_NAME",
            "DAY_PROJECT",
            "DAYLILY_COST_CENTER",
            "DYEC_COST_CONTEXT_SHA256",
        )
    ):
        try:
            cost_context = resolve_cost_context(env, execution="slurm")
        except CostContextError as exc:
            raise SpotPartitionChoiceError(f"invalid DYEC cost context: {exc}") from exc
    decision = choose_partitions(
        partition_csv,
        attempt=attempt,
        threads=threads,
        availability_weight=availability_weight,
        env=env,
        now=now,
        config_path=config_path,
        identity_path=identity_path,
        cache_path=cache_path,
        runner=runner,
    )
    append_choice_audit(
        decision,
        job_type=job_type,
        job_name=job_name,
        threads=threads,
        path=log_path,
        cost_context=cost_context,
    )
    return ",".join(decision.submitted_partitions)
