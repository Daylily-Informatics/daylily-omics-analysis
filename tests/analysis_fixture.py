"""Construct offline controller JSON with explicit, non-issued fixture labels."""
import json
from pathlib import Path


def write_inputs(path: Path, names: list[str]) -> Path:
    doc = {
        "schema_version": "dayoa.analysis_inputs.v1", "kind": "analysis",
        "specimens": [], "samples": [], "libraries": [], "sequencing_inputs": [],
        "analysis_units": [], "analysis_unit_inputs": [], "settings": {"genome_build": "hg38"},
        "runs": [], "sources": [], "provenance": {},
    }
    for i, sample in enumerate(names, 1):
        specimen, library, source, unit = (f"{name}_{i}" for name in ("fixture", "library", "source", "unit"))
        doc["specimens"].append(dict(SPECIMEN_ID=specimen, SUBJECT_EUID=f"fixture_subject_{i}",
                                     SAMPLESOURCE="reference", SPECIMEN_TYPE="reference", BIOLOGICAL_SEX="unknown"))
        doc["samples"].append(dict(SAMPLEID=sample, SPECIMEN_ID=specimen, SAMPLECLASS="research",
                                   SAMPLE_TYPE="reference", SAMPLEUSE="research", ORDER_TYPE="test",
                                   CONCORDANCE_CONTROL_PATH="", IS_POSITIVE_CONTROL="false",
                                   IS_NEGATIVE_CONTROL="true" if sample == "NTC" else "false", EXTERNAL_SAMPLE_ID=sample))
        doc["libraries"].append(dict(LIBRARY_ID=library, SAMPLEID=sample, LIBPREP="fixture"))
        doc["sequencing_inputs"].append(dict(
            SEQUENCING_INPUT_UID=source, LIBRARY_ID=library, MODALITY="sr", LAYOUT="paired_fastq",
            RUNID="EXAMPLE_RUN", EXPERIMENTID="fixture", LANEID=str(i), BARCODEID=library,
            SEQ_PLATFORM="NOVASEQ", SEQ_VENDOR="ILMN", ILMN_R1_PATH=f"/data/{sample}_R1.fastq.gz",
            ILMN_R2_PATH=f"/data/{sample}_R2.fastq.gz"))
        doc["analysis_units"].append(dict(ANALYSIS_UNIT_UID=unit, SAMPLEID=sample))
        doc["analysis_unit_inputs"].append(dict(ANALYSIS_UNIT_UID=unit, SEQUENCING_INPUT_UID=source,
                                               ROLE="sr", INPUT_ORDINAL="1"))
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return path
