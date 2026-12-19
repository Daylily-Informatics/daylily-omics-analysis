"""Observed X/Y routing and auditable Sentieon Hybrid BED selection."""

from __future__ import annotations

import csv
import json
import math
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Sequence

ROUTING_SCHEMA = "dayoa.hiomr2_observed_sex_routing/1.0"
CONTIG_MANIFEST_SCHEMA = "dayoa.hiomr2_routing_contigs/1.0"
INFERENCE_PROFILE = "dayoa-wgs-sex-complement-v1"
NTC_TECHNICAL_REASON = "NTC_EXPLICIT_TECHNICAL_XY"
CALLABLE_COMPLEMENTS = frozenset(("X", "XX", "XXX", "XY", "XXY", "XYY", "XXYY", "XXXY"))
MISSING_REPORTED_SEX = frozenset(
    ("", "na", "n/a", "none", "null", "unknown", "unk", "0")
)
REPORTED_ALIASES = {
    "female": "female",
    "f": "female",
    "2": "female",
    "male": "male",
    "m": "male",
    "1": "male",
}
TIDDIT_FIELDS = ("Chromosome", "Ploidy", "Ploidy_rounded", "Mean_coverage")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+-]*$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class Hiomr2ObservedSexError(RuntimeError):
    """Raised when observed-sex routing evidence is incomplete or inconsistent."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_id(value: object, field: str) -> str:
    text = str(value or "").strip()
    if SAFE_ID_RE.fullmatch(text) is None:
        raise Hiomr2ObservedSexError(
            f"{field} must be a non-empty stable identifier: {text!r}"
        )
    return text


def _source_file(path: Path | str, label: str) -> Path:
    source = Path(path)
    if not source.is_file() or source.stat().st_size <= 0:
        raise Hiomr2ObservedSexError(f"missing or empty {label}: {source}")
    return source.resolve()




def _file_evidence(path: Path | str, label: str) -> dict[str, object]:
    source = _source_file(path, label)
    return {
        "path": str(source),
        "bytes": source.stat().st_size,
        "sha256": None,
    }


def normalize_reported_sex(raw: object) -> tuple[str, str]:
    token = str(raw or "").strip().lower()
    if token in MISSING_REPORTED_SEX:
        return "", "missing"
    if token in REPORTED_ALIASES:
        return REPORTED_ALIASES[token], "valid"
    return "", "invalid"


def _finite_float(value: object, field: str) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise Hiomr2ObservedSexError(
            f"TIDDIT {field} must be numeric, observed {value!r}"
        ) from exc
    if not math.isfinite(parsed):
        raise Hiomr2ObservedSexError(
            f"TIDDIT {field} must be finite, observed {value!r}"
        )
    return parsed


def _rounded_int(value: object, field: str) -> int:
    parsed = _finite_float(value, field)
    if not parsed.is_integer():
        raise Hiomr2ObservedSexError(
            f"TIDDIT {field} must be an integer, observed {value!r}"
        )
    return int(parsed)


def _normalize_contig(value: object) -> str:
    contig = str(value or "").strip()
    if contig.lower().startswith("chr"):
        contig = contig[3:]
    return contig.upper()


def parse_tiddit_sex_ploidy(path: Path | str) -> dict[str, object]:
    source = _source_file(path, "TIDDIT ploidy table")
    with source.open(newline="", encoding="utf-8") as handle:
        lines = [line for line in handle if not line.startswith("@")]
    reader = csv.DictReader(lines, delimiter="\t")
    if tuple(reader.fieldnames or ()) != TIDDIT_FIELDS:
        raise Hiomr2ObservedSexError(
            "TIDDIT ploidy header mismatch: "
            f"expected={TIDDIT_FIELDS!r}, observed={tuple(reader.fieldnames or ())!r}"
        )
    selected: dict[str, dict[str, object]] = {}
    for row in reader:
        contig = _normalize_contig(row["Chromosome"])
        if contig not in {"X", "Y"}:
            continue
        if contig in selected:
            raise Hiomr2ObservedSexError(
                f"TIDDIT ploidy has duplicate normalized chromosome {contig}"
            )
        selected[contig] = {
            "ploidy": _finite_float(row["Ploidy"], f"{contig}.Ploidy"),
            "ploidy_rounded": _rounded_int(
                row["Ploidy_rounded"], f"{contig}.Ploidy_rounded"
            ),
            "mean_coverage": _finite_float(
                row["Mean_coverage"], f"{contig}.Mean_coverage"
            ),
        }
    missing = sorted({"X", "Y"} - set(selected))
    if missing:
        raise Hiomr2ObservedSexError(
            f"TIDDIT ploidy is missing sex chromosome(s): {missing}"
        )
    x_round = int(selected["X"]["ploidy_rounded"])
    y_round = int(selected["Y"]["ploidy_rounded"])
    if y_round > 0:
        inferred = "XY"
        callability = "conclusive"
    elif x_round > 0 and y_round == 0:
        inferred = "XX"
        callability = "conclusive"
    else:
        inferred = ""
        callability = "inconclusive"
    return {
        "status": "AVAILABLE",
        "source": _file_evidence(source, "TIDDIT ploidy table"),
        "x": selected["X"],
        "y": selected["Y"],
        "qc_routing_sex": inferred,
        "callability": callability,
    }


def unavailable_tiddit_sex_ploidy() -> dict[str, object]:
    """Represent TIDDIT as deferred QC without making it a routing input."""

    empty = {"ploidy": None, "ploidy_rounded": None, "mean_coverage": None}
    return {
        "status": "NOT_EVALUATED_AT_ROUTING",
        "source": None,
        "x": dict(empty),
        "y": dict(empty),
        "qc_routing_sex": "",
        "callability": "not_evaluated",
        "comparison_to_observed_routing": "NOT_EVALUATED",
    }


def _load_inference(path: Path | str) -> tuple[Path, dict[str, object]]:
    source = _source_file(path, "observed-sex inference")
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise Hiomr2ObservedSexError(
            f"cannot parse observed-sex inference {source}: {exc}"
        ) from exc
    if not isinstance(payload, dict) or payload.get("profile_id") != INFERENCE_PROFILE:
        raise Hiomr2ObservedSexError(
            f"observed-sex inference must use profile_id={INFERENCE_PROFILE!r}"
        )
    for field in ("analysis_unit_uid", "sample_id", "inference_status", "reason_codes"):
        if field not in payload:
            raise Hiomr2ObservedSexError(
                f"observed-sex inference is missing required field {field!r}"
            )
    if not isinstance(payload.get("observed_metrics"), dict):
        raise Hiomr2ObservedSexError(
            "observed-sex inference requires observed_metrics object"
        )
    if not isinstance(payload.get("reason_codes"), list) or not all(
        isinstance(code, str) and code for code in payload["reason_codes"]
    ):
        raise Hiomr2ObservedSexError(
            "observed-sex inference reason_codes must be non-empty strings"
        )
    return source, payload


def _deduplicated(values: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def build_routing_receipt(
    *,
    inference_path: Path | str,
    reported_biological_sex: str,
    female_diploid_bed: Path | str,
    male_diploid_bed: Path | str,
    male_haploid_bed: Path | str,
    tiddit_ploidy_path: Path | str | None = None,
    generated_at_utc: str | None = None,
) -> dict[str, object]:
    """Build one routing decision from observed X/Y evidence only."""

    inference_source, inference = _load_inference(inference_path)
    analysis_unit_uid = _safe_id(inference["analysis_unit_uid"], "analysis_unit_uid")
    sample_id = _safe_id(inference["sample_id"], "sample_id")
    metrics = dict(inference["observed_metrics"])
    complement = str(inference.get("inferred_sex_chromosome_complement") or "")
    inference_status = str(inference.get("inference_status") or "")
    x_copy_state = metrics.get("x_copy_state")
    y_copy_state = metrics.get("y_copy_state")
    x_callable = inference_status == "callable" and isinstance(x_copy_state, int)
    y_callable = inference_status == "callable" and isinstance(y_copy_state, int)

    fallback_reasons: list[str] = []
    if inference_status != "callable":
        fallback_reasons.append("OBSERVED_XY_INFERENCE_NOT_CALLABLE")
    if not x_callable:
        fallback_reasons.append("OBSERVED_X_INCONCLUSIVE")
    if not y_callable:
        fallback_reasons.append("OBSERVED_Y_INCONCLUSIVE")
    if complement not in CALLABLE_COMPLEMENTS:
        fallback_reasons.append("OBSERVED_COMPLEMENT_UNSUPPORTED")

    if not fallback_reasons and "Y" in complement:
        routing_sex = "XY"
        routing_status = "observed"
    elif not fallback_reasons and set(complement) == {"X"}:
        routing_sex = "XX"
        routing_status = "observed"
    else:
        routing_sex = "XY"
        routing_status = "fallback"
        fallback_reasons.extend(str(code) for code in inference["reason_codes"])
    fallback_reasons = _deduplicated(fallback_reasons)
    routing_display = routing_sex if routing_status == "observed" else "XY(fallback)"

    reported_normalized, reported_status = normalize_reported_sex(
        reported_biological_sex
    )
    reported_routing = {
        "female": "XX",
        "male": "XY",
    }.get(reported_normalized, "")
    if reported_status == "missing":
        reported_comparison = "NOT_CONFIGURED"
    elif reported_status == "invalid":
        reported_comparison = "DISAGREE"
    elif reported_routing == routing_sex:
        reported_comparison = "AGREE"
    else:
        reported_comparison = "DISAGREE"

    if tiddit_ploidy_path is None:
        tiddit = unavailable_tiddit_sex_ploidy()
        tiddit_comparison = "NOT_EVALUATED"
    else:
        tiddit = parse_tiddit_sex_ploidy(tiddit_ploidy_path)
        if tiddit["callability"] != "conclusive":
            tiddit_comparison = "INCONCLUSIVE"
        elif tiddit["qc_routing_sex"] == routing_sex:
            tiddit_comparison = "AGREE"
        else:
            tiddit_comparison = "DISAGREE"
        tiddit["comparison_to_observed_routing"] = tiddit_comparison

    female_bed = _file_evidence(female_diploid_bed, "female diploid BED")
    male_bed = _file_evidence(male_diploid_bed, "male diploid BED")
    haploid_bed = _file_evidence(male_haploid_bed, "male haploid BED")
    selected_beds: dict[str, object]
    if routing_sex == "XX":
        selected_beds = {"diploid": female_bed, "haploid": None}
    else:
        selected_beds = {"diploid": male_bed, "haploid": haploid_bed}

    report_reasons = []
    if routing_status == "fallback":
        report_reasons.append("ROUTING_FALLBACK")
    if reported_status == "invalid":
        report_reasons.append("REPORTED_SEX_INVALID")
    elif reported_comparison == "DISAGREE":
        report_reasons.append("REPORTED_SEX_DISAGREES")
    if tiddit_comparison == "DISAGREE":
        report_reasons.append("TIDDIT_PLOIDY_DISAGREES")
    elif tiddit_comparison == "INCONCLUSIVE":
        report_reasons.append("TIDDIT_PLOIDY_INCONCLUSIVE")
    if report_reasons:
        report_status = "FAIL"
    elif reported_status == "missing":
        report_status = "NOT_CONFIGURED"
    else:
        report_status = "PASS"

    receipt = {
        "schema": ROUTING_SCHEMA,
        "analysis_unit_uid": analysis_unit_uid,
        "sample_id": sample_id,
        "observed_evidence": {
            "source": _file_evidence(inference_source, "observed-sex inference"),
            "profile_id": inference["profile_id"],
            "inference_status": inference_status,
            "reason_codes": list(inference["reason_codes"]),
            "x": {
                "copy_state": x_copy_state,
                "copy_number": metrics.get("indexcov_cn_x"),
                "callable": x_callable,
            },
            "y": {
                "copy_state": y_copy_state,
                "copy_number": metrics.get("indexcov_cn_y"),
                "callable": y_callable,
            },
        },
        "observed_complement": complement,
        "routing_sex": routing_sex,
        "routing_status": routing_status,
        "routing_display": routing_display,
        "fallback_reason_codes": fallback_reasons,
        "reported_sex": {
            "raw": str(reported_biological_sex or ""),
            "normalized": reported_normalized,
            "status": reported_status,
            "comparison_to_observed_routing": reported_comparison,
        },
        "tiddit_ploidy": tiddit,
        "selected_beds": selected_beds,
        "report_status": report_status,
        "report_reason_codes": report_reasons,
        "generated_at_utc": generated_at_utc or _utc_now(),
    }
    return validate_routing_receipt(receipt, validate_files=True)


def build_ntc_technical_routing_receipt(
    *,
    analysis_unit_uid: str,
    sample_id: str,
    is_negative_control: bool,
    reported_biological_sex: str,
    female_diploid_bed: Path | str,
    male_diploid_bed: Path | str,
    male_haploid_bed: Path | str,
    inference_path: Path | str | None = None,
    generated_at_utc: str | None = None,
) -> dict[str, object]:
    """Route an explicitly designated NTC without inventing observed sex.

    An optional, explicitly supplied inference remains unmodified evidence.
    There is no lookup or dependency on inference when it was not supplied.
    """

    unit = _safe_id(analysis_unit_uid, "analysis_unit_uid")
    sample = _safe_id(sample_id, "sample_id")
    if is_negative_control is not True:
        raise Hiomr2ObservedSexError("technical XY requires IS_NEGATIVE_CONTROL=true")
    if inference_path is not None:
        receipt = build_routing_receipt(
            inference_path=inference_path,
            reported_biological_sex=reported_biological_sex,
            female_diploid_bed=female_diploid_bed,
            male_diploid_bed=male_diploid_bed,
            male_haploid_bed=male_haploid_bed,
            generated_at_utc=generated_at_utc,
        )
        if (receipt["analysis_unit_uid"], receipt["sample_id"]) != (unit, sample):
            raise Hiomr2ObservedSexError("NTC inference identity does not match the selected AU")
    else:
        normalized, status = normalize_reported_sex(reported_biological_sex)
        empty_chromosome = {"copy_state": None, "copy_number": None, "callable": False}
        receipt = {
            "schema": ROUTING_SCHEMA,
            "analysis_unit_uid": unit,
            "sample_id": sample,
            "observed_evidence": {
                "source": None,
                "profile_id": INFERENCE_PROFILE,
                "inference_status": "not_assessed",
                "reason_codes": [NTC_TECHNICAL_REASON],
                "x": dict(empty_chromosome),
                "y": dict(empty_chromosome),
            },
            "observed_complement": "",
            "reported_sex": {
                "raw": str(reported_biological_sex or ""),
                "normalized": normalized,
                "status": status,
            },
            "tiddit_ploidy": unavailable_tiddit_sex_ploidy(),
            "generated_at_utc": generated_at_utc or _utc_now(),
        }
    receipt.update({
        "routing_sex": "XY",
        "routing_status": "technical_override",
        "routing_display": "XY(technical NTC)",
        "fallback_reason_codes": [],
        "technical_routing": {
            "control_type": "NTC",
            "is_negative_control": True,
            "config_key": "sentdhiomr2.ntc_technical_sex_by_analysis_unit",
            "reason_code": NTC_TECHNICAL_REASON,
        },
        "selected_beds": {
            "diploid": _file_evidence(male_diploid_bed, "male diploid BED"),
            "haploid": _file_evidence(male_haploid_bed, "male haploid BED"),
        },
        "report_status": "NOT_ASSESSABLE",
        "report_reason_codes": [NTC_TECHNICAL_REASON],
    })
    receipt["reported_sex"]["comparison_to_observed_routing"] = "NOT_ASSESSABLE"
    return validate_routing_receipt(receipt, validate_files=True)


def _validate_file_evidence(
    raw: object, label: str, validate_files: bool
) -> dict[str, object]:
    if not isinstance(raw, dict) or set(raw) != {"path", "bytes", "sha256"}:
        raise Hiomr2ObservedSexError(
            f"{label} must contain exactly path, bytes, and sha256"
        )
    path = Path(str(raw.get("path") or ""))
    byte_count = raw.get("bytes")
    digest = str(raw.get("sha256") or "")
    if not path.is_absolute() or not isinstance(byte_count, int) or byte_count <= 0:
        raise Hiomr2ObservedSexError(f"{label} has invalid path or byte count")
    if digest and SHA256_RE.fullmatch(digest) is None:
        raise Hiomr2ObservedSexError(f"{label} has invalid sha256")
    if validate_files:
        source = _source_file(path, label)
        if (source.stat().st_size != byte_count):
            raise Hiomr2ObservedSexError(
                f"{label} no longer matches its recorded size/checksum: {source}"
            )
    return {"path": str(path), "bytes": byte_count, "sha256": digest}


def validate_routing_receipt(
    raw: object,
    *,
    validate_files: bool = True,
) -> dict[str, object]:
    if not isinstance(raw, dict) or raw.get("schema") != ROUTING_SCHEMA:
        raise Hiomr2ObservedSexError(
            f"routing receipt must use schema={ROUTING_SCHEMA!r}"
        )
    _safe_id(raw.get("analysis_unit_uid"), "analysis_unit_uid")
    _safe_id(raw.get("sample_id"), "sample_id")
    routing_sex = str(raw.get("routing_sex") or "")
    routing_status = str(raw.get("routing_status") or "")
    display = str(raw.get("routing_display") or "")
    if routing_sex not in {"XX", "XY"}:
        raise Hiomr2ObservedSexError("routing_sex must be XX or XY")
    if routing_status not in {"observed", "fallback", "technical_override"}:
        raise Hiomr2ObservedSexError("invalid routing_status")
    technical = routing_status == "technical_override"
    expected_display = (
        "XY(technical NTC)" if technical else
        routing_sex if routing_status == "observed" else "XY(fallback)"
    )
    if display != expected_display or (
        routing_status in {"fallback", "technical_override"} and routing_sex != "XY"
    ):
        raise Hiomr2ObservedSexError(
            "routing_display is inconsistent with routing_sex/routing_status"
        )
    fallback = raw.get("fallback_reason_codes")
    if not isinstance(fallback, list) or not all(
        isinstance(code, str) and code for code in fallback
    ):
        raise Hiomr2ObservedSexError("fallback_reason_codes must be a list of strings")
    if (routing_status == "fallback") != bool(fallback):
        raise Hiomr2ObservedSexError(
            "fallback routing and fallback_reason_codes must be present together"
        )

    observed = raw.get("observed_evidence")
    if not isinstance(observed, dict):
        raise Hiomr2ObservedSexError("observed_evidence must be an object")
    if technical:
        expected_technical = {
            "control_type": "NTC",
            "is_negative_control": True,
            "config_key": "sentdhiomr2.ntc_technical_sex_by_analysis_unit",
            "reason_code": NTC_TECHNICAL_REASON,
        }
        if (raw.get("technical_routing") != expected_technical
                or raw.get("report_status") != "NOT_ASSESSABLE"
                or raw.get("report_reason_codes") != [NTC_TECHNICAL_REASON]
                or not isinstance(raw.get("reported_sex"), dict)
                or raw["reported_sex"].get("comparison_to_observed_routing") != "NOT_ASSESSABLE"):
            raise Hiomr2ObservedSexError("technical NTC routing requires explicit provenance and NOT_ASSESSABLE sex QC")
    elif "technical_routing" in raw or raw.get("report_status") == "NOT_ASSESSABLE":
        raise Hiomr2ObservedSexError("technical NTC fields require technical_override routing")
    if technical and observed.get("source") is None:
        empty_chromosome = {"copy_state": None, "copy_number": None, "callable": False}
        if (observed != {
                "source": None, "profile_id": INFERENCE_PROFILE,
                "inference_status": "not_assessed", "reason_codes": [NTC_TECHNICAL_REASON],
                "x": empty_chromosome, "y": empty_chromosome,
            } or raw.get("observed_complement") != ""):
            raise Hiomr2ObservedSexError("unassessed NTC evidence must not contain observed sex values")
    else:
        _validate_file_evidence(observed.get("source"), "observed evidence", validate_files)
    tiddit = raw.get("tiddit_ploidy")
    expected_tiddit_keys = {
        "status",
        "source",
        "x",
        "y",
        "qc_routing_sex",
        "callability",
        "comparison_to_observed_routing",
    }
    if not isinstance(tiddit, dict) or set(tiddit) != expected_tiddit_keys:
        raise Hiomr2ObservedSexError(
            "tiddit_ploidy must contain the complete deferred/available QC schema"
        )
    tiddit_status = tiddit.get("status")
    if tiddit_status == "AVAILABLE":
        _validate_file_evidence(
            tiddit.get("source"), "TIDDIT ploidy evidence", validate_files
        )
    elif tiddit_status == "NOT_EVALUATED_AT_ROUTING":
        if tiddit != unavailable_tiddit_sex_ploidy():
            raise Hiomr2ObservedSexError(
                "deferred TIDDIT routing evidence must use the canonical empty values"
            )
    else:
        raise Hiomr2ObservedSexError(
            "tiddit_ploidy.status must be AVAILABLE or NOT_EVALUATED_AT_ROUTING"
        )

    beds = raw.get("selected_beds")
    if not isinstance(beds, dict) or set(beds) != {"diploid", "haploid"}:
        raise Hiomr2ObservedSexError(
            "selected_beds must contain exactly diploid and haploid"
        )
    _validate_file_evidence(beds["diploid"], "selected diploid BED", validate_files)
    if routing_sex == "XX":
        if beds["haploid"] is not None:
            raise Hiomr2ObservedSexError("XX routing must not select a haploid BED")
    else:
        _validate_file_evidence(beds["haploid"], "selected haploid BED", validate_files)
    if raw.get("report_status") not in {"PASS", "FAIL", "NOT_CONFIGURED", "NOT_ASSESSABLE"}:
        raise Hiomr2ObservedSexError(
            "invalid report_status"
        )
    return dict(raw)


def load_routing_receipt(
    path: Path | str, *, validate_files: bool = True
) -> dict[str, object]:
    source = _source_file(path, "observed-sex routing receipt")
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise Hiomr2ObservedSexError(
            f"cannot parse observed-sex routing receipt {source}: {exc}"
        ) from exc
    return validate_routing_receipt(payload, validate_files=validate_files)


def write_routing_receipt(path: Path | str, payload: Mapping[str, object]) -> Path:
    validated = validate_routing_receipt(dict(payload), validate_files=True)
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(validated, handle, indent=2, sort_keys=True, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    return output


def hybrid_bed_argv(receipt: Mapping[str, object]) -> list[str]:
    validated = validate_routing_receipt(dict(receipt), validate_files=True)
    beds = validated["selected_beds"]
    argv = ["-b", str(beds["diploid"]["path"])]
    if validated["routing_sex"] == "XY":
        argv.extend(("--haploid_bed", str(beds["haploid"]["path"])))
    if "--interval" in argv:  # pragma: no cover - explicit contract invariant
        raise AssertionError("DayOA must not expose --interval")
    return argv


def tool_sex(receipt: Mapping[str, object], tool: str) -> str:
    validated = validate_routing_receipt(dict(receipt), validate_files=True)
    if tool not in {"derived_gender", "expansionhunter", "sentieon"}:
        raise Hiomr2ObservedSexError(f"unsupported sex-aware tool: {tool!r}")
    return "female" if validated["routing_sex"] == "XX" else "male"


def build_routing_contig_manifest(
    *,
    receipt: Mapping[str, object],
    reference_fai: Path | str,
) -> dict[str, object]:
    """Return selected BED contigs in exact reference FAI order."""

    validated = validate_routing_receipt(dict(receipt), validate_files=True)
    fai = _source_file(reference_fai, "reference FAI")
    ordered: list[str] = []
    seen: set[str] = set()
    with fai.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 2 or not fields[0]:
                raise Hiomr2ObservedSexError(
                    f"reference FAI line {line_number} is malformed: {fai}"
                )
            contig = fields[0]
            if contig in seen:
                raise Hiomr2ObservedSexError(
                    f"reference FAI contains duplicate contig {contig!r}"
                )
            try:
                length = int(fields[1])
            except ValueError as exc:
                raise Hiomr2ObservedSexError(
                    f"reference FAI has non-integer length for {contig!r}"
                ) from exc
            if length <= 0:
                raise Hiomr2ObservedSexError(
                    f"reference FAI has non-positive length for {contig!r}"
                )
            seen.add(contig)
            ordered.append(contig)

    selected: set[str] = set()
    beds = validated["selected_beds"]
    selected_evidence = [beds["diploid"]]
    if beds["haploid"] is not None:
        selected_evidence.append(beds["haploid"])
    for evidence in selected_evidence:
        bed = _source_file(str(evidence["path"]), "selected routing BED")
        with bed.open(encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip() or line.startswith(("#", "track", "browser")):
                    continue
                fields = line.rstrip("\n").split("\t")
                if len(fields) < 3:
                    raise Hiomr2ObservedSexError(
                        f"selected BED line {line_number} has fewer than 3 columns: {bed}"
                    )
                contig = fields[0]
                try:
                    start, end = int(fields[1]), int(fields[2])
                except ValueError as exc:
                    raise Hiomr2ObservedSexError(
                        f"selected BED line {line_number} has non-integer coordinates: {bed}"
                    ) from exc
                if contig not in seen or start < 0 or end <= start:
                    raise Hiomr2ObservedSexError(
                        "selected BED is incompatible with the active reference FAI: "
                        f"{bed}:{line_number}"
                    )
                selected.add(contig)
    contigs = [contig for contig in ordered if contig in selected]
    if not contigs:
        raise Hiomr2ObservedSexError("selected routing BEDs contain no FAI contigs")
    return {
        "schema": CONTIG_MANIFEST_SCHEMA,
        "analysis_unit_uid": validated["analysis_unit_uid"],
        "sample_id": validated["sample_id"],
        "routing_display": validated["routing_display"],
        "reference_fai": _file_evidence(fai, "reference FAI"),
        "selected_beds": validated["selected_beds"],
        "contigs": contigs,
    }


def write_routing_contig_manifest(
    path: Path | str, payload: Mapping[str, object]
) -> Path:
    if payload.get("schema") != CONTIG_MANIFEST_SCHEMA:
        raise Hiomr2ObservedSexError(
            f"routing contig manifest must use {CONTIG_MANIFEST_SCHEMA!r}"
        )
    contigs = payload.get("contigs")
    if (
        not isinstance(contigs, list)
        or not contigs
        or len(contigs) != len(set(contigs))
    ):
        raise Hiomr2ObservedSexError(
            "routing contig manifest contigs must be a non-empty unique list"
        )
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(dict(payload), handle, indent=2, sort_keys=True, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    return output
