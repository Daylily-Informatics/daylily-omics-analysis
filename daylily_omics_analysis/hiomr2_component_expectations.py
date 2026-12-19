"""Authoritative per-AU HIOMR2 component and SegDup configuration matrix."""

from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from typing import Mapping, Sequence

EXPECTATION_SCHEMA = "dayoa.hiomr2_component_expectations/1.2"
CORE_COMPONENT_IDS = (
    "hybrid_core",
    "hybrid_cnv",
    "hybrid_longreadsv",
    "hybrid_small_variants",
    "hybrid_hard_vcf",
    "hybrid_rsr",
    "hybrid_terminal_validation",
)
INDEPENDENT_COMPONENT_IDS = (
    "tiddit",
    "sniffles2",
    "mitochondrial_variants",
    "expansionhunter",
    "smn12_copy_number",
)
DEPENDENT_COMPONENT_IDS = ("hybrid_roh_upd",)
OPTIONAL_COMPONENT_IDS = (
    "rtg_vcfeval",
    "truvari:sniffles2",
    "truvari:longreadsv",
    "truvari:tiddit",
    "truvari:tagged_trussv",
    "vcf_statistics",
    "ganon2_sr",
    "ganon2_lr",
)
SUPPORTED_SEGDUP_GENES = (
    "CFH",
    "CYP11B1",
    "CYP2A6",
    "CYP2B6",
    "CYP2D6",
    "GBA",
    "HBA",
    "IKBKG",
    "NCF1",
    "PMS2",
    "RCCX",
    "RH",
    "SBDS",
    "SMN1",
    "STRC",
    "OTOA",
    "LPA",
)
SEGDUP_ALIASES = {"GBA1": "GBA", "RCCX1": "RCCX", "RHD": "RH"}
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+-]*$")


class Hiomr2ComponentExpectationError(RuntimeError):
    """Raised when configured component expectations are ambiguous."""


def _optional_family(component: str) -> str | None:
    if component in OPTIONAL_COMPONENT_IDS and not component.startswith("truvari:"):
        return component
    match = re.fullmatch(
        r"(truvari:(?:sniffles2|longreadsv|tiddit|tagged_trussv)):assessment-v1-[0-9a-f]{64}",
        component,
    )
    return match.group(1) if match else None


def _safe(value: object, label: str) -> str:
    text = str(value or "").strip()
    if SAFE_ID_RE.fullmatch(text) is None:
        raise Hiomr2ComponentExpectationError(
            f"{label} must be a non-empty stable identifier: {text!r}"
        )
    return text


def normalize_segdup_genes(values: Sequence[str]) -> tuple[str, ...]:
    """Normalize public aliases while preserving configured order."""

    normalized: list[str] = []
    for value in values:
        token = str(value or "").strip().upper()
        token = SEGDUP_ALIASES.get(token, token)
        if token not in SUPPORTED_SEGDUP_GENES:
            raise Hiomr2ComponentExpectationError(
                f"unsupported sentdhiomr2.segdup_genes entry: {value!r}"
            )
        if token in normalized:
            raise Hiomr2ComponentExpectationError(
                f"duplicate SegDup gene after alias normalization: {token!r}"
            )
        normalized.append(token)
    return tuple(normalized)


def build_expectations(
    *,
    analysis_unit_uid: str,
    sample_id: str,
    configured_segdup_genes: Sequence[str],
    configured_optional_component_ids: Sequence[str] = (),
) -> dict[str, object]:
    unit = _safe(analysis_unit_uid, "analysis_unit_uid")
    sample = _safe(sample_id, "sample_id")
    genes = normalize_segdup_genes(configured_segdup_genes)
    optional = tuple(
        _safe(value, "configured_optional_component_id")
        for value in configured_optional_component_ids
    )
    if len(optional) != len(set(optional)):
        raise Hiomr2ComponentExpectationError(
            "configured optional component IDs must be unique"
        )
    unsupported = sorted(component for component in optional if _optional_family(component) is None)
    if unsupported:
        raise Hiomr2ComponentExpectationError(
            f"unsupported optional component IDs: {unsupported!r}; configured Truvari components require explicit assessment IDs"
        )
    ordered_optional = tuple(sorted(
        optional, key=lambda component: (OPTIONAL_COMPONENT_IDS.index(_optional_family(component)), component)
    ))
    if optional != ordered_optional:
        raise Hiomr2ComponentExpectationError(
            "configured optional component IDs must follow the authoritative order"
        )
    configured = (
        *CORE_COMPONENT_IDS,
        *INDEPENDENT_COMPONENT_IDS,
        *DEPENDENT_COMPONENT_IDS,
        *(f"segdup:{gene}" for gene in genes),
        *ordered_optional,
    )
    disabled = tuple(gene for gene in SUPPORTED_SEGDUP_GENES if gene not in set(genes))
    return {
        "schema": EXPECTATION_SCHEMA,
        "analysis_unit_uid": unit,
        "sample_id": sample,
        "configured_component_ids": list(configured),
        "configured_segdup_genes": list(genes),
        "configured_optional_component_ids": list(ordered_optional),
        "not_configured": [
            {
                "component_id": f"segdup:{gene}",
                "status": "NOT_CONFIGURED",
                "reason_code": "DISABLED_BY_SENTDHIOMR2_SEGDUP_GENES",
            }
            for gene in disabled
        ]
        + [
            {
                "component_id": component,
                "status": "NOT_CONFIGURED",
                "reason_code": "OPTIONAL_COMPONENT_NOT_CONFIGURED",
            }
            for component in OPTIONAL_COMPONENT_IDS
            if component not in {_optional_family(value) for value in ordered_optional}
        ],
    }


def validate_expectations(raw: object) -> dict[str, object]:
    if not isinstance(raw, dict) or set(raw) != {
        "schema",
        "analysis_unit_uid",
        "sample_id",
        "configured_component_ids",
        "configured_segdup_genes",
        "configured_optional_component_ids",
        "not_configured",
    }:
        raise Hiomr2ComponentExpectationError(
            "component expectation fields differ from the schema"
        )
    if raw.get("schema") != EXPECTATION_SCHEMA:
        raise Hiomr2ComponentExpectationError(
            f"component expectations must use {EXPECTATION_SCHEMA!r}"
        )
    expected = build_expectations(
        analysis_unit_uid=_safe(raw.get("analysis_unit_uid"), "analysis_unit_uid"),
        sample_id=_safe(raw.get("sample_id"), "sample_id"),
        configured_segdup_genes=list(raw.get("configured_segdup_genes") or []),
        configured_optional_component_ids=list(
            raw.get("configured_optional_component_ids") or []
        ),
    )
    if raw != expected:
        raise Hiomr2ComponentExpectationError(
            "component expectations are inconsistent with configured SegDup genes"
        )
    return expected


def write_expectations(path: Path | str, payload: Mapping[str, object]) -> Path:
    validated = validate_expectations(dict(payload))
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(validated, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    return output


def load_expectations(path: Path | str) -> dict[str, object]:
    source = Path(path)
    if source.is_symlink() or not source.is_file() or source.stat().st_size <= 0:
        raise Hiomr2ComponentExpectationError(
            f"component expectations must be a non-empty regular file: {source}"
        )
    try:
        return validate_expectations(json.loads(source.read_text(encoding="utf-8")))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise Hiomr2ComponentExpectationError(
            f"cannot parse component expectations {source}: {exc}"
        ) from exc
