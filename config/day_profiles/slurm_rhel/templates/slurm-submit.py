#!/usr/bin/env python3
"""RHEL profile entrypoint for the shared DayOA Slurm submitter."""

from pathlib import Path
import sys


sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from daylily_omics_analysis.slurm.slurm_submit import main  # noqa: E402


raise SystemExit(main())
