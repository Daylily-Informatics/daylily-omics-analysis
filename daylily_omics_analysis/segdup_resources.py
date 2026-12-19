"""Placement policy for SegDup only, including analysis-specific overrides."""

import re


def segdup_partitions(value):
    selected = []
    for partition in str(value).split(","):
        partition = partition.strip()
        match = re.fullmatch(r"i(\d+)(?:nvme|hugenvme|shm|mem)?", partition)
        if not match:
            raise ValueError(f"Unknown SegDup partition capacity: {partition!r}")
        if int(match[1]) <= 192:
            selected.append(partition)
    if not selected:
        raise ValueError("SegDup requires a configured partition with at most 192 vCPUs")
    return ",".join(selected)
