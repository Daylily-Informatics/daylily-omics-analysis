#!/usr/bin/env bash
# Preserve the public profile entrypoint; share one bounded status implementation.
set -eu
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$script_dir/../../slurm/templates/slurm_job_status.py" "$@"
