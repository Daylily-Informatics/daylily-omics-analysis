"""Single per-analysis-unit contract for ONT elapsed-hour selection."""
from __future__ import annotations

import re
from typing import Mapping

RETIRED_ONT_HOUR_CONFIG_KEYS = (
    "use_fq_data_starting_hrs", "use_fq_data_up_to_hrs", "ont_fastq_hour_window_mode",
)


def validate_ont_hour_configuration(config: Mapping[str, object]) -> None:
    retired = [key for key in RETIRED_ONT_HOUR_CONFIG_KEYS if key in config]
    if retired:
        raise ValueError(
            "Retired ONT hour configuration: " + ", ".join(retired)
            + ". Set ONT_FQ_START_HOUR and ONT_FQ_END_HOUR on each affected "
            "analysis_units.tsv row; leave both blank to use all supplied ONT FASTQs. "
            "Remove the global keys and mode switch."
        )


def _missing(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _integer(value: object, key: str) -> int:
    if isinstance(value, bool) or not re.fullmatch(r"[+-]?\d+", str(value).strip()):
        raise ValueError(f"{key} must be an integer")
    return int(str(value).strip())


def validate_fastq_hour_window(start_hour: object, end_hour: object) -> tuple[int, int]:
    if _missing(start_hour) or _missing(end_hour):
        raise ValueError("ONT_FQ_START_HOUR and ONT_FQ_END_HOUR must be specified together")
    start = _integer(start_hour, "ONT_FQ_START_HOUR")
    end = _integer(end_hour, "ONT_FQ_END_HOUR")
    if start < 0:
        raise ValueError("ONT_FQ_START_HOUR must be an integer >= 0")
    if end <= start:
        raise ValueError("ONT_FQ_END_HOUR must be greater than ONT_FQ_START_HOUR")
    return start, end


def per_analysis_unit_ont_fastq_hour_window(
    row: Mapping[str, object], *, analysis_unit_uid: str,
) -> tuple[int, int] | None:
    start, end = row.get("ONT_FQ_START_HOUR"), row.get("ONT_FQ_END_HOUR")
    if _missing(start) and _missing(end):
        return None
    try:
        return validate_fastq_hour_window(start, end)
    except ValueError as exc:
        raise ValueError(f"analysis unit {analysis_unit_uid!r}: {exc}") from exc
