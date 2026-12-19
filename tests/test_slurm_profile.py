from __future__ import annotations

from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_slurm_profiles_delegate_to_profile_local_group_wrappers() -> None:
    for profile_name in ("slurm", "slurm_rhel"):
        profile_dir = REPO_ROOT / f"config/day_profiles/{profile_name}/templates"
        profile = yaml.safe_load(
            (profile_dir / "config.yaml").read_text(encoding="utf-8")
        )
        wrapper = profile_dir / "slurm-submit.py"

        assert profile["cluster"] == str(wrapper.relative_to(REPO_ROOT))
        assert "sbatch" not in profile["cluster"]
        assert "{params.cluster_sample}" not in profile["cluster"]


def test_slurm_profiles_define_cpu_partition_defaults_without_memory() -> None:
    expected_partitions = {
        "slurm": "partition=i96nvme,i128nvme,i192nvme,i384nvme",
        "slurm_rhel": "partition=i96nvme,i128nvme,i192nvme,i384nvme",
    }

    for profile_name, expected_partition in expected_partitions.items():
        profile = yaml.safe_load(
            (
                REPO_ROOT / f"config/day_profiles/{profile_name}/templates/config.yaml"
            ).read_text(encoding="utf-8")
        )
        defaults = profile["default-resources"]

        assert expected_partition in defaults
        assert "threads=1" in defaults
        assert "dayoa_attempt=str(attempt)" in defaults
        assert 'partition_availability_weight="1.0"' in defaults
        assert "time=420" in defaults
        assert 'tmpdir="/tmp"' in defaults
        assert not any(str(value).startswith("mem_mb=") for value in defaults)
