"""Explicit execution policy for native DRAGEN DNA workloads."""

from copy import deepcopy
import json
from pathlib import Path, PurePosixPath

DRAGEN_PARTITION = "dragen-ondemand"
NATIVE_RUNTIME_TEMPLATE_SCHEMA = "dayoa.dragen_native_runtime_template.v1"


def require_dragen_partition(value: object) -> str:
    """Require the on-demand FPGA queue; never substitute a Spot queue."""
    if value != DRAGEN_PARTITION:
        raise ValueError(
            "Native DRAGEN DNA execution requires partition "
            f"{DRAGEN_PARTITION!r}; got {value!r}."
        )
    return DRAGEN_PARTITION


def build_native_runtime(manifests, template, analysis_root):
    """Bind explicit source-analysis settings to the owning resolved workflow IDs.

    The manifest resolver owns identity construction. This materializer never
    substitutes source ANALYSIS_ID strings for resolved ANALYSIS_UNIT_UIDs.
    """
    from daylily_omics_analysis.analysis_input_resolver import resolve_analysis_units
    from daylily_omics_analysis.manifest_contract import MANIFEST_ORDER
    from daylily_omics_analysis.solo_giab import validate_configuration

    root = PurePosixPath(analysis_root)
    if (not isinstance(analysis_root, str) or not root.is_absolute()
            or ".." in root.parts or any(char in analysis_root for char in "\x00\n\r")
            or root.name == "daylily-omics-analysis"):
        raise ValueError("An explicit absolute analysis root, excluding the repository directory, is required")
    if not isinstance(template, dict) or template.get("schema_version") != NATIVE_RUNTIME_TEMPLATE_SCHEMA:
        raise ValueError(f"Native runtime template requires schema_version={NATIVE_RUNTIME_TEMPLATE_SCHEMA}")
    if set(template) != {"schema_version", "genome_build", "runtime", "analysis_units"}:
        raise ValueError("Native runtime template has missing or unexpected top-level settings")
    genome = template["genome_build"]
    if not isinstance(genome, str) or not genome or not all(c.isalnum() or c in "_-" for c in genome):
        raise ValueError("An explicit genome_build token is required")
    runtime = deepcopy(template["runtime"])
    if not isinstance(runtime, dict):
        raise ValueError("Native runtime template must contain an explicit runtime mapping")
    generated = {name.removesuffix(".tsv") + "_table" for name in MANIFEST_ORDER}
    if generated.intersection(runtime) or {"mgsuffix", "genome_build"}.intersection(runtime):
        raise ValueError("Manifest paths, output root and genome_build are owned by the materializer arguments")
    if (runtime["dragen_pipeline"] != {"mode": "native"}
            or runtime["dragen_pangenome"]["enabled"] is not True
            or runtime["dragen_pangenome"]["concordance_source"] != "all_callers"
            or runtime["dragen_postprocess"]["enabled"] is not True):
        raise ValueError("Native runtime requires enabled native all-callers and postprocessing")
    if (runtime["aligners"] != ["drbwa"] or runtime["dedupers"] != ["na"]
            or runtime["snv_callers"] != ["drgpg"] or runtime["sv_callers"] != ["tiddit"]):
        raise ValueError("Native full-pipeline runtime requires explicit drbwa/na/drgpg and TIDDIT selections")
    require_dragen_partition(runtime["dragen_pangenome"]["partition"])
    if "samples" in runtime["dragen_postprocess"] or "analysis_units" in runtime["concordance"]:
        raise ValueError("AU-keyed settings belong only in the explicit template analysis_units mapping")
    benchmark = runtime["dragen_postprocess"]["benchmark"]
    if "truthsets" in benchmark:
        raise ValueError("SV truth bindings belong only in template analysis_units")
    if not PurePosixPath(benchmark["reference_fasta"]).is_absolute():
        raise ValueError("An explicit absolute native QC/benchmark reference is required")
    units = resolve_analysis_units(manifests)
    requested = template["analysis_units"]
    if not isinstance(requested, dict) or set(requested) != {unit.analysis_id for unit in units}:
        raise ValueError("Template analysis_units must exactly match the source manifest ANALYSIS_UNIT_UID values (source ANALYSIS_ID)")
    repo = root / "daylily-omics-analysis"
    output_root = repo / "results/day" / genome
    runtime.update({name.removesuffix(".tsv") + "_table": "config/" + name for name in MANIFEST_ORDER})
    runtime.update(genome_build=genome, mgsuffix=str(output_root))
    native_samples, concordance_units, identities = {}, {}, []
    suffixes = {"bam": ".bam", "bai": ".bam.bai", "snv_vcf": ".hard-filtered.vcf.gz",
                "snv_tbi": ".hard-filtered.vcf.gz.tbi"}
    for caller in ("sv", "cnv", "cyto", "ploidy"):
        suffixes[f"dragen_{caller}_vcf"] = f".{caller}.vcf.gz"
        suffixes[f"dragen_{caller}_tbi"] = f".{caller}.vcf.gz.tbi"
    for unit in units:
        selected = requested[unit.analysis_id]
        if not isinstance(selected, dict) or set(selected) != {"benchmark_queries", "concordance"}:
            raise ValueError("Every source analysis requires benchmark_queries and concordance")
        queries = selected["benchmark_queries"]
        if (not isinstance(queries, list) or not all(isinstance(query, str) for query in queries)
                or len(queries) != len(set(queries))
                or not {"tiddit", "dragen_sv", "dragen_cnv"}.issubset(queries)
                or not set(queries).issubset({"tiddit", "dragen_sv", "dragen_cnv", "dragen_cyto", "dragen_ploidy"})):
            raise ValueError("Explicit native pipeline comparison queries are required")
        if not unit.inputs or any(item.role != "sr" for item in unit.inputs):
            raise ValueError("Native DRAGEN DNA runtime requires explicitly selected short-read inputs only")
        au = unit.analysis_unit_uid
        prefix = output_root / au / "align/drbwa/all_callers/drgpg" / au
        native_samples[au] = {role: str(prefix) + suffix for role, suffix in suffixes.items()}
        native_samples[au].update(vcf_sample=au, benchmark_queries=list(queries))
        concordance_units[au] = deepcopy(selected["concordance"])
        identities.append({"analysis_id": unit.analysis_id, "analysis_unit_uid": au})
    runtime["dragen_postprocess"]["samples"] = native_samples
    runtime["concordance"]["analysis_units"] = concordance_units
    return runtime, identities


def materialize_native_runtime(*, inputs_json, analysis_root, template_path, output):
    """Write one explicit offline JSON/YAML runtime; never edit a capsule."""
    from daylily_omics_analysis.analysis_inputs import load_analysis_inputs, merge_settings

    inputs = load_analysis_inputs(inputs_json)
    manifests = inputs.manifests
    if manifests is None:
        raise ValueError("native DRAGEN runtime requires kind=analysis")
    template = json.loads(Path(template_path).read_text())
    runtime, identities = build_native_runtime(manifests, template, analysis_root)
    document = deepcopy(inputs.document)
    merge_settings(document["settings"], runtime)
    destination = Path(output)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("x") as stream:
        json.dump(document, stream, indent=2)
        stream.write("\n")
    return {"output": str(destination), "analysis_root": analysis_root, "analysis_units": identities}
