"""Strict partition-aware compute-local work-root selection."""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path


NVME_PARTITIONS = frozenset(
    {"i8", "i96nvme", "i128nvme", "i192nvme", "i192hugenvme", "i384nvme"}
)
SHM_PARTITIONS = frozenset({"i128shm", "i192shm", "i384shm"})
LOCAL_PARTITIONS = NVME_PARTITIONS | SHM_PARTITIONS
SAFE_SUFFIX = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)*$"
)


class LocalWorkError(RuntimeError):
    """Raised when the allocated partition cannot select one safe local root."""


@dataclass(frozen=True)
class LocalWork:
    partition: str
    storage_kind: str
    mount: Path

    def root(self, suffix: str) -> Path:
        value = str(suffix or "").strip().strip("/")
        if (
            not value
            or SAFE_SUFFIX.fullmatch(value) is None
            or ".." in value.split("/")
        ):
            raise LocalWorkError(f"unsafe local work suffix: {suffix!r}")
        return self.mount / value


def resolve_local_work(
    *, environ: Mapping[str, str] | None = None, partition: str | None = None
) -> LocalWork:
    env = os.environ if environ is None else environ
    actual = str(
        partition if partition is not None else env.get("SLURM_JOB_PARTITION", "")
    ).strip()
    if not actual:
        raise LocalWorkError("SLURM_JOB_PARTITION is required for compute-local work")
    if "," in actual:
        raise LocalWorkError(
            f"SLURM_JOB_PARTITION must name the one allocated partition, not a list: {actual!r}"
        )
    if actual in NVME_PARTITIONS:
        return LocalWork(actual, "nvme", Path("/scratch"))
    if actual in SHM_PARTITIONS:
        return LocalWork(actual, "shm", Path("/dev/shm"))
    raise LocalWorkError(f"unsupported compute-local partition: {actual!r}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suffix", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        selection = resolve_local_work()
        root = selection.root(args.suffix)
    except LocalWorkError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(
        "DAYOA local-work selection "
        f"partition={selection.partition} kind={selection.storage_kind} root={root}",
        file=sys.stderr,
    )
    print(root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
