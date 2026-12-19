"""The sole operator-supplied DayOA analysis configuration.

Records are kept in one JSON document. Scientific tables are projected in
memory; this module never stages files, discovers sources, or creates identities.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
import re
from pathlib import Path
from typing import Any, Mapping

from daylily_omics_analysis.budget_observation import budget_context

SCHEMA_VERSION = "dayoa.analysis_inputs.v1"
SCIENTIFIC_COLLECTIONS = (
    "specimens", "samples", "libraries", "sequencing_inputs",
    "analysis_units", "analysis_unit_inputs",
)
COLLECTIONS = ("runs", "sources", *SCIENTIFIC_COLLECTIONS)
ROOT_KEYS = frozenset(("schema_version", "kind", *COLLECTIONS, "settings", "provenance"))
RETIRED_SETTINGS = frozenset((
    "manifest_dir", "run_context_file", "run_context_only", "runtime_config_file",
    "sentdhiomr2_faithful_configfile", "solo_runtime_config_file",
    "bjuice_workflow_config_file", "contributing_data_receipt_file",
    "artifact_recovery_manifest", "inputs_json",
))
RETIRED_TABLES = (*SCIENTIFIC_COLLECTIONS, "units")
LOCATION_REFERENCE_FIELDS = {
    "runs": frozenset({"RUN_DIR", "SOURCE_S3_URI", "SEQUENCING_DATA_S3_URI", "SAMPLE_SHEET", "OUTPUT_ROOT"}),
    "sequencing_inputs": frozenset({
        "SOURCE_DATASET_URI", "ILMN_R1_PATH", "ILMN_R2_PATH", "PACBIO_R1_PATH", "PACBIO_R2_PATH",
        "ONT_R1_PATH", "ONT_R2_PATH", "UG_R1_PATH", "UG_R2_PATH", "ONT_BAM", "ONT_CRAM",
        "ROCHE_BAM", "ULTIMA_CRAM", "PB_BAM", "SR_VCF_PATH", "LR_VCF_PATH",
    }),
}
SOURCE_LOCATION_FIELDS = frozenset().union(*LOCATION_REFERENCE_FIELDS.values(), {
    "S3_URI", "URI", "FSX_PATH", "PATH", "WORKFLOW_PATH", "STAGED_FSX_PATH", "STAGED_S3_URI",
})
_MISSING = object()


class AnalysisInputsError(ValueError):
    """A single analysis JSON document is missing or invalid."""


@dataclass(frozen=True)
class AnalysisInputs:
    path: Path
    document: Mapping[str, Any]
    kind: str
    records: Mapping[str, tuple[dict[str, str], ...]]
    settings: Mapping[str, Any]
    provenance: Mapping[str, Any]
    manifests: Any

    @property
    def resolved_sources(self) -> tuple[dict[str, str], ...]:
        return self.records["sources"]


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise AnalysisInputsError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _reject_constant(value: str):
    raise AnalysisInputsError(f"invalid JSON numeric constant: {value}")


def _scalar(value: Any, location: str) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and (not isinstance(value, float) or math.isfinite(value)):
        return str(value)
    raise AnalysisInputsError(f"{location} must be a string, number, boolean or null")


def _pointer_parts(pointer: Any, location: str) -> tuple[str, ...]:
    if not isinstance(pointer, str) or not pointer.startswith("#/"):
        raise AnalysisInputsError(f"{location} requires an explicit local #/ JSON pointer")
    raw = pointer[2:].split("/")
    if any(re.search(r"~(?:[^01]|$)", part) for part in raw):
        raise AnalysisInputsError(f"{location} has invalid JSON pointer escaping: {pointer!r}")
    return tuple(part.replace("~1", "/").replace("~0", "~") for part in raw)


def _pointer_value(document: Mapping[str, Any], parts: tuple[str, ...], location: str):
    value: Any = document
    for part in parts:
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", part):
            index = int(part)
            if index >= len(value):
                raise AnalysisInputsError(f"{location} references an absent array member")
            value = value[index]
        else:
            raise AnalysisInputsError(f"{location} references a missing or non-traversable value")
    return value


def _resolve_location_reference(value: Mapping[str, Any], *, document: Mapping[str, Any], field: str, location: str) -> str:
    if set(value) != {"$ref"} or field not in SOURCE_LOCATION_FIELDS:
        raise AnalysisInputsError(f"{location} permits only a single $ref for a source location field")
    parts = _pointer_parts(value["$ref"], location)
    if (len(parts) != 3 or parts[0] not in LOCATION_REFERENCE_FIELDS
            or re.fullmatch(r"0|[1-9][0-9]*", parts[1]) is None
            or parts[2] not in LOCATION_REFERENCE_FIELDS[parts[0]]):
        raise AnalysisInputsError(f"{location} must reference an explicit canonical run or sequencing-input location")
    target = _pointer_value(document, parts, location)
    if not isinstance(target, str):
        raise AnalysisInputsError(f"{location} must reference a direct location string; reference chains are not supported")
    return target


def _resolve_settings_metadata(value: Any, document: Mapping[str, Any], location: str) -> Any:
    """Resolve only approved provenance settings refs; native receipts are untouched."""
    if isinstance(value, dict):
        if "$ref" in value:
            if set(value) != {"$ref"}:
                raise AnalysisInputsError(f"{location} settings reference must contain only $ref")
            parts = _pointer_parts(value["$ref"], location)
            if len(parts) < 2 or parts[0] != "settings":
                raise AnalysisInputsError(f"{location} settings reference must target #/settings/<path>")
            target = _pointer_value(document, parts, location)
            if isinstance(target, (dict, list)):
                raise AnalysisInputsError(f"{location} settings reference must target a direct scalar; containers and reference chains stay explicit")
            _scalar(target, location)
            return deepcopy(target)
        return {key: _resolve_settings_metadata(item, document, f"{location}/{key}") for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve_settings_metadata(item, document, f"{location}/{index}") for index, item in enumerate(value)]
    return deepcopy(value)


def _resolved_provenance(document: Mapping[str, Any]) -> dict[str, Any]:
    provenance = dict(document["provenance"])
    if "configuration_sources" in provenance:
        provenance["configuration_sources"] = _resolve_settings_metadata(
            provenance["configuration_sources"], document, "provenance.configuration_sources"
        )
    if isinstance(provenance.get("configuration_layers"), list):
        provenance["configuration_layers"] = [
            {**layer, "values": _resolve_settings_metadata(layer["values"], document, "provenance.configuration_layers.values")}
            if isinstance(layer, dict) and "values" in layer else deepcopy(layer)
            for layer in provenance["configuration_layers"]
        ]
    return provenance


def _settings_pointer(path: tuple[str, ...]) -> str:
    return "#/settings/" + "/".join(part.replace("~", "~0").replace("/", "~1") for part in path)


def _carry_settings_references(value: Any, original: Mapping[str, Any], effective: Mapping[str, Any]) -> Any:
    """Keep a prior reference only when materialization preserves its exact value."""
    if isinstance(value, dict):
        if set(value) == {"$ref"}:
            previous = _resolve_settings_metadata(value, original, "provenance.configuration_sources")
            parts = _pointer_parts(value["$ref"], "provenance.configuration_sources")
            current = _pointer_value({"settings": effective}, parts, "provenance.configuration_sources")
            return deepcopy(value if type(previous) is type(current) and previous == current else previous)
        return {key: _carry_settings_references(item, original, effective) for key, item in value.items()}
    if isinstance(value, list):
        return [_carry_settings_references(item, original, effective) for item in value]
    return deepcopy(value)


def _compact_settings_metadata(value: Any, effective: Any, path: tuple[str, ...] = ()) -> Any:
    """Preserve containers/order and reference identical scalar leaves only."""
    if isinstance(value, dict):
        if set(value) == {"$ref"}:
            return deepcopy(value)
        return {
            key: _compact_settings_metadata(item, effective.get(key, _MISSING) if isinstance(effective, dict) else _MISSING, (*path, str(key)))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _compact_settings_metadata(item, effective[index] if isinstance(effective, list) and index < len(effective) else _MISSING, (*path, str(index)))
            for index, item in enumerate(value)
        ]
    if path and type(value) is type(effective) and value == effective:
        return {"$ref": _settings_pointer(path)}
    return deepcopy(value)


def _records(value: Any, name: str, *, document: Mapping[str, Any]) -> tuple[dict[str, str], ...]:
    if not isinstance(value, list):
        raise AnalysisInputsError(f"{name} must be an array of record objects")
    result = []
    for index, record in enumerate(value):
        if not isinstance(record, dict):
            raise AnalysisInputsError(f"{name}[{index}] must be an object")
        row = {}
        for key, field in record.items():
            if not key or key != key.upper() or key != key.strip():
                raise AnalysisInputsError(f"{name}[{index}] field names must use canonical uppercase names: {key!r}")
            location = f"{name}[{index}].{key}"
            if name == "sources" and isinstance(field, dict):
                field = _resolve_location_reference(field, document=document, field=key, location=location)
            row[key] = _scalar(field, location)
        result.append(row)
    return tuple(result)


def _reject_retired_settings(settings: Mapping[str, Any]) -> None:
    retired = sorted(
        key for key in settings
        if key in RETIRED_SETTINGS or any(
            key == f"{stem}_table" or key.endswith(f"_{stem}_table")
            for stem in RETIRED_TABLES
        )
    )
    if retired:
        raise AnalysisInputsError(
            "retired external input/configuration selectors are not supported: "
            + ", ".join(retired) + "; put records, settings and provenance in controller_analysis_units_inputs.json"
        )
    for label, parent, key in (
        ("multiqc_qc.contributing_data.receipt", settings.get("multiqc_qc", {}).get("contributing_data", {}) if isinstance(settings.get("multiqc_qc"), dict) else {}, "receipt"),
        ("hybrid_pangenome.contributing_data_receipt", settings.get("hybrid_pangenome", {}), "contributing_data_receipt"),
    ):
        if isinstance(parent, dict) and key in parent:
            raise AnalysisInputsError(f"settings.{label} is retired; embed provenance.contributing_data and retain original selectors in provenance.configuration_sources")


def load_analysis_inputs(path: str | Path) -> AnalysisInputs:
    source = Path(path).expanduser().resolve()
    if not source.is_file() or source.suffix.lower() != ".json":
        raise AnalysisInputsError(f"--inputs-json requires one JSON file, not a TSV file or directory: {source}")
    try:
        document = json.loads(source.read_text(encoding="utf-8"), object_pairs_hook=_unique_object,
                              parse_constant=_reject_constant)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise AnalysisInputsError(f"cannot read analysis inputs JSON {source}: {exc}") from exc
    if not isinstance(document, dict):
        raise AnalysisInputsError("analysis inputs JSON must contain an object")
    missing = sorted(ROOT_KEYS - set(document))
    unknown = sorted(set(document) - ROOT_KEYS)
    if missing or unknown:
        raise AnalysisInputsError(f"analysis inputs root keys differ from {SCHEMA_VERSION}: missing={missing}, unsupported={unknown}")
    if document["schema_version"] != SCHEMA_VERSION:
        raise AnalysisInputsError(f"schema_version must be {SCHEMA_VERSION!r}")
    kind = document["kind"]
    if not isinstance(kind, str) or kind not in {"analysis", "run_qc"}:
        raise AnalysisInputsError("kind must be analysis or run_qc")
    for key in ("settings", "provenance"):
        if not isinstance(document[key], dict):
            raise AnalysisInputsError(f"{key} must be an object")
    _reject_retired_settings(document["settings"])
    records = {name: _records(document[name], name, document=document) for name in COLLECTIONS}
    manifests = None
    if kind == "run_qc":
        if not records["runs"]:
            raise AnalysisInputsError("run_qc requires at least one runs record")
        populated = [name for name in SCIENTIFIC_COLLECTIONS if records[name]]
        if populated:
            raise AnalysisInputsError("run_qc must not mix scientific record collections: " + ", ".join(populated))
    else:
        from daylily_omics_analysis.manifest_contract import validate_manifest_rows
        manifests = validate_manifest_rows(
            {f"{name}.tsv": records[name] for name in SCIENTIFIC_COLLECTIONS},
            source_path=source,
            allow_reference_ont_fastq=(document["provenance"].get("permitted_target") == "prepare_giab_sku5x_inputs"
                                       and document["provenance"].get("purpose") == "engineering_exercise"
                                       and document["provenance"].get("historical_reference_only") is True),
        )
    return AnalysisInputs(source, document, kind, records, document["settings"], _resolved_provenance(document), manifests)


def merge_settings(config: dict, settings: Mapping[str, Any]) -> None:
    """Merge explicit per-analysis values over repository tool/profile defaults."""
    for key, value in settings.items():
        if isinstance(value, dict) and isinstance(config.get(key), dict):
            merge_settings(config[key], value)
        else:
            config[key] = deepcopy(value)


def validation_receipt(inputs: AnalysisInputs) -> dict[str, Any]:
    return {
        "schema_version": "dayoa.analysis_inputs.validation.v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "inputs_json": str(inputs.path),
        "input_schema_version": SCHEMA_VERSION,
        "kind": inputs.kind,
        "row_counts": {name: len(rows) for name, rows in inputs.records.items()},
        "invariants": {"provider_neutral": True, "network_accessed": False,
                       "identifiers_created": False, "identifiers_rewritten": False},
    }


def freeze_analysis_inputs(
    path: str | Path, *, profile: str, biome: str, source_version: str,
    source_commit: str, genome_build: str, in_place: bool = False,
    output: str | Path | None = None,
) -> dict[str, Any]:
    """Materialize complete selected settings once, before a dry proof is sealed.

    An already materialized document is an idempotent native success only for
    the identical declared source/profile/build and effective settings. A change
    needs a deliberately new input configuration rather than rebinding a capsule.
    """
    import yaml
    from daylily_omics_analysis.manifest_contract import _atomic_json

    inputs = load_analysis_inputs(path)
    for name, value in (("profile", profile), ("biome", biome), ("genome_build", genome_build)):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
            raise AnalysisInputsError(f"freeze requires an explicit safe {name}")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", source_version):
        raise AnalysisInputsError("freeze requires the exact numeric source release version")
    if not re.fullmatch(r"[0-9a-f]{40,64}", source_commit):
        raise AnalysisInputsError("freeze requires the full immutable source commit")
    if in_place == (output is not None):
        raise AnalysisInputsError("freeze requires exactly one of --in-place or --output")
    destination = inputs.path if in_place else Path(output).expanduser().resolve()
    if destination != inputs.path and destination.exists():
        raise AnalysisInputsError(f"freeze output already exists: {destination}")
    identity = {
        "source_version": source_version, "source_commit": source_commit,
        "profile": profile, "biome": biome, "genome_build": genome_build,
    }
    existing = inputs.provenance.get("settings_materialization")
    if existing is not None:
        if (not isinstance(existing, dict)
                or existing.get("schema_version") != "dayoa.settings_materialization.v1"
                or existing.get("identity") != identity
                or existing.get("effective_settings") != inputs.settings):
            raise AnalysisInputsError("materialized settings or source/profile/build changed; create a deliberate new controller input configuration")
        if destination != inputs.path:
            raise AnalysisInputsError("a materialized controller configuration cannot be rebound to a new output")
        return {"schema_version": "dayoa.settings_materialization.result.v1", "status": "ALREADY_MATERIALIZED",
                "inputs_json": str(inputs.path), **identity}

    clone_root = inputs.path.parent.parent
    if inputs.path.parent != clone_root / "config":
        raise AnalysisInputsError("freeze input must be inside the analysis clone's config directory")
    generation = inputs.settings.get("recipe_generation")
    if generation not in {"prodv3", "bjuice-1.0-frozen"}:
        raise AnalysisInputsError(
            "DayOA requires settings.recipe_generation to be prodv3 or bjuice-1.0-frozen"
        )
    if generation == "prodv3" and "sentdhiomr2" in inputs.settings.get("snv_callers", []):
        raise AnalysisInputsError(
            "sentdhiomr2 belongs to the frozen Bjuice 1.0 recipe. "
            "The site-specific joint packaging profile is unavailable in this distribution."
        )
    layer_paths = (
        clone_root / "config/global.yaml",
        clone_root / "config" / f"global_{biome}.yaml",
        clone_root / "config/day_profiles" / profile / "rule_config.yaml",
        clone_root / "config/supporting_files" / f"{genome_build}_supporting_files.yaml",
    )
    if generation == "prodv3":
        layer_paths += (
            clone_root / "config/day_profiles/prodv3_defaults.yaml",
            clone_root / "config/day_profiles/prodv3_alignment.yaml",
            clone_root / "config/prodv3_sentieon.yaml",
            clone_root / "config/prodv3_cpu_tools.yaml",
        )
    effective: dict[str, Any] = {}
    layers = []
    for source in layer_paths:
        try:
            content = yaml.safe_load(source.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            raise AnalysisInputsError(f"cannot load selected configuration layer {source}: {exc}") from exc
        if not isinstance(content, dict):
            raise AnalysisInputsError(f"selected configuration layer must be a mapping: {source}")
        layers.append({"path": str(source.relative_to(clone_root)), "values": content, **identity})
        merge_settings(effective, content)
    layers.append({"path": str(inputs.path.relative_to(clone_root)) + "#/settings", "values": deepcopy(inputs.settings), **identity})
    merge_settings(effective, inputs.settings)
    declared_build = effective.get("genome_build")
    if declared_build not in (None, genome_build):
        raise AnalysisInputsError(f"declared settings.genome_build={declared_build!r} differs from selected build {genome_build!r}")
    effective["genome_build"] = genome_build
    selected_hybrid = inputs.settings.get("sentdhiomr2", {})
    for key in ("scoped_gvcf_shards", "faithful_hybrid_test"):
        if key in selected_hybrid:
            effective["sentdhiomr2"][key] = deepcopy(selected_hybrid[key])
    _reject_retired_settings(effective)
    document = deepcopy(inputs.document)
    original = deepcopy(inputs.document)
    original_layers = inputs.provenance.get("configuration_layers", [])
    if not isinstance(original_layers, list):
        raise AnalysisInputsError("provenance.configuration_layers must be an array")
    document["provenance"]["configuration_layers"] = [
        {**layer, "values": _compact_settings_metadata(layer["values"], effective)}
        if isinstance(layer, dict) and "values" in layer else deepcopy(layer)
        for layer in original_layers + layers
    ]
    if "configuration_sources" in document["provenance"]:
        configuration_sources = _carry_settings_references(
            document["provenance"]["configuration_sources"], inputs.document, effective
        )
        document["provenance"]["configuration_sources"] = {
            name: _compact_settings_metadata(values, effective)
            for name, values in configuration_sources.items()
        } if isinstance(configuration_sources, dict) else configuration_sources
    migration_path = clone_root / "config/analysis_input_migration_provenance.json"
    try:
        migration = json.loads(migration_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise AnalysisInputsError(f"cannot load declared input migration provenance {migration_path}: {exc}") from exc
    selected_paths = {str(source.relative_to(clone_root)) for source in layer_paths}
    migration["fields"] = [entry for entry in migration["fields"] if entry["selected_path"] in selected_paths]
    if "retired_configuration_fields" in document["provenance"]:
        raise AnalysisInputsError("retired_configuration_fields is owned by native settings materialization")
    document["provenance"]["retired_configuration_fields"] = migration
    document["provenance"]["settings_materialization"] = {
        "schema_version": "dayoa.settings_materialization.v1", "identity": identity,
        "source_document": original, "effective_settings": deepcopy(effective),
    }
    document["provenance"]["execution_context"] = {
        "schema_version": "dayoa.execution_context.v1",
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "source": "DYEC environment at first settings materialization",
        # DYEC's cost contract binds the exact cluster name as its budget name.
        "cluster_name": os.environ.get("DYEC_CLUSTER_BUDGET_NAME"),
        "cost_center": {"name": os.environ.get("DYEC_COST_CENTER_NAME")},
        "cluster_budget": budget_context(),
    }
    document["settings"] = effective
    _atomic_json(destination, document)
    return {"schema_version": "dayoa.settings_materialization.result.v1", "status": "MATERIALIZED",
            "inputs_json": str(destination), "configuration_layer_count": len(layers), **identity}
