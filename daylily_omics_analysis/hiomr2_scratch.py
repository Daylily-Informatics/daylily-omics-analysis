"""Claim strict partition-selected HIOMR2 compute-local work space."""

from __future__ import annotations

import argparse
import os
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from daylily_omics_analysis.hiomrs_scratch import (
    HiomrsScratchError,
    MountInfo,
    _create_or_validate_owner_metadata,
    _owner_metadata,
    _read_mount_info,
    analysis_namespace,
    claim_hiomrs_scratch,
    validate_safe_token,
)
from daylily_omics_analysis.local_work import LocalWorkError, resolve_local_work


SHM_MOUNT = Path("/dev/shm")
MIN_FREE_INODES = 1


class Hiomr2ScratchError(RuntimeError):
    """Raised when HIOMR2 cannot claim the selected compute-local root."""


def _positive_int(value: Any, description: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise Hiomr2ScratchError(f"{description} must be an integer") from exc
    if parsed <= 0:
        raise Hiomr2ScratchError(f"{description} must be positive")
    return parsed


def _mkdir_under_mount(path: Path, mount: Path) -> None:
    try:
        relative = path.relative_to(mount)
    except ValueError as exc:
        raise Hiomr2ScratchError(f"local root must be below {mount}: {path}") from exc
    current = mount
    for component in relative.parts:
        current /= component
        try:
            current.mkdir(mode=0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise Hiomr2ScratchError(
                f"could not create local directory {current}: {exc}"
            ) from exc
        current_stat = os.lstat(current)
        if stat.S_ISLNK(current_stat.st_mode) or not stat.S_ISDIR(current_stat.st_mode):
            raise Hiomr2ScratchError(f"local path component is unsafe: {current}")


def _claim_shm(
    *,
    analysis_root: str | Path,
    sample: str,
    root_suffix: str,
    min_free_bytes: int,
    environ: Mapping[str, str],
    mount_probe: Callable[[Path], MountInfo] | None,
    statvfs_probe: Callable[[str | bytes | os.PathLike[str] | int], Any] | None,
) -> Path:
    mount = SHM_MOUNT.absolute()
    try:
        mount_stat = os.lstat(mount)
    except OSError as exc:
        raise Hiomr2ScratchError(f"required SHM mount is unavailable: {exc}") from exc
    if stat.S_ISLNK(mount_stat.st_mode) or not stat.S_ISDIR(mount_stat.st_mode):
        raise Hiomr2ScratchError(f"required SHM mount is not a real directory: {mount}")
    observed = (_read_mount_info if mount_probe is None else mount_probe)(mount)
    if Path(observed.target).absolute() != mount:
        raise Hiomr2ScratchError(
            f"/dev/shm must be a distinct mountpoint: observed target={observed.target}"
        )
    if str(observed.fstype).strip().lower() != "tmpfs":
        raise Hiomr2ScratchError(
            f"/dev/shm must use tmpfs: observed={observed.fstype!r}"
        )
    required_bytes = _positive_int(min_free_bytes, "minimum SHM free bytes")
    probe = os.statvfs if statvfs_probe is None else statvfs_probe
    filesystem = probe(mount)
    fragment_size = int(filesystem.f_frsize)
    free_bytes = int(filesystem.f_bavail) * fragment_size
    free_inodes = int(filesystem.f_favail)
    if fragment_size <= 0 or free_bytes < required_bytes:
        raise Hiomr2ScratchError(
            f"insufficient SHM bytes: available={free_bytes} required={required_bytes}"
        )
    if free_inodes < MIN_FREE_INODES:
        raise Hiomr2ScratchError(
            f"insufficient SHM inodes: available={free_inodes} required={MIN_FREE_INODES}"
        )

    safe_sample = validate_safe_token(sample, "sample token")
    slurm_job_id = validate_safe_token(
        str(environ.get("SLURM_JOB_ID", "") or ""), "Slurm job id"
    )
    if not slurm_job_id.isdecimal():
        raise Hiomr2ScratchError(
            f"Slurm job id must contain only decimal digits: {slurm_job_id!r}"
        )
    hostname = validate_safe_token(str(environ.get("HOSTNAME", "") or ""), "hostname")
    try:
        root = resolve_local_work(environ=environ).root(root_suffix)
    except LocalWorkError as exc:
        raise Hiomr2ScratchError(str(exc)) from exc
    if SHM_MOUNT != Path("/dev/shm"):
        root = mount / Path(root_suffix)
    sample_root = root / analysis_namespace(analysis_root) / safe_sample
    _mkdir_under_mount(sample_root, mount)
    _create_or_validate_owner_metadata(
        sample_root,
        _owner_metadata(analysis_root, safe_sample, slurm_job_id, hostname),
    )
    return sample_root


def claim_hiomr2_scratch(
    analysis_root: str | Path,
    sample: str,
    root_suffix: str,
    min_nvme_free_bytes: int,
    min_shm_free_bytes: int,
    *,
    environ: Mapping[str, str] | None = None,
    mount_probe: Callable[[Path], MountInfo] | None = None,
    lsblk_probe: Callable[[], Mapping[str, Any]] | None = None,
    statvfs_probe: Callable[[str | bytes | os.PathLike[str] | int], Any] | None = None,
) -> Path:
    """Validate the actual partition's local medium and claim one task root."""

    env = os.environ if environ is None else environ
    try:
        selection = resolve_local_work(environ=env)
        selected_root = selection.root(root_suffix)
        if selection.storage_kind == "nvme":
            return claim_hiomrs_scratch(
                analysis_root=analysis_root,
                sample=sample,
                scratch_root=selected_root,
                min_free_bytes=min_nvme_free_bytes,
                environ=env,
                mount_probe=mount_probe,
                lsblk_probe=lsblk_probe,
                statvfs_probe=statvfs_probe,
            )
        return _claim_shm(
            analysis_root=analysis_root,
            sample=sample,
            root_suffix=root_suffix,
            min_free_bytes=min_shm_free_bytes,
            environ=env,
            mount_probe=mount_probe,
            statvfs_probe=statvfs_probe,
        )
    except (HiomrsScratchError, LocalWorkError, OSError) as exc:
        raise Hiomr2ScratchError(str(exc).replace("HIOMRS", "HIOMR2")) from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    claim = subparsers.add_parser("claim", help="claim the partition-selected root")
    claim.add_argument("--analysis-root", required=True)
    claim.add_argument("--sample", required=True)
    claim.add_argument("--root-suffix", required=True)
    claim.add_argument("--min-nvme-free-bytes", required=True, type=int)
    claim.add_argument("--min-shm-free-bytes", required=True, type=int)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command != "claim":
        raise AssertionError(f"unhandled command: {args.command}")
    try:
        claimed = claim_hiomr2_scratch(
            analysis_root=args.analysis_root,
            sample=args.sample,
            root_suffix=args.root_suffix,
            min_nvme_free_bytes=args.min_nvme_free_bytes,
            min_shm_free_bytes=args.min_shm_free_bytes,
        )
        selection = resolve_local_work()
    except (Hiomr2ScratchError, LocalWorkError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(
        "HIOMR2 local claim complete "
        f"partition={selection.partition} kind={selection.storage_kind} root={claimed}",
        file=sys.stderr,
    )
    print(claimed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
