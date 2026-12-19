"""Established per-analysis downsampling command fragments.

The workflow already used seqkit seed 7 for short-read FASTQ sampling and
samtools seed form ``33.<digits>`` for aligned long-read sampling. This module
only validates and renders those established contracts; it does not introduce
a new algorithm or seed.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation


BLANK_FRACTIONS = {"", "na", "none", "null"}


def normalize_ultima_cram_subsample_fraction(value: object) -> str | None:
    """Return an active Ultima CRAM fraction or ``None`` for full depth.

    This field intentionally has a permissive no-op contract: only a finite
    decimal strictly inside ``(0, 1)`` activates sampling. Missing, malformed,
    non-finite, boundary, and out-of-range values all leave the input CRAM at
    full depth.
    """

    if value is None:
        return None
    text = str(value).strip()
    try:
        fraction = Decimal(text)
    except InvalidOperation:
        return None
    if not fraction.is_finite() or not (Decimal("0") < fraction < Decimal("1")):
        return None
    return format(fraction.normalize(), "f")


def ultima_cram_samtools_seed_fraction(value: object) -> str:
    """Render digits for the fixed samtools seed form ``33.<digits>``."""

    fraction = normalize_ultima_cram_subsample_fraction(value)
    if fraction is None:
        return "na"
    whole, separator, digits = fraction.partition(".")
    if whole != "0" or separator != "." or not digits:
        raise AssertionError(f"unexpected normalized Ultima fraction {fraction!r}")
    return digits


def normalize_subsample_fraction(value: object, *, field_name: str) -> str | None:
    """Return a canonical fraction in ``(0, 1)`` or ``None`` for full depth."""

    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a decimal fraction in (0,1]")
    text = str(value)
    if text != text.strip():
        raise ValueError(
            f"{field_name} has leading or trailing whitespace: {text!r}"
        )
    if text.lower() in BLANK_FRACTIONS:
        return None
    try:
        fraction = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(
            f"{field_name} must be a decimal fraction in (0,1]; got {text!r}"
        ) from exc
    if not fraction.is_finite() or not (Decimal("0") < fraction <= Decimal("1")):
        raise ValueError(
            f"{field_name} must be a finite decimal fraction in (0,1]; got {text!r}"
        )
    if fraction == Decimal("1"):
        return None
    return format(fraction.normalize(), "f")


def seqkit_process_substitution(
    value: object, *, field_name: str = "SUBSAMPLE_PCT"
) -> tuple[str, str]:
    """Render the existing seed-7 seqkit wrapper around one FASTQ stream."""

    fraction = normalize_subsample_fraction(value, field_name=field_name)
    if fraction is None:
        return "", ""
    return (
        f" <( {seqkit_sample_command(value, field_name=field_name)} ",
        " ) ",
    )


def seqkit_sample_command(
    value: object,
    *,
    field_name: str = "SUBSAMPLE_PCT",
    threads: int = 16,
) -> str:
    """Render a stream command using the established seed-7 seqkit contract."""

    if isinstance(threads, bool) or not isinstance(threads, int):
        raise TypeError(f"threads must be an integer; got {threads!r}")
    if threads < 1:
        raise ValueError(f"threads must be a positive integer; got {threads!r}")
    fraction = normalize_subsample_fraction(value, field_name=field_name)
    if fraction is None:
        return "cat"
    return (
        f"seqkit sample -j {threads} --line-width=0 --quiet --rand-seed=7 "
        f"--seq-type=dna --proportion={fraction}"
    )


def samtools_seed_fraction(
    value: object, *, field_name: str = "ONT_SUBSAMPLE_PCT"
) -> str:
    """Render only the established digits appended to samtools seed ``33.``."""

    fraction = normalize_subsample_fraction(value, field_name=field_name)
    if fraction is None:
        return "na"
    whole, separator, digits = fraction.partition(".")
    if whole != "0" or separator != "." or not digits:
        raise AssertionError(f"unexpected normalized fraction {fraction!r}")
    return digits


def dragen_fractional_arguments(value: object, *, seed: int) -> list[str]:
    """Apply the AU fraction inside DRAGEN, without upstream FASTQ sampling."""
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed < 2**32:
        raise ValueError("DRAGEN downsample_seed must be an unsigned 32-bit integer")
    fraction = normalize_subsample_fraction(value, field_name="SUBSAMPLE_PCT")
    if fraction is None:
        return []
    return [
        "--enable-fractional-down-sampler", "true",
        "--down-sampler-normal-subsample", fraction,
        "--down-sampler-random-seed", str(seed),
    ]
