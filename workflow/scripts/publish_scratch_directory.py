#!/usr/bin/env python3
"""Publish a regular-file directory tree from local scratch to FSx."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from daylily_omics_analysis.io_measurements import Measurement


class PublishError(RuntimeError):
    """Raised when a scratch directory cannot be safely published."""


def _replace_existing_directory(partial: Path, destination: Path) -> Path:
    """Publish ``partial`` while retaining the old tree until replacement commits.

    Lustre does not implement Linux ``renameat2(RENAME_EXCHANGE)``.  Use two
    normal same-filesystem renames instead: first move the prior destination to
    a private sibling, then move the complete staged tree into its canonical
    path.  A failed second rename restores the prior destination before raising.
    """
    previous = destination.with_name(
        f".{destination.name}.dayoa-previous.{uuid.uuid4().hex}"
    )
    try:
        os.rename(destination, previous)
    except OSError as exc:
        raise PublishError(
            f"could not stage existing FSx directory for replacement: {destination}: {exc}"
        ) from exc
    try:
        os.rename(partial, destination)
    except OSError as exc:
        try:
            os.rename(previous, destination)
        except OSError as rollback_exc:
            raise PublishError(
                "FSx directory replacement failed and rollback also failed: "
                f"new={partial}, destination={destination}, previous={previous}; "
                f"replace={exc}; rollback={rollback_exc}"
            ) from rollback_exc
        raise PublishError(
            f"could not publish staged FSx directory {partial} to {destination}: {exc}"
        ) from exc
    return previous


def _resolve_root(root: Path, label: str) -> Path:
    if root.is_symlink() or not root.is_dir():
        raise PublishError(f"{label} must be an existing non-symlink directory: {root}")
    return root.resolve(strict=True)


def _resolve_under(path: Path, root: Path, label: str, *, must_exist: bool) -> Path:
    if not path.is_absolute():
        raise PublishError(f"{label} must be absolute: {path}")
    if path.is_symlink():
        raise PublishError(f"{label} must not be a symbolic link: {path}")
    resolved_root = _resolve_root(root, label=f"{label} root")
    resolved = path.resolve(strict=must_exist)
    try:
        resolved.relative_to(resolved_root)
    except ValueError as exc:
        raise PublishError(
            f"{label} must be beneath {resolved_root}: {resolved}"
        ) from exc
    return resolved


def _ensure_destination_parent(destination: Path, fsx_root: Path) -> None:
    relative_parent = destination.parent.relative_to(fsx_root)
    current = fsx_root
    for component in relative_parent.parts:
        current = current / component
        try:
            current.mkdir()
        except FileExistsError:
            if current.is_symlink() or not current.is_dir():
                raise PublishError(f"destination parent is unsafe: {current}")


def _copy_regular_tree(source: Path, partial: Path) -> None:
    # Opening the directory is the copy operation's natural source boundary:
    # a missing or non-directory producer path fails here without a separate
    # publication preflight, while an intentionally empty directory remains
    # publishable.
    with os.scandir(source):
        pass
    for source_path in sorted(source.rglob("*")):
        relative = source_path.relative_to(source)
        destination_path = partial / relative
        if source_path.is_symlink():
            raise PublishError(
                f"scratch report tree contains a symbolic link: {source_path}"
            )
        if source_path.is_dir():
            destination_path.mkdir()
        elif source_path.is_file():
            shutil.copy2(source_path, destination_path)
            with destination_path.open("rb") as handle:
                os.fsync(handle.fileno())
        else:
            raise PublishError(
                f"scratch report tree contains an unsupported entry: {source_path}"
            )


def _fsync_directory(path: Path) -> None:
    """Sync this directory entry, never a concurrently published sibling tree."""
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_tree(path: Path) -> None:
    """Sync directories in an exclusively owned, private staged tree only."""
    for directory in sorted(
        (item for item in path.rglob("*") if item.is_dir()), reverse=True
    ):
        _fsync_directory(directory)
    _fsync_directory(path)


def publish_directory(
    source: Path,
    destination: Path,
    *,
    scratch_root: Path,
    fsx_root: Path = Path("/fsx"),
    create_only: bool = False,
) -> None:
    """Copy a complete scratch tree to a hidden sibling, then publish it safely."""
    resolved_source = _resolve_under(
        source, scratch_root, "scratch source", must_exist=True
    )
    if not resolved_source.is_dir():
        raise PublishError(f"scratch source is not a directory: {resolved_source}")
    file_count = sum(1 for item in resolved_source.rglob("*") if item.is_file())
    byte_count = sum(
        item.stat().st_size for item in resolved_source.rglob("*") if item.is_file()
    )
    print(
        "DAYOA directory publish start "
        f"root={scratch_root} "
        f"source={resolved_source} destination={destination} "
        f"files={file_count} bytes={byte_count}",
        file=sys.stderr,
    )
    resolved_fsx_root = _resolve_root(fsx_root, label="FSx root")
    resolved_destination = _resolve_under(
        destination,
        resolved_fsx_root,
        "FSx destination",
        must_exist=False,
    )
    if resolved_destination == resolved_fsx_root:
        raise PublishError("FSx destination must not be the FSx root")
    destination_exists = resolved_destination.exists()
    if create_only and destination_exists:
        raise PublishError(
            f"packaging publication refuses to move or replace existing destination: {resolved_destination}"
        )
    if resolved_destination.is_symlink():
        raise PublishError(f"FSx destination must not be a symlink: {resolved_destination}")
    if destination_exists and not resolved_destination.is_dir():
        raise PublishError(
            f"FSx directory destination exists but is not a directory: {resolved_destination}"
        )
    _ensure_destination_parent(resolved_destination, resolved_fsx_root)

    partial = Path(
        tempfile.mkdtemp(
            dir=resolved_destination.parent,
            prefix=f".{resolved_destination.name}.dayoa-partial.",
        )
    )
    try:
        with Measurement("publish_copy", byte_count):
            _copy_regular_tree(resolved_source, partial)
        with Measurement("publish_sync"):
            _fsync_tree(partial)
        previous = None
        if create_only and (resolved_destination.exists() or resolved_destination.is_symlink()):
            raise PublishError(
                f"packaging destination appeared during publication: {resolved_destination}"
            )
        if destination_exists:
            with Measurement("publish_commit"):
                previous = _replace_existing_directory(partial, resolved_destination)
        else:
            with Measurement("publish_commit"):
                os.rename(partial, resolved_destination)
        _fsync_directory(resolved_destination.parent)
        if previous is not None:
            shutil.rmtree(previous)
        print(
            "DAYOA directory publish complete "
            f"destination={resolved_destination} files={file_count} bytes={byte_count}",
            file=sys.stderr,
        )
    except Exception:
        if (
            partial.exists()
            and partial.is_dir()
            and partial.parent == resolved_destination.parent
        ):
            shutil.rmtree(partial)
        raise


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True)
    parser.add_argument("--destination", required=True)
    parser.add_argument("--scratch-root", required=True)
    parser.add_argument("--create-only", action="store_true",
                        help="Refuse existing destinations; never relocate or remove a prior tree.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    publish_directory(
        Path(args.source),
        Path(args.destination),
        scratch_root=Path(args.scratch_root),
        create_only=args.create_only,
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except PublishError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2)
