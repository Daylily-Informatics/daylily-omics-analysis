"""Manifest-owned negative-control QC eligibility; never infer from names."""
from __future__ import annotations

import re
from typing import Mapping

NEGATIVE_CONTROL_SAMPLE_TYPE_TOKENS = frozenset({
    "neg_control", "negcontrol", "negative_control", "negativecontrol",
    "control_negative", "ntc", "no_template", "no_template_control",
    "notemplatecontrol",
})
NTC_NONASSESSMENT_REASON = "NEGATIVE_CONTROL_NOT_ASSESSABLE"


def is_negative_control_metadata(info: Mapping[str, object]) -> bool:
    sample_type = re.sub(r"[^a-z0-9]+", "_", str(info.get("sample_type") or "").strip().lower()).strip("_")
    flag = str(info.get("is_negative_control") or "").strip().lower()
    return flag in {"true", "t", "1", "yes", "y"} or sample_type in NEGATIVE_CONTROL_SAMPLE_TYPE_TOKENS


def require_negative_control_metadata(info: Mapping[str, object]) -> None:
    if not is_negative_control_metadata(info):
        raise ValueError("NTC nonassessment requires explicit negative-control sample metadata")
    positive_type = re.sub(r"[^a-z0-9]+", "_", str(info.get("sample_type") or "").strip().lower()).strip("_")
    if (str(info.get("is_positive_control") or "").strip().lower() in {"true", "t", "1", "yes", "y"}
            or positive_type in {"pos_control", "poscontrol", "positive_control", "positivecontrol", "control_positive"}):
        raise ValueError("sample metadata cannot declare both positive and negative control")
