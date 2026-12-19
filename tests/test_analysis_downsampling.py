from __future__ import annotations

import subprocess

import pytest

from daylily_omics_analysis.analysis_downsampling import (
    normalize_subsample_fraction,
    normalize_ultima_cram_subsample_fraction,
    samtools_seed_fraction,
    seqkit_sample_command,
    seqkit_process_substitution,
    ultima_cram_samtools_seed_fraction,
)


@pytest.mark.parametrize("value", [None, "", "na", "NA", "none", "null", 1, 1.0, "1", "1.0"])
def test_blank_and_full_depth_values_disable_sampling(value: object) -> None:
    assert normalize_subsample_fraction(value, field_name="SUBSAMPLE_PCT") is None
    assert seqkit_process_substitution(value) == ("", "")
    assert seqkit_sample_command(value) == "cat"
    assert samtools_seed_fraction(value) == "na"


def test_established_seqkit_seed_7_render_is_exact() -> None:
    head, tail = seqkit_process_substitution(
        "0.90", field_name="SUBSAMPLE_PCT"
    )
    assert head == (
        " <( seqkit sample -j 16 --line-width=0 --quiet --rand-seed=7 "
        "--seq-type=dna --proportion=0.9 "
    )
    assert tail == " ) "
    assert seqkit_sample_command("0.90") == (
        "seqkit sample -j 16 --line-width=0 --quiet --rand-seed=7 "
        "--seq-type=dna --proportion=0.9"
    )


def test_seqkit_sampling_threads_can_be_scoped_to_rule_allocation() -> None:
    assert seqkit_sample_command("0.10", threads=8) == (
        "seqkit sample -j 8 --line-width=0 --quiet --rand-seed=7 "
        "--seq-type=dna --proportion=0.1"
    )
    with pytest.raises(ValueError, match="positive integer"):
        seqkit_sample_command("0.10", threads=0)
    with pytest.raises(TypeError, match="must be an integer"):
        seqkit_sample_command("0.10", threads=True)


def test_established_samtools_seed_33_render_is_exact() -> None:
    assert samtools_seed_fraction("0.850", field_name="ONT_SUBSAMPLE_PCT") == "85"
    assert f"-s 33.{samtools_seed_fraction('0.850')}" == "-s 33.85"


@pytest.mark.parametrize(
    ("value", "normalized", "seed_fraction"),
    [
        ("0.75", "0.75", "75"),
        (0.75, "0.75", "75"),
        (" 0.750 ", "0.75", "75"),
        ("5e-1", "0.5", "5"),
        ("0.000001", "0.000001", "000001"),
    ],
)
def test_ultima_cram_fraction_activates_only_inside_open_unit_interval(
    value: object, normalized: str, seed_fraction: str
) -> None:
    assert normalize_ultima_cram_subsample_fraction(value) == normalized
    assert ultima_cram_samtools_seed_fraction(value) == seed_fraction
    assert f"-s 33.{ultima_cram_samtools_seed_fraction(value)}" == (
        f"-s 33.{seed_fraction}"
    )


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "na",
        "NA",
        "None",
        "null",
        0,
        "0",
        1,
        "1.0",
        -0.1,
        "1.1",
        "75",
        "junk",
        "nan",
        "inf",
        "-inf",
        True,
    ],
)
def test_ultima_cram_nonactivating_values_are_full_depth_noops(value: object) -> None:
    assert normalize_ultima_cram_subsample_fraction(value) is None
    assert ultima_cram_samtools_seed_fraction(value) == "na"


def test_only_fourth_attempt_renders_sampling_commands() -> None:
    attempts = [("", ""), ("na", "na"), ("1", "1.0"), ("0.9", "0.85")]
    rendered = [
        (seqkit_process_substitution(sr), samtools_seed_fraction(lr))
        for sr, lr in attempts
    ]
    assert rendered[:3] == [(("", ""), "na")] * 3
    assert "--proportion=0.9" in rendered[3][0][0]
    assert rendered[3][1] == "85"


def test_multi_fastq_ont_stream_render_is_valid_bash() -> None:
    command = seqkit_sample_command("0.85", field_name="ONT_SUBSAMPLE_PCT")
    script = f"""
    {command} <(
        for read_path in '/reads/chunk 01.fastq.gz' '/reads/chunk 02.fastq.gz'; do
            gzip -dc -- "$read_path"
        done
    ) | cat
    """
    completed = subprocess.run(
        ["bash", "-n"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert script.index("chunk 01") < script.index("chunk 02")


@pytest.mark.parametrize(
    "value",
    [True, False, " 0.9", "0.9 ", "0", 0, "-0.1", "1.01", "nan", "inf", "-inf", "junk"],
)
def test_invalid_sampling_values_fail_closed(value: object) -> None:
    with pytest.raises(ValueError, match=r"decimal fraction|finite decimal fraction|whitespace"):
        normalize_subsample_fraction(value, field_name="ONT_SUBSAMPLE_PCT")
