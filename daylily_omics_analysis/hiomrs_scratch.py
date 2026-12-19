"""Claim strict compute-local NVMe scratch for one HIOMRS sample."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


SCRATCH_MOUNT = Path("/scratch")
DEFAULT_SCRATCH_ROOT = Path("/scratch/dayoa/hiomrs")
OWNER_METADATA_FILENAME = ".owner.json"
OWNER_METADATA_SCHEMA_VERSION = 1
MIN_FREE_INODES = 1
SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
MAX_TOKEN_LENGTH = 255
LOCAL_FILESYSTEM_TYPES = frozenset({"ext4", "xfs"})
DIRECT_BLOCK_TYPES = frozenset({"disk", "part"})
MD_BLOCK_TYPES = frozenset(
    {"md", "raid0", "raid1", "raid4", "raid5", "raid6", "raid10"}
)
LVM_BLOCK_TYPES = frozenset({"lvm"})


class HiomrsScratchError(RuntimeError):
    """Raised when strict HIOMRS scratch requirements are not satisfied."""


@dataclass(frozen=True)
class MountInfo:
    """The mounted filesystem that contains the required scratch mountpoint."""

    target: Path
    source: str
    fstype: str


@dataclass(frozen=True)
class _BlockDevice:
    identifiers: frozenset[str]
    device_type: str
    transport: str
    parent_name: str
    parent_index: int | None


def validate_safe_token(value: str, description: str) -> str:
    """Return a path-safe metadata token or fail without sanitizing it."""

    token = str(value or "").strip()
    if (
        not token
        or len(token) > MAX_TOKEN_LENGTH
        or token in {".", ".."}
        or SAFE_TOKEN_RE.fullmatch(token) is None
    ):
        raise HiomrsScratchError(f"unsafe {description}: {value!r}")
    return token


def _absolute_path(value: str | Path, description: str) -> Path:
    text = str(value or "").strip()
    if not text:
        raise HiomrsScratchError(f"{description} must be non-empty")
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise HiomrsScratchError(f"{description} must be absolute: {text!r}")
    return Path(os.path.abspath(path))


def _canonical_analysis_root(analysis_root: str | Path) -> Path:
    return _absolute_path(analysis_root, "analysis root").resolve(strict=False)


def analysis_namespace(analysis_root: str | Path) -> str:
    """Return the full SHA-256 namespace for a canonical analysis root."""

    canonical_root = str(_canonical_analysis_root(analysis_root))
    return hashlib.sha256(canonical_root.encode("utf-8")).hexdigest()


def hiomrs_sample_root(
    analysis_root: str | Path,
    sample: str,
    scratch_root: str | Path = "/scratch/dayoa/hiomrs",
) -> Path:
    """Return the deterministic analysis-and-sample scratch directory."""

    safe_sample = validate_safe_token(sample, "sample token")
    root = _absolute_path(scratch_root, "scratch root")
    return root / analysis_namespace(analysis_root) / safe_sample


def _command_json(arguments: Sequence[str], description: str) -> Mapping[str, Any]:
    try:
        result = subprocess.run(
            list(arguments),
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise HiomrsScratchError(f"could not run {description}: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "no diagnostic"
        raise HiomrsScratchError(
            f"{description} failed with rc={result.returncode}: {detail}"
        )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise HiomrsScratchError(f"{description} returned malformed JSON") from exc
    if not isinstance(payload, Mapping):
        raise HiomrsScratchError(f"{description} JSON must be an object")
    return payload


def _read_mount_info(path: Path) -> MountInfo:
    payload = _command_json(
        (
            "findmnt",
            "--json",
            "--target",
            str(path),
            "--output",
            "TARGET,SOURCE,FSTYPE",
        ),
        "findmnt scratch inspection",
    )
    filesystems = payload.get("filesystems")
    if not isinstance(filesystems, list) or len(filesystems) != 1:
        raise HiomrsScratchError(
            "findmnt scratch inspection must return exactly one filesystem"
        )
    filesystem = filesystems[0]
    if not isinstance(filesystem, Mapping):
        raise HiomrsScratchError("findmnt filesystem entry must be an object")
    target = _absolute_path(filesystem.get("target", ""), "mount target")
    source = str(filesystem.get("source", "") or "").strip()
    fstype = str(filesystem.get("fstype", "") or "").strip().lower()
    if not source or not fstype:
        raise HiomrsScratchError("findmnt source and filesystem type must be non-empty")
    return MountInfo(target=target, source=source, fstype=fstype)


def _read_lsblk() -> Mapping[str, Any]:
    return _command_json(
        (
            "lsblk",
            "--json",
            "--paths",
            "--output",
            "NAME,KNAME,PATH,TYPE,PKNAME,TRAN",
        ),
        "lsblk scratch inspection",
    )


def _device_identifiers(device: Mapping[str, Any]) -> frozenset[str]:
    identifiers: set[str] = set()
    for key in ("name", "kname", "path"):
        value = str(device.get(key, "") or "").strip()
        if not value:
            continue
        identifiers.add(value)
        basename = Path(value).name
        identifiers.add(basename)
        identifiers.add(f"/dev/{basename}")
    return frozenset(identifiers)


def _flatten_block_devices(payload: Mapping[str, Any]) -> list[_BlockDevice]:
    blockdevices = payload.get("blockdevices")
    if not isinstance(blockdevices, list) or not blockdevices:
        raise HiomrsScratchError("lsblk JSON must contain blockdevices")
    flattened: list[_BlockDevice] = []

    def visit(raw_device: Any, parent_index: int | None) -> None:
        if not isinstance(raw_device, Mapping):
            raise HiomrsScratchError("lsblk blockdevice entry must be an object")
        identifiers = _device_identifiers(raw_device)
        if not identifiers:
            raise HiomrsScratchError("lsblk blockdevice must have a device name")
        device = _BlockDevice(
            identifiers=identifiers,
            device_type=str(raw_device.get("type", "") or "").strip().lower(),
            transport=str(raw_device.get("tran", "") or "").strip().lower(),
            parent_name=str(raw_device.get("pkname", "") or "").strip(),
            parent_index=parent_index,
        )
        index = len(flattened)
        flattened.append(device)
        children = raw_device.get("children", [])
        if children is None:
            children = []
        if not isinstance(children, list):
            raise HiomrsScratchError("lsblk blockdevice children must be a list")
        for child in children:
            visit(child, index)

    for raw_device in blockdevices:
        visit(raw_device, None)
    return flattened


def _identifier_matches(identifier: str, candidate: str) -> bool:
    if identifier == candidate:
        return True
    return Path(identifier).name == Path(candidate).name


def _device_matches(device: _BlockDevice, candidate: str) -> bool:
    return any(
        _identifier_matches(identifier, candidate) for identifier in device.identifiers
    )


def _is_nvme_device(
    index: int,
    devices: Sequence[_BlockDevice],
    *,
    seen: frozenset[int] = frozenset(),
) -> bool:
    if index in seen:
        return False
    device = devices[index]
    if device.transport == "nvme":
        return True
    if any(
        re.fullmatch(r"nvme\d+n\d+(?:p\d+)?", Path(name).name)
        for name in device.identifiers
    ):
        return True
    next_seen = seen | {index}
    if device.parent_index is not None and _is_nvme_device(
        device.parent_index, devices, seen=next_seen
    ):
        return True
    if device.parent_name:
        return any(
            _device_matches(parent, device.parent_name)
            and _is_nvme_device(parent_index, devices, seen=next_seen)
            for parent_index, parent in enumerate(devices)
            if parent_index != index
        )
    return False


def _backing_member_indices(
    source_indices: Sequence[int], devices: Sequence[_BlockDevice]
) -> set[int]:
    member_indices: set[int] = set()
    source_index_set = set(source_indices)
    for source_index in source_indices:
        parent_index = devices[source_index].parent_index
        if parent_index is not None and parent_index not in source_index_set:
            member_indices.add(parent_index)
        member_indices.update(
            index
            for index, device in enumerate(devices)
            if device.parent_index == source_index and index not in source_index_set
        )
        parent_name = devices[source_index].parent_name
        if parent_name:
            member_indices.update(
                index
                for index, device in enumerate(devices)
                if index not in source_index_set
                and _device_matches(device, parent_name)
            )
    return member_indices


def _validate_nvme_source(source: str, lsblk_payload: Mapping[str, Any]) -> None:
    if not source.startswith("/dev/"):
        raise HiomrsScratchError(
            f"scratch source must be a local /dev block device, observed {source!r}"
        )
    devices = _flatten_block_devices(lsblk_payload)
    source_indices = [
        index for index, device in enumerate(devices) if _device_matches(device, source)
    ]
    if not source_indices:
        raise HiomrsScratchError(f"scratch block source is absent from lsblk: {source}")

    source_types = {devices[index].device_type for index in source_indices}
    if source_types and source_types <= DIRECT_BLOCK_TYPES:
        if not all(_is_nvme_device(index, devices) for index in source_indices):
            raise HiomrsScratchError(
                f"scratch block source is not directly backed by NVMe: {source}"
            )
        return

    if not source_types or not source_types <= MD_BLOCK_TYPES | LVM_BLOCK_TYPES:
        raise HiomrsScratchError(
            "scratch block source must be direct NVMe, md RAID, or LVM over NVMe: "
            f"source={source} types={sorted(source_types)!r}"
        )
    layered_source = "LVM" if source_types <= LVM_BLOCK_TYPES else "md"
    member_indices = _backing_member_indices(source_indices, devices)
    if not member_indices:
        raise HiomrsScratchError(
            f"{layered_source} scratch source has no lsblk member devices: {source}"
        )
    if not all(
        devices[index].device_type in DIRECT_BLOCK_TYPES
        and _is_nvme_device(index, devices)
        for index in member_indices
    ):
        raise HiomrsScratchError(
            f"{layered_source} scratch source contains a non-NVMe member: {source}"
        )


def validate_scratch_mount(
    *,
    mount_probe: Callable[[Path], MountInfo] | None = None,
    lsblk_probe: Callable[[], Mapping[str, Any]] | None = None,
) -> MountInfo:
    """Require a distinct ext4/xfs /scratch mount backed only by local NVMe."""

    scratch_mount = _absolute_path(SCRATCH_MOUNT, "scratch mount")
    try:
        mount_stat = os.lstat(scratch_mount)
    except OSError as exc:
        raise HiomrsScratchError(
            f"required scratch mount is unavailable: {exc}"
        ) from exc
    if stat.S_ISLNK(mount_stat.st_mode) or not stat.S_ISDIR(mount_stat.st_mode):
        raise HiomrsScratchError(
            f"required scratch mount is not a real directory: {scratch_mount}"
        )

    probe = _read_mount_info if mount_probe is None else mount_probe
    mount = probe(scratch_mount)
    observed_target = _absolute_path(mount.target, "observed scratch mount target")
    if observed_target != scratch_mount:
        raise HiomrsScratchError(
            f"/scratch must be a distinct mountpoint: observed target={observed_target}"
        )
    fstype = str(mount.fstype or "").strip().lower()
    if fstype not in LOCAL_FILESYSTEM_TYPES:
        raise HiomrsScratchError(
            "/scratch must use a local ext4/xfs filesystem; "
            f"network, FSx, Lustre, NFS, and FUSE are rejected: observed={fstype!r}"
        )
    source = str(mount.source or "").strip()
    if not source:
        raise HiomrsScratchError("scratch mount source must be non-empty")
    block_probe = _read_lsblk if lsblk_probe is None else lsblk_probe
    _validate_nvme_source(source, block_probe())
    return MountInfo(target=observed_target, source=source, fstype=fstype)


def _positive_int(value: Any, description: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise HiomrsScratchError(f"{description} must be an integer") from exc
    if parsed <= 0:
        raise HiomrsScratchError(f"{description} must be positive")
    return parsed


def _validate_capacity(
    min_free_bytes: int,
    *,
    statvfs_probe: Callable[[str | bytes | os.PathLike[str] | int], Any] | None = None,
) -> None:
    required_bytes = _positive_int(min_free_bytes, "minimum free bytes")
    probe = os.statvfs if statvfs_probe is None else statvfs_probe
    try:
        filesystem = probe(SCRATCH_MOUNT)
    except OSError as exc:
        raise HiomrsScratchError(f"could not inspect scratch capacity: {exc}") from exc
    fragment_size = int(filesystem.f_frsize)
    if fragment_size <= 0:
        raise HiomrsScratchError("scratch statvfs fragment size must be positive")
    free_bytes = int(filesystem.f_bavail) * fragment_size
    free_inodes = int(filesystem.f_favail)
    if free_bytes < required_bytes:
        raise HiomrsScratchError(
            f"insufficient scratch bytes: available={free_bytes} required={required_bytes}"
        )
    if free_inodes < MIN_FREE_INODES:
        raise HiomrsScratchError(
            f"insufficient scratch inodes: available={free_inodes} required={MIN_FREE_INODES}"
        )


def _require_under_scratch_mount(path: Path) -> None:
    scratch_mount = _absolute_path(SCRATCH_MOUNT, "scratch mount")
    try:
        path.relative_to(scratch_mount)
    except ValueError as exc:
        raise HiomrsScratchError(
            f"scratch root must be under {scratch_mount}, observed {path}"
        ) from exc


def _mkdir_without_symlinks(path: Path) -> None:
    scratch_mount = _absolute_path(SCRATCH_MOUNT, "scratch mount")
    relative = path.relative_to(scratch_mount)
    current = scratch_mount
    for component in relative.parts:
        current /= component
        try:
            current.mkdir(mode=0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise HiomrsScratchError(
                f"could not create scratch directory {current}: {exc}"
            ) from exc
        try:
            current_stat = os.lstat(current)
        except OSError as exc:
            raise HiomrsScratchError(
                f"could not validate scratch directory {current}: {exc}"
            ) from exc
        if stat.S_ISLNK(current_stat.st_mode) or not stat.S_ISDIR(current_stat.st_mode):
            raise HiomrsScratchError(
                f"scratch path component is not a real directory: {current}"
            )


def _owner_metadata(
    analysis_root: str | Path,
    sample: str,
    slurm_job_id: str,
    hostname: str,
) -> dict[str, Any]:
    canonical_analysis_root = _canonical_analysis_root(analysis_root)
    return {
        "analysis_hash": analysis_namespace(canonical_analysis_root),
        "analysis_root": str(canonical_analysis_root),
        "hostname": hostname,
        "sample": sample,
        "schema_version": OWNER_METADATA_SCHEMA_VERSION,
        "slurm_job_id": slurm_job_id,
    }


def _validate_owner_metadata(path: Path, expected: Mapping[str, Any]) -> None:
    try:
        metadata_stat = os.lstat(path)
    except OSError as exc:
        raise HiomrsScratchError(
            f"could not inspect owner metadata {path}: {exc}"
        ) from exc
    if stat.S_ISLNK(metadata_stat.st_mode) or not stat.S_ISREG(metadata_stat.st_mode):
        raise HiomrsScratchError(f"owner metadata is not a regular file: {path}")
    try:
        observed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise HiomrsScratchError(
            f"owner metadata is unreadable or malformed: {path}"
        ) from exc
    if observed != dict(expected):
        raise HiomrsScratchError(
            "scratch owner metadata does not match this claim: "
            f"path={path} expected={dict(expected)!r} observed={observed!r}"
        )


def _create_or_validate_owner_metadata(
    sample_root: Path, expected: Mapping[str, Any]
) -> None:
    metadata_path = sample_root / OWNER_METADATA_FILENAME
    payload = json.dumps(dict(expected), sort_keys=True) + "\n"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        descriptor = os.open(metadata_path, flags, 0o600)
    except FileExistsError:
        _validate_owner_metadata(metadata_path, expected)
        return
    except OSError as exc:
        raise HiomrsScratchError(
            f"could not create owner metadata {metadata_path}: {exc}"
        ) from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise HiomrsScratchError(
            f"could not write owner metadata {metadata_path}: {exc}"
        ) from exc


def claim_hiomrs_scratch(
    analysis_root: str | Path,
    sample: str,
    scratch_root: str | Path,
    min_free_bytes: int,
    *,
    environ: Mapping[str, str] | None = None,
    mount_probe: Callable[[Path], MountInfo] | None = None,
    lsblk_probe: Callable[[], Mapping[str, Any]] | None = None,
    statvfs_probe: Callable[[str | bytes | os.PathLike[str] | int], Any] | None = None,
) -> Path:
    """Validate local NVMe scratch and claim one deterministic sample directory."""

    env = os.environ if environ is None else environ
    slurm_job_id = validate_safe_token(
        str(env.get("SLURM_JOB_ID", "") or ""), "Slurm job id"
    )
    if not slurm_job_id.isdecimal():
        raise HiomrsScratchError(
            f"Slurm job id must contain only decimal digits: {slurm_job_id!r}"
        )
    hostname = validate_safe_token(str(env.get("HOSTNAME", "") or ""), "hostname")
    safe_sample = validate_safe_token(sample, "sample token")
    root = _absolute_path(scratch_root, "scratch root")
    _require_under_scratch_mount(root)
    validate_scratch_mount(mount_probe=mount_probe, lsblk_probe=lsblk_probe)
    _validate_capacity(min_free_bytes, statvfs_probe=statvfs_probe)

    sample_root = hiomrs_sample_root(analysis_root, safe_sample, root)
    _mkdir_without_symlinks(sample_root)
    expected_owner = _owner_metadata(analysis_root, safe_sample, slurm_job_id, hostname)
    _create_or_validate_owner_metadata(sample_root, expected_owner)
    return sample_root


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    claim = subparsers.add_parser(
        "claim", description="Validate and claim one strict HIOMRS scratch directory."
    )
    claim.add_argument("--analysis-root", required=True)
    claim.add_argument("--sample", required=True)
    claim.add_argument("--scratch-root", required=True)
    claim.add_argument("--min-free-bytes", required=True, type=int)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        sample_root = claim_hiomrs_scratch(
            args.analysis_root,
            args.sample,
            args.scratch_root,
            args.min_free_bytes,
        )
    except HiomrsScratchError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(sample_root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
