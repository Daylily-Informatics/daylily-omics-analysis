"""Helper-operation timing carried by the existing benchmark record and rule log."""
from __future__ import annotations

import os
import re
import time
import uuid
from pathlib import Path


class Measurement:
    """Observe an operation without catching its exception or changing its result.

    Bytes are logical completed-copy bytes supplied by the caller. Directory
    copies without an existing count retain NA; there is no telemetry tree scan.
    """

    def __init__(self, phase: str, logical_bytes: int | None = None):
        self.phase = phase
        self.logical_bytes = logical_bytes
        self.record_id = os.environ.get("DAYOA_IO_RECORD_ID", "")
        self.enabled = bool(re.fullmatch(r"[a-f0-9-]{36}", self.record_id))
        try:
            self.operation_id = str(uuid.uuid4()) if self.enabled else "NA"
        except Exception:
            self.operation_id = "NA"

    def emit(self, event, rc, logical_bytes):
        if not self.enabled:
            return
        clock = boot = "NA"
        try:
            clock = str(time.clock_gettime(time.CLOCK_BOOTTIME))
        except Exception:
            pass
        try:
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except Exception:
            pass
        try:
            fields = ("DAYOA_IO_V1", event, self.record_id, self.operation_id,
                      self.phase, clock, str(logical_bytes), str(rc), boot, str(os.getpid()))
            os.write(2, ("\n" + "\t".join(fields) + "\n").encode("utf-8"))
        except Exception:
            # Observability must not turn a successful scientific operation into
            # a failure. Missing endpoints remain unavailable to the producer.
            return

    def __enter__(self):
        self.emit("begin", "NA", "NA")
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.emit("end", 0 if exc_type is None else "ERROR",
                  self.logical_bytes if exc_type is None and self.logical_bytes is not None else "NA")
        return False
