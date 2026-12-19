from __future__ import annotations

import argparse
import csv
from fnmatch import fnmatchcase
import html
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Mapping, Sequence


class AnalysisArtifactError(ValueError):
    """Raised when DayOA cannot produce an analysis artifact inventory."""


MANIFEST_SCHEMA = "analysis_artifact_manifest.v3"
MANIFEST_COLUMNS = (
    "path",
    "producer",
    "artifact_role",
    "source",
    "importable",
    "customer_release",
    "specimen_euid",
    "sample_euid",
    "library_euid",
    "analysis_unit_euid",
    "delivery_euid",
    "reason",
)
LINEAGE_COLUMNS = (
    "path",
    "entity_type",
    "entity_euid",
    "relationship",
    "source",
)
SUMMARY_REQUIRED_COLUMNS = {"output_file", "rule", "status", "plan"}
ARTIFACT_ROLES = {"intermediate", "important", "terminal"}
IMPORTABLE_ARTIFACT_ROLES = {"important", "terminal"}
IMPORTABLE_WORKFLOW_SUFFIXES = (
    ".vcf.gz",
    ".vcf.gz.tbi",
    ".vcf.gz.csi",
    ".eh.vcf",
    ".eh.json",
    ".eh.tsv",
    ".hybrid-cli170.stages.tar.gz",
    ".longreadsv.summary.json",
    ".sniffles2.snf",
    ".sniffles2.provenance.json",
    ".bcftools_roh.regions.tsv",
    ".roh_upd.tsv",
    ".roh_upd.json",
    ".sentdhiomr2.command-manifest.json",
    ".component-expectations.json",
    ".component-status.json",
    ".observed-sex-routing.json",
    ".routing-contigs.json",
    ".terminal-validation.json",
    "dayoa_evidence_manifest.json",
    "package_manifest.json",
    ".bam",
    ".bam.bai",
    ".bam.csi",
    ".cram",
    ".cram.crai",
    ".cram.csi",
    ".yaml",
    "multiqc_report.html",
    "multiqc_data.json",
    "multiqc_general_stats.txt",
    "multiqc_sources.txt",
    "multiqc.log",
    "multiqc.html",
    ".multiqc.html",
    "summary.html",
    "summary.tsv",
    "illumina_run_qc.json",
    "illumina_run_qc_summary_mqc.tsv",
    "illumina_run_qc_multiqc_config.yaml",
    "read_fate_river.html",
    "read_fate_river.tsv",
    "read_fate_river.md",
    "pycoqc.html",
    "pycoqc.json",
    "NanoStats.txt",
    "NanoPlot-report.html",
    "toulligqc.html",
    "toulligqc.data",
)
DEFAULT_MANIFEST_EXCLUDE_PATTERNS = (
    "*.done",
    "*.temp.*",
    "*/tmp/*",
    "*/chunks/*",
    "*/shards/*",
    "*/transfer_bundles*/*",
)
RULE_BLOCK_RE = re.compile(
    r"^(?:rule|checkpoint)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*:\s*(?P<body>.*?)"
    r"(?=^(?:rule|checkpoint)\s+[A-Za-z_][A-Za-z0-9_]*\s*:|\Z)",
    re.MULTILINE | re.DOTALL,
)
DOCSTRING_RE = re.compile(
    r"^\s*(?P<quote>\"\"\"|''')(?P<body>.*?)(?P=quote)",
    re.DOTALL,
)
ROLE_RE = re.compile(
    r"^\s*analysis_artifact_role\s*:\s*(?P<role>\S+)\s*$", re.MULTILINE
)
USE_RULE_ALIAS_RE = re.compile(
    r"^use\s+rule\s+(?P<source>[A-Za-z_][A-Za-z0-9_]*)\s+"
    r"as\s+(?P<alias>[A-Za-z_][A-Za-z0-9_]*)\s+with\s*:",
    re.MULTILINE,
)
@dataclass(frozen=True)
class ManifestRecord:
    path: str
    producer: str
    artifact_role: str
    source: str
    importable: bool
    customer_release: bool = False
    specimen_euid: str = ""
    sample_euid: str = ""
    library_euid: str = ""
    analysis_unit_euid: str = ""
    delivery_euid: str = ""
    reason: str = ""
    analysis_unit_uid: str = ""

    def __post_init__(self) -> None:
        euids = (
            self.specimen_euid,
            self.sample_euid,
            self.library_euid,
            self.analysis_unit_euid,
            self.delivery_euid,
        )
        release_lineage = (
            self.specimen_euid,
            self.sample_euid,
            self.analysis_unit_euid,
            self.delivery_euid,
        )
        if self.customer_release and (
            not self.importable
            or self.reason
            or (any(euids) and not all(release_lineage))
            or any(value.startswith("Z-") for value in euids if value)
        ):
            raise AnalysisArtifactError(
                "customer_release=true requires an importable artifact, complete "
                "owner-issued specimen/sample/analysis-unit/delivery EUIDs (or "
                "blank cohort EUIDs), no Z- test EUIDs, and no failure reason: "
                f"{self.path}"
            )

    def as_row(self) -> dict[str, str]:
        return {
            "path": self.path,
            "producer": self.producer,
            "artifact_role": self.artifact_role,
            "source": self.source,
            "importable": "true" if self.importable else "false",
            "customer_release": "true" if self.customer_release else "false",
            "specimen_euid": self.specimen_euid,
            "sample_euid": self.sample_euid,
            "library_euid": self.library_euid,
            "analysis_unit_euid": self.analysis_unit_euid,
            "delivery_euid": self.delivery_euid,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AnalysisUnitLineage:
    analysis_unit_uid: str
    source_analysis_id: str
    specimen_id: str
    sample_id: str
    specimen_euid: str
    sample_euid: str
    analysis_unit_euid: str
    delivery_euid: str
    library_ids: tuple[str, ...]
    library_euids: tuple[str, ...]
    selected_inputs: tuple[tuple[str, str, int], ...]
    source_entity_euids: tuple[tuple[str, str, str], ...]
    has_unresolved_physical_library: bool = False

    @property
    def library_euid(self) -> str:
        """Return a singular library projection only when it is unambiguous."""

        if self.has_unresolved_physical_library or len(self.library_ids) != 1 or len(self.library_euids) != 1:
            return ""
        return self.library_euids[0]


@dataclass(frozen=True)
class ArtifactLineageRecord:
    path: str
    entity_type: str
    entity_euid: str
    relationship: str
    source: str

    def as_row(self) -> dict[str, str]:
        return {
            "path": self.path,
            "entity_type": self.entity_type,
            "entity_euid": self.entity_euid,
            "relationship": self.relationship,
            "source": self.source,
        }


class _LabelTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        cleaned = " ".join(data.split())
        if cleaned:
            self.parts.append(cleaned)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.partial.{os.getpid()}")
    try:
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
OUTPUT_WILDCARD_RE = re.compile(r"\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:,[^{}]+)?\}")


def _require_identifier(value: object, field: str, *, allow_blank: bool = False) -> str:
    text = "" if value is None else str(value)
    if not text:
        if allow_blank:
            return ""
        raise AnalysisArtifactError(f"{field} must be non-empty")
    if text != text.strip() or IDENTIFIER_RE.fullmatch(text) is None:
        raise AnalysisArtifactError(
            f"{field} is unsafe and may not be rewritten: {text!r}"
        )
    return text


def load_analysis_unit_lineage(
    *, inputs_json: Path
) -> dict[str, AnalysisUnitLineage]:
    """Resolve exact six-manifest lineage without network calls or guessing."""

    from daylily_omics_analysis.analysis_input_resolver import resolve_analysis_units
    from daylily_omics_analysis.manifest_contract import load_manifest_set

    try:
        manifests = load_manifest_set(inputs_json)
        resolved_units = resolve_analysis_units(manifests)
    except ValueError as exc:
        raise AnalysisArtifactError(
            f"six-manifest artifact lineage is invalid: {exc}"
        ) from exc

    specimen_by_id = {
        row["SPECIMEN_ID"]: row for row in manifests.rows["specimens.tsv"]
    }
    sample_by_id = {row["SAMPLEID"]: row for row in manifests.rows["samples.tsv"]}
    analysis_by_id = {
        row["ANALYSIS_UNIT_UID"]: row for row in manifests.rows["analysis_units.tsv"]
    }
    joined: dict[str, AnalysisUnitLineage] = {}
    for unit in resolved_units:
        specimen = specimen_by_id[unit.specimen_id]
        sample = sample_by_id[unit.sample_id]
        analysis = analysis_by_id[unit.analysis_id]
        library_ids = tuple(dict.fromkeys(item.library_id for item in unit.inputs if item.library_id is not None))
        library_euids = tuple(
            dict.fromkeys(
                value
                for item in unit.inputs
                if item.library is not None and (value := str(item.library.get("LIBRARY_EUID", "")))
            )
        )
        source_entities: list[tuple[str, str, str]] = []
        for item in unit.inputs:
            for field, entity_type, relationship in (
                ("POOL_TUBE_EUID", "pool_tube", "uses_pool_tube"),
                ("SEQUENCING_RUN_EUID", "sequencing_run", "uses_sequencing_run"),
                ("SOURCE_ARTIFACT_EUID", "source_artifact", "uses_source_artifact"),
            ):
                euid = str(item.sequencing_input.get(field, ""))
                if euid:
                    source_entities.append((entity_type, euid, relationship))
        joined[unit.analysis_unit_uid] = AnalysisUnitLineage(
            analysis_unit_uid=unit.analysis_unit_uid,
            source_analysis_id=unit.analysis_id,
            specimen_id=unit.specimen_id,
            sample_id=unit.sample_id,
            specimen_euid=str(specimen.get("SPECIMEN_EUID", "")),
            sample_euid=str(sample.get("SAMPLE_EUID", "")),
            analysis_unit_euid=str(analysis.get("ANALYSIS_UNIT_EUID", "")),
            delivery_euid=str(analysis.get("DELIVERY_EUID", "")),
            library_ids=library_ids,
            library_euids=library_euids,
            selected_inputs=tuple(
                (
                    item.sequencing_input_uid,
                    item.role,
                    item.input_ordinal,
                )
                for item in unit.inputs
            ),
            source_entity_euids=tuple(dict.fromkeys(source_entities)),
            has_unresolved_physical_library=any(item.library is None for item in unit.inputs),
        )
    return joined


def _normalize_output_pattern(value: str) -> str:
    return value[2:] if value.startswith("./") else value


def _match_output_pattern(pattern: str, output_path: str) -> dict[str, str] | None:
    pattern = _normalize_output_pattern(pattern)
    output_path = _normalize_output_pattern(output_path)
    expression: list[str] = []
    captured: set[str] = set()
    cursor = 0
    for match in OUTPUT_WILDCARD_RE.finditer(pattern):
        expression.append(re.escape(pattern[cursor : match.start()]))
        name = match.group("name")
        if name in captured:
            expression.append(f"(?P={name})")
        else:
            expression.append(f"(?P<{name}>[^/]+)")
            captured.add(name)
        cursor = match.end()
    expression.append(re.escape(pattern[cursor:]))
    matched = re.fullmatch("".join(expression), output_path)
    return matched.groupdict() if matched is not None else None


def _output_lineage(
    *,
    output_path: str,
    producer: str,
    patterns: Sequence[tuple[str, str]],
    lineage: Mapping[str, AnalysisUnitLineage],
) -> AnalysisUnitLineage | None:
    matches: list[dict[str, str]] = []
    for pattern, pattern_producer in patterns:
        if pattern_producer not in producer.split("|"):
            continue
        wildcard_values = _match_output_pattern(pattern, output_path)
        if wildcard_values is not None:
            matches.append(wildcard_values)
    if not matches:
        raise AnalysisArtifactError(
            "No exact Snakemake output-pattern contract maps artifact path to "
            f"producer {producer}: {output_path}"
        )
    analysis_units = {
        values[name]
        for values in matches
        for name in ("analysis_unit_uid", "sample")
        if name in values
    }
    if not analysis_units:
        return None
    if len(analysis_units) != 1:
        raise AnalysisArtifactError(
            f"Conflicting exact analysis-unit wildcards for {output_path}: "
            f"{sorted(analysis_units)}"
        )
    analysis_unit_uid = next(iter(analysis_units))
    if analysis_unit_uid not in lineage:
        raise AnalysisArtifactError(
            "Snakemake output wildcard is absent from the authoritative "
            f"six-manifest analysis-unit graph: {analysis_unit_uid} ({output_path})"
        )
    return lineage[analysis_unit_uid]




def _flatten_dot_label(label: str, *, kind: str) -> str:
    value = label.strip()
    if kind == "filegraph" and value.startswith("<"):
        if value.startswith("<<") and value.endswith(">>"):
            value = value[1:-1]
        parser = _LabelTextParser()
        parser.feed(value)
        value = "\n".join(parser.parts)
    else:
        value = value.strip('"').replace(r"\n", "\n")
    return html.unescape(value).strip()


def _mermaid_label(value: str) -> str:
    lines = [" ".join(line.split()) for line in value.splitlines() if line.strip()]
    escaped = [
        line.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        for line in lines
    ]
    return "<br/>".join(escaped) or "unnamed"


def dot_to_mermaid(
    dot_text: str,
    *,
    kind: str,
    graph_factory: Callable[..., object] | None = None,
) -> str:
    if kind not in {"filegraph", "rulegraph", "dag"}:
        raise AnalysisArtifactError(f"Unknown graph kind: {kind}")
    if not dot_text.strip().startswith("digraph"):
        raise AnalysisArtifactError(f"{kind} output is not Graphviz DOT")
    if graph_factory is None:
        try:
            import pygraphviz
        except ImportError as exc:
            raise AnalysisArtifactError(
                "pygraphviz is required to convert Snakemake DOT output to Mermaid"
            ) from exc
        graph_factory = pygraphviz.AGraph
    try:
        graph = graph_factory(string=dot_text)
        raw_nodes = list(graph.nodes())
        raw_edges = list(graph.edges())
    except Exception as exc:  # noqa: BLE001
        raise AnalysisArtifactError(
            f"Unable to parse {kind} DOT output: {exc}"
        ) from exc
    if not raw_nodes:
        raise AnalysisArtifactError(f"{kind} DOT output contains no nodes")

    def node_key(node: object) -> tuple[int, int | str]:
        name = str(node)
        return (0, int(name)) if name.isdigit() else (1, name)

    nodes = sorted(raw_nodes, key=node_key)
    node_ids = {str(node): f"N{index}" for index, node in enumerate(nodes)}
    lines = ["flowchart TD"]
    for node in nodes:
        label = str(getattr(node, "attr", {}).get("label", str(node)))
        flattened = _flatten_dot_label(label, kind=kind)
        lines.append(f'  {node_ids[str(node)]}["{_mermaid_label(flattened)}"]')
    edge_pairs = sorted((str(edge[0]), str(edge[1])) for edge in raw_edges)
    for source, target in edge_pairs:
        if source not in node_ids or target not in node_ids:
            raise AnalysisArtifactError(
                f"{kind} edge references an unknown node: {source} -> {target}"
            )
        lines.append(f"  {node_ids[source]} --> {node_ids[target]}")
    return "\n".join(lines) + "\n"


def render_graph(
    *,
    dot_path: Path,
    mermaid_path: Path,
    png_path: Path,
    kind: str,
    renderer: str = "mmdc",
) -> None:
    if not dot_path.is_file() or dot_path.stat().st_size == 0:
        raise AnalysisArtifactError(
            f"Requested {kind} DOT file is missing or empty: {dot_path}"
        )
    mermaid = dot_to_mermaid(dot_path.read_text(encoding="utf-8"), kind=kind)
    _atomic_write(mermaid_path, mermaid)
    png_path.parent.mkdir(parents=True, exist_ok=True)
    partial_png = png_path.with_name(
        f".{png_path.stem}.partial.{os.getpid()}{png_path.suffix}"
    )
    edge_count = sum(" --> " in line for line in mermaid.splitlines())
    renderer_config: Path | None = None
    renderer_args = [
        renderer,
        "-i",
        str(mermaid_path),
        "-o",
        str(partial_png),
        "--width",
        "4096",
        "--scale",
        "4",
        "--backgroundColor",
        "white",
    ]
    if edge_count >= 500:
        renderer_config = png_path.with_name(
            f".{png_path.stem}.mermaid-config.{os.getpid()}.json"
        )
        _atomic_write(
            renderer_config,
            json.dumps({"maxEdges": edge_count + 1}, sort_keys=True) + "\n",
        )
        renderer_args.extend(["--configFile", str(renderer_config)])
    render_error: str | None = None
    try:
        result = subprocess.run(
            renderer_args,
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        render_error = f"Unable to execute Mermaid renderer {renderer}: {exc}"
    else:
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "no renderer output"
            render_error = f"Mermaid rendering failed for {kind}: {detail}"
        elif not partial_png.is_file() or partial_png.stat().st_size == 0:
            render_error = f"Mermaid renderer did not create a non-empty PNG: {partial_png}"
    finally:
        if renderer_config is not None:
            renderer_config.unlink(missing_ok=True)
    if render_error is not None:
        # Visualization is optional; preserve the expected path for workflow
        # dependencies without passing off a partial render as a usable image.
        partial_png.write_bytes(b"")
        print(
            f"WARNING: {render_error}\n"
            f"WARNING: continuing with empty graph placeholder: {png_path}",
            file=sys.stderr,
        )
    partial_png.replace(png_path)


def parse_rule_artifact_roles(workflow_root: Path) -> dict[str, str]:
    rules_root = workflow_root / "rules"
    if not rules_root.is_dir():
        raise AnalysisArtifactError(
            f"Workflow rules directory is missing: {rules_root}"
        )
    roles: dict[str, str] = {}
    aliases: list[tuple[str, str, Path]] = []
    for path in sorted(rules_root.rglob("*.smk")):
        text = path.read_text(encoding="utf-8", errors="replace")
        aliases.extend(
            (match.group("source"), match.group("alias"), path)
            for match in USE_RULE_ALIAS_RE.finditer(text)
        )
        for match in RULE_BLOCK_RE.finditer(text):
            docstring = DOCSTRING_RE.match(match.group("body"))
            if docstring is None:
                continue
            declarations = ROLE_RE.findall(docstring.group("body"))
            if len(declarations) > 1:
                raise AnalysisArtifactError(
                    f"Rule {match.group('name')} has multiple analysis_artifact_role declarations in {path}"
                )
            if not declarations:
                continue
            role = declarations[0].lower()
            if role not in ARTIFACT_ROLES:
                allowed = ", ".join(sorted(ARTIFACT_ROLES))
                raise AnalysisArtifactError(
                    f"Rule {match.group('name')} has invalid analysis_artifact_role {role!r}; "
                    f"allowed values: {allowed}"
                )
            name = match.group("name")
            if name in roles and roles[name] != role:
                raise AnalysisArtifactError(
                    f"Rule {name} has conflicting analysis_artifact_role declarations"
                )
            roles[name] = role
    pending = aliases
    while pending:
        unresolved: list[tuple[str, str, Path]] = []
        changed = False
        for source, alias, path in pending:
            if source not in roles:
                unresolved.append((source, alias, path))
                continue
            role = roles[source]
            if alias in roles and roles[alias] != role:
                raise AnalysisArtifactError(
                    f"Rule alias {alias} in {path} conflicts with inherited "
                    f"analysis_artifact_role {role!r} from {source}"
                )
            if alias not in roles:
                roles[alias] = role
                changed = True
        if not changed:
            break
        pending = unresolved
    return roles


def filegraph_output_producers(
    filegraph_path: Path,
    *,
    graph_factory: Callable[..., object] | None = None,
) -> list[tuple[str, str]]:
    text = filegraph_path.read_text(encoding="utf-8", errors="replace")
    graph_start = text.find("digraph")
    if graph_start < 0:
        raise AnalysisArtifactError(
            f"Snakemake filegraph is not Graphviz DOT: {filegraph_path}"
        )
    if graph_factory is None:
        try:
            import pygraphviz
        except ImportError as exc:
            raise AnalysisArtifactError(
                "pygraphviz is required to classify analysis artifact manifest outputs"
            ) from exc
        graph_factory = pygraphviz.AGraph
    try:
        graph = graph_factory(string=text[graph_start:])
        nodes = list(graph.nodes())
    except Exception as exc:  # noqa: BLE001
        raise AnalysisArtifactError(
            f"Unable to parse Snakemake filegraph: {exc}"
        ) from exc
    patterns: list[tuple[str, str]] = []
    for node in nodes:
        label = str(getattr(node, "attr", {}).get("label", ""))
        lines = [
            " ".join(line.split())
            for line in _flatten_dot_label(label, kind="filegraph").splitlines()
            if line.strip()
        ]
        output_index = next(
            (
                index
                for index, line in enumerate(lines)
                if line.lower().startswith("output")
            ),
            None,
        )
        if output_index is None or output_index == 0:
            continue
        producer = lines[0]
        for pattern in lines[output_index + 1 :]:
            if pattern and not pattern.startswith("<"):
                patterns.append((pattern, producer))
    return sorted(set(patterns))


def _producer_for_output(
    path: str,
    patterns: Sequence[tuple[str, str]],
    *,
    roles: Mapping[str, str] | None = None,
) -> str:
    candidate = PurePosixPath(path)
    matches = [
        (pattern, producer)
        for pattern, producer in patterns
        if candidate.match(re.sub(r"\{[^{}]+\}", "*", pattern))
    ]
    if not matches:
        return "-"

    # Snakemake's filegraph labels do not retain a rule's wildcard
    # constraints.  A constrained generic path can therefore appear to match
    # a concrete sibling output that is owned by a more-specific rule.  Prefer
    # the matching pattern with the fewest wildcard fields before applying the
    # duplicate-producer guard below; equally specific matches remain errors.
    min_wildcard_count = min(
        len(re.findall(r"\{[^{}]+\}", pattern)) for pattern, _ in matches
    )
    producers = {
        producer
        for pattern, producer in matches
        if len(re.findall(r"\{[^{}]+\}", pattern)) == min_wildcard_count
    }
    if len(producers) > 1:
        producer_roles = (
            {roles.get(producer) for producer in producers} if roles else set()
        )
        if len(producer_roles) == 1 and None not in producer_roles:
            return "|".join(sorted(producers))
        raise AnalysisArtifactError(
            f"Snakemake filegraph maps output {path!r} to multiple producers: "
            f"{', '.join(sorted(producers))}"
        )
    return next(iter(producers))


def _validate_exclude_patterns(patterns: Sequence[str]) -> tuple[str, ...]:
    normalized: list[str] = []
    for pattern in patterns:
        value = pattern.strip()
        if not value or "\n" in value or "\r" in value:
            raise AnalysisArtifactError(
                "analysis artifact manifest exclusion patterns must be non-empty single lines"
            )
        normalized.append(value)
    return tuple(dict.fromkeys(normalized))


def _is_excluded(path: str, patterns: Sequence[str]) -> bool:
    name = PurePosixPath(path).name
    return any(
        fnmatchcase(path, pattern) or fnmatchcase(name, pattern) for pattern in patterns
    )


def _path_record(
    *,
    raw_path: str,
    analysis_root: Path,
    producer: str,
    artifact_role: str,
    source: str,
    require_exists: bool,
    lineage: AnalysisUnitLineage | None = None,
    customer_release: bool = False,
    reason: str = "",
) -> ManifestRecord:
    supplied = Path(raw_path)
    absolute = (
        supplied if supplied.is_absolute() else analysis_root / supplied
    ).resolve(strict=False)
    try:
        relative = absolute.relative_to(analysis_root)
    except ValueError:
        return ManifestRecord(
            path=str(absolute),
            producer=producer,
            artifact_role=artifact_role,
            source=source,
            importable=False,
            reason="outside_analysis_root",
        )
    relative_text = relative.as_posix()
    if require_exists and not absolute.exists():
        return ManifestRecord(
            path=relative_text,
            producer=producer,
            artifact_role=artifact_role,
            source=source,
            importable=False,
            specimen_euid=lineage.specimen_euid if lineage is not None else "",
            sample_euid=lineage.sample_euid if lineage is not None else "",
            library_euid=lineage.library_euid if lineage is not None else "",
            analysis_unit_euid=(
                lineage.analysis_unit_euid if lineage is not None else ""
            ),
            delivery_euid=lineage.delivery_euid if lineage is not None else "",
            reason="missing_at_preflight",
            analysis_unit_uid=(
                lineage.analysis_unit_uid if lineage is not None else ""
            ),
        )
    return ManifestRecord(
        path=relative_text,
        producer=producer,
        artifact_role=artifact_role,
        source=source,
        importable=True,
        customer_release=customer_release,
        specimen_euid=lineage.specimen_euid if lineage is not None else "",
        sample_euid=lineage.sample_euid if lineage is not None else "",
        library_euid=lineage.library_euid if lineage is not None else "",
        analysis_unit_euid=(lineage.analysis_unit_euid if lineage is not None else ""),
        delivery_euid=lineage.delivery_euid if lineage is not None else "",
        reason=reason,
        analysis_unit_uid=lineage.analysis_unit_uid if lineage is not None else "",
    )


def _deduplicate(records: Iterable[ManifestRecord]) -> list[ManifestRecord]:
    unique: dict[str, ManifestRecord] = {}
    for record in records:
        prior = unique.get(record.path)
        if prior is not None and prior != record:
            raise AnalysisArtifactError(
                f"Conflicting analysis artifact manifest records for {record.path}: {prior} != {record}"
            )
        unique[record.path] = record
    return sorted(unique.values(), key=lambda item: item.path)


def _manifest_text(records: Sequence[ManifestRecord]) -> str:
    from io import StringIO

    handle = StringIO()
    writer = csv.DictWriter(
        handle, fieldnames=MANIFEST_COLUMNS, delimiter="\t", lineterminator="\n"
    )
    writer.writeheader()
    writer.writerows(record.as_row() for record in records)
    return handle.getvalue()


def _lineage_records(
    records: Sequence[ManifestRecord],
    lineage: Mapping[str, AnalysisUnitLineage],
) -> list[ArtifactLineageRecord]:
    emitted: dict[tuple[str, str, str, str, str], ArtifactLineageRecord] = {}
    for record in records:
        unit = lineage.get(record.analysis_unit_uid)
        if unit is None and record.analysis_unit_euid:
            matches = [
                candidate
                for candidate in lineage.values()
                if candidate.analysis_unit_euid == record.analysis_unit_euid
            ]
            if len(matches) == 1:
                unit = matches[0]
        if unit is None:
            continue
        entities = [
            ("specimen", unit.specimen_euid, "analyzes_specimen"),
            ("sample", unit.sample_euid, "analyzes_sample"),
            (
                "analysis_unit",
                unit.analysis_unit_euid,
                "identifies_analysis_unit",
            ),
            ("delivery", unit.delivery_euid, "assigned_delivery"),
            *(
                ("library", library_euid, "uses_library")
                for library_euid in unit.library_euids
            ),
            *unit.source_entity_euids,
        ]
        for entity_type, entity_euid, relationship in entities:
            if not entity_euid:
                continue
            lineage_record = ArtifactLineageRecord(
                path=record.path,
                entity_type=entity_type,
                entity_euid=entity_euid,
                relationship=relationship,
                source="six_manifest_lineage",
            )
            key = tuple(lineage_record.as_row().values())
            emitted[key] = lineage_record
    return sorted(
        emitted.values(),
        key=lambda item: (
            item.path,
            item.entity_type,
            item.entity_euid,
            item.relationship,
            item.source,
        ),
    )


def _lineage_text(records: Sequence[ArtifactLineageRecord]) -> str:
    from io import StringIO

    handle = StringIO()
    writer = csv.DictWriter(
        handle, fieldnames=LINEAGE_COLUMNS, delimiter="\t", lineterminator="\n"
    )
    writer.writeheader()
    writer.writerows(record.as_row() for record in records)
    return handle.getvalue()


def _analysis_artifact_input_contract(
    *, inputs_json: Path,
) -> tuple[dict[str, AnalysisUnitLineage], tuple[tuple[Path, str], ...]]:
    """Resolve lineage from the sole explicit analysis configuration."""
    from daylily_omics_analysis.analysis_inputs import load_analysis_inputs
    inputs = load_analysis_inputs(inputs_json)
    lineage = (load_analysis_unit_lineage(inputs_json=inputs.path)
               if inputs.kind == "analysis" else {})
    return lineage, ((inputs.path, "input_configuration"),)


def build_manifest(
    *,
    summary_path: Path,
    analysis_root: Path,
    workflow_root: Path,
    filegraph_path: Path,
    output_path: Path,
    lineage_output_path: Path,
    inputs_json: Path,
    graph_paths: Sequence[Path] = (),
    exclude_patterns: Sequence[str] = DEFAULT_MANIFEST_EXCLUDE_PATTERNS,
    graph_factory: Callable[..., object] | None = None,
) -> list[ManifestRecord]:
    analysis_root = analysis_root.resolve()
    lineage, input_contract_records = _analysis_artifact_input_contract(
        inputs_json=inputs_json,
    )
    roles = parse_rule_artifact_roles(workflow_root)
    exclusions = _validate_exclude_patterns(exclude_patterns)
    output_producers = filegraph_output_producers(
        filegraph_path,
        graph_factory=graph_factory,
    )
    try:
        with summary_path.open("r", encoding="utf-8", newline="") as handle:
            lines = handle.readlines()
            header_index = next(
                (
                    index
                    for index, line in enumerate(lines)
                    if SUMMARY_REQUIRED_COLUMNS <= set(line.rstrip("\r\n").split("\t"))
                ),
                None,
            )
            if header_index is None:
                raise AnalysisArtifactError(
                    "Snakemake summary does not contain its required tab-separated header"
                )
            reader = csv.DictReader(lines[header_index:], delimiter="\t")
            fields = set(reader.fieldnames or ())
            missing = SUMMARY_REQUIRED_COLUMNS - fields
            if missing:
                raise AnalysisArtifactError(
                    f"Snakemake summary is missing required column(s): {', '.join(sorted(missing))}"
                )
            summary_rows = list(reader)
    except OSError as exc:
        raise AnalysisArtifactError(
            f"Unable to read Snakemake summary: {summary_path}"
        ) from exc
    if not summary_rows:
        raise AnalysisArtifactError("Snakemake summary contains no output rows")

    records: list[ManifestRecord] = []
    for row in summary_rows:
        output_file = str(row.get("output_file", "")).strip()
        if not output_file:
            raise AnalysisArtifactError(
                "Snakemake summary contains an empty output_file"
            )
        producer = str(row.get("rule", "")).strip() or "-"
        if _is_excluded(output_file, exclusions):
            continue
        if not output_file.endswith(IMPORTABLE_WORKFLOW_SUFFIXES):
            continue
        supplied_output = Path(output_file)
        if supplied_output.is_absolute():
            try:
                supplied_output.resolve(strict=False).relative_to(analysis_root)
            except ValueError:
                continue
        if producer == "-" or producer not in roles:
            producer = _producer_for_output(output_file, output_producers, roles=roles)
        if producer == "-":
            raise AnalysisArtifactError(
                f"Unable to classify candidate analysis artifact output from the Snakemake filegraph: "
                f"{output_file}"
            )
        producer_names = producer.split("|")
        producer_roles = {roles.get(name, "unclassified") for name in producer_names}
        role = (
            next(iter(producer_roles)) if len(producer_roles) == 1 else "unclassified"
        )
        if supplied_output.is_absolute():
            try:
                supplied_output.resolve(strict=False).relative_to(analysis_root)
            except ValueError:
                continue
        if role not in IMPORTABLE_ARTIFACT_ROLES:
            continue
        record_lineage = _output_lineage(
            output_path=output_file,
            producer=producer,
            patterns=output_producers,
            lineage=lineage,
        )
        records.append(
            _path_record(
                raw_path=output_file,
                analysis_root=analysis_root,
                producer=producer,
                artifact_role=role,
                source="snakemake_summary",
                require_exists=False,
                lineage=record_lineage,
            )
        )

    for path, role in input_contract_records:
        records.append(
            _path_record(
                raw_path=str(path),
                analysis_root=analysis_root,
                producer="dy-r",
                artifact_role=role,
                source="config",
                require_exists=True,
            )
        )
    records.append(
        _path_record(
            raw_path="logs/dayoa_execution_context.json",
            analysis_root=analysis_root,
            producer="dy-r",
            artifact_role="important",
            source="execution_provenance",
            require_exists=True,
        )
    )
    discovered_pngs = sorted((analysis_root / "dags").glob("*.png"))
    for graph_path in [*graph_paths, *discovered_pngs]:
        records.append(
            _path_record(
                raw_path=str(graph_path),
                analysis_root=analysis_root,
                producer="dy-r",
                artifact_role="important",
                source="graph",
                require_exists=True,
            )
        )
    records = _deduplicate(
        record for record in records if not _is_excluded(record.path, exclusions)
    )
    _atomic_write(output_path, _manifest_text(records))
    _atomic_write(
        lineage_output_path, _lineage_text(_lineage_records(records, lineage))
    )
    return records


def _read_manifest(path: Path) -> list[ManifestRecord]:
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            if tuple(reader.fieldnames or ()) != MANIFEST_COLUMNS:
                raise AnalysisArtifactError(
                    f"analysis artifact manifest has an invalid header: {path}"
                )
            records = []
            for line_number, row in enumerate(reader, start=2):
                if None in row or any(
                    row.get(field) is None for field in MANIFEST_COLUMNS
                ):
                    raise AnalysisArtifactError(
                        f"analysis artifact manifest line {line_number} does not match the v3 column count"
                    )
                for field in ("path", "producer", "artifact_role", "source"):
                    if not str(row[field]):
                        raise AnalysisArtifactError(
                            f"analysis artifact manifest line {line_number} has blank {field}"
                        )
                booleans: dict[str, bool] = {}
                for field in ("importable", "customer_release"):
                    raw = str(row[field])
                    if raw not in {"true", "false"}:
                        raise AnalysisArtifactError(
                            f"analysis artifact manifest line {line_number} has invalid {field}: {raw!r}"
                        )
                    booleans[field] = raw == "true"
                for field in (
                    "specimen_euid",
                    "sample_euid",
                    "library_euid",
                    "analysis_unit_euid",
                    "delivery_euid",
                ):
                    _require_identifier(
                        row[field],
                        f"analysis artifact manifest line {line_number}:{field}",
                        allow_blank=True,
                    )
                records.append(
                    ManifestRecord(
                        path=str(row["path"]),
                        producer=str(row["producer"]),
                        artifact_role=str(row["artifact_role"]),
                        source=str(row["source"]),
                        importable=booleans["importable"],
                        customer_release=booleans["customer_release"],
                        specimen_euid=str(row["specimen_euid"]),
                        sample_euid=str(row["sample_euid"]),
                        library_euid=str(row["library_euid"]),
                        analysis_unit_euid=str(row["analysis_unit_euid"]),
                        delivery_euid=str(row["delivery_euid"]),
                        reason=str(row["reason"]),
                    )
                )
    except OSError as exc:
        raise AnalysisArtifactError(
            f"Unable to read analysis artifact manifest: {path}"
        ) from exc
    return records


def _read_lineage(path: Path) -> list[ArtifactLineageRecord]:
    """Read the exact v3 lineage sidecar without inferring missing relations."""

    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            if tuple(reader.fieldnames or ()) != LINEAGE_COLUMNS:
                raise AnalysisArtifactError(
                    f"artifact lineage manifest has an invalid header: {path}"
                )
            records: list[ArtifactLineageRecord] = []
            for line_number, row in enumerate(reader, start=2):
                if None in row or any(
                    row.get(field) is None for field in LINEAGE_COLUMNS
                ):
                    raise AnalysisArtifactError(
                        "artifact lineage manifest line "
                        f"{line_number} does not match the v3 column count"
                    )
                for field in LINEAGE_COLUMNS:
                    if not str(row[field]):
                        raise AnalysisArtifactError(
                            f"artifact lineage manifest line {line_number} has blank {field}"
                        )
                _require_identifier(
                    row["entity_type"],
                    f"artifact lineage manifest line {line_number}:entity_type",
                )
                _require_identifier(
                    row["entity_euid"],
                    f"artifact lineage manifest line {line_number}:entity_euid",
                )
                _require_identifier(
                    row["relationship"],
                    f"artifact lineage manifest line {line_number}:relationship",
                )
                records.append(
                    ArtifactLineageRecord(
                        path=str(row["path"]),
                        entity_type=str(row["entity_type"]),
                        entity_euid=str(row["entity_euid"]),
                        relationship=str(row["relationship"]),
                        source=str(row["source"]),
                    )
                )
    except OSError as exc:
        raise AnalysisArtifactError(
            f"Unable to read artifact lineage manifest: {path}"
        ) from exc
    return records


def _merge_lineage_records(
    *groups: Sequence[ArtifactLineageRecord],
) -> list[ArtifactLineageRecord]:
    merged = {
        tuple(record.as_row().values()): record for group in groups for record in group
    }
    return sorted(
        merged.values(),
        key=lambda item: (
            item.path,
            item.entity_type,
            item.entity_euid,
            item.relationship,
            item.source,
        ),
    )


def finalize_manifest(
    *,
    manifest_path: Path,
    lineage_path: Path,
    analysis_root: Path,
    inputs_json: Path,
    log_path: Path | None = None,
    reason: str = "",
    exclude_patterns: Sequence[str] = DEFAULT_MANIFEST_EXCLUDE_PATTERNS,
) -> None:
    if (log_path is None) == (not reason):
        raise AnalysisArtifactError("Provide exactly one of log_path or reason")
    analysis_root = analysis_root.resolve()
    lineage, _input_contract_records = _analysis_artifact_input_contract(
        inputs_json=inputs_json,
    )
    exclusions = _validate_exclude_patterns(exclude_patterns)
    prior_lineage = _read_lineage(lineage_path)
    records = [
        record
        for record in _read_manifest(manifest_path)
        if record.source != "snakemake_log"
    ]
    if log_path is None:
        records.append(
            ManifestRecord(
                path=".snakemake/log/<unavailable>",
                producer="snakemake",
                artifact_role="important",
                source="snakemake_log",
                importable=False,
                reason=reason,
            )
        )
    else:
        records.append(
            _path_record(
                raw_path=str(log_path),
                analysis_root=analysis_root,
                producer="snakemake",
                artifact_role="important",
                source="snakemake_log",
                require_exists=True,
            )
        )
    records = _deduplicate(
        record for record in records if not _is_excluded(record.path, exclusions)
    )
    current_paths = {record.path for record in records}
    retained_lineage = [
        record for record in prior_lineage if record.path in current_paths
    ]
    refreshed_lineage = _merge_lineage_records(
        retained_lineage,
        _lineage_records(records, lineage),
    )
    _atomic_write(manifest_path, _manifest_text(records))
    _atomic_write(lineage_path, _lineage_text(refreshed_lineage))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Render DayOA graphs and record analysis outputs and lineage."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    render = subparsers.add_parser("render-graph")
    render.add_argument("--dot", type=Path, required=True)
    render.add_argument("--mermaid", type=Path, required=True)
    render.add_argument("--png", type=Path, required=True)
    render.add_argument(
        "--kind", choices=("filegraph", "rulegraph", "dag"), required=True
    )
    render.add_argument("--renderer", default="mmdc")

    manifest = subparsers.add_parser("build-manifest")
    manifest.add_argument("--summary", type=Path, required=True)
    manifest.add_argument("--analysis-root", type=Path, required=True)
    manifest.add_argument("--workflow-root", type=Path, required=True)
    manifest.add_argument("--filegraph", type=Path, required=True)
    manifest.add_argument("--output", type=Path, required=True)
    manifest.add_argument("--lineage-output", type=Path, required=True)
    manifest.add_argument("--inputs-json", type=Path, required=True)
    manifest.add_argument("--graph", type=Path, action="append", default=[])
    manifest.add_argument("--exclude", action="append", default=[])

    finalize = subparsers.add_parser("finalize-manifest")
    finalize.add_argument("--manifest", type=Path, required=True)
    finalize.add_argument("--lineage", type=Path, required=True)
    finalize.add_argument("--analysis-root", type=Path, required=True)
    finalize.add_argument("--inputs-json", type=Path, required=True)
    finalize.add_argument("--exclude", action="append", default=[])
    group = finalize.add_mutually_exclusive_group(required=True)
    group.add_argument("--log-path", type=Path)
    group.add_argument("--reason")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "render-graph":
            render_graph(
                dot_path=args.dot,
                mermaid_path=args.mermaid,
                png_path=args.png,
                kind=args.kind,
                renderer=args.renderer,
            )
        elif args.command == "build-manifest":
            build_manifest(
                summary_path=args.summary,
                analysis_root=args.analysis_root,
                workflow_root=args.workflow_root,
                filegraph_path=args.filegraph,
                output_path=args.output,
                lineage_output_path=args.lineage_output,
                inputs_json=args.inputs_json,
                graph_paths=args.graph,
                exclude_patterns=[*DEFAULT_MANIFEST_EXCLUDE_PATTERNS, *args.exclude],
            )
        else:
            finalize_manifest(
                manifest_path=args.manifest,
                lineage_path=args.lineage,
                analysis_root=args.analysis_root,
                inputs_json=args.inputs_json,
                log_path=args.log_path,
                reason=args.reason or "",
                exclude_patterns=[*DEFAULT_MANIFEST_EXCLUDE_PATTERNS, *args.exclude],
            )
    except AnalysisArtifactError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
