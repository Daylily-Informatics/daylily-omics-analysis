from __future__ import annotations

import ast
import copy
import json
import re
from pathlib import Path

import pytest

from daylily_omics_analysis.analysis_input_resolver import (
    ANALYSIS_UNIT_UID_FROM_CANONICAL_DIGEST,
    ANALYSIS_UNIT_UID_FROM_EUID,
    AnalysisInputResolutionError,
    construct_analysis_unit_id,
    construct_workflow_analysis_unit_id,
    ont_solo_alignment_lanes,
    resolve_analysis_unit_rows,
    resolve_analysis_units,
)


# Z- is the only approved prefix for artificial EUIDs in tests.  These values
# are fixture-only evidence, are never emitted by production code, and are
# never eligible for customer delivery.
TEST_ONLY_EUID_PREFIX = "Z-"
THREE_LIBRARY_RUNTIME_ANALYSIS_UNIT_UID = (
    "na-Z-HG003-ANALYSIS-UNIT-01"
)
THREE_LIBRARY_CANONICAL_ANALYSIS_UNIT_ID = (
    "HG003-HG003-specimen-"
    "HG003-library-01-HG003-library-02-HG003-library-03-"
    "HG003-1x-hiomrs"
)
CROCKFORD_TOKEN_RE = re.compile(r"[0-9abcdefghjkmnpqrstvwxyz]{14}")


def _hg003_three_library_manifests() -> dict[str, list[dict[str, str]]]:
    return {
        "specimens.tsv": [
            {
                "SPECIMEN_ID": "HG003-specimen",
                "SUBJECT_EUID": "fixture_subject",
                "SPECIMEN_EUID": "Z-HG003-SPECIMEN-01",
                "SPECIMEN_TYPE": "reference-material",
            }
        ],
        "samples.tsv": [
            {
                "SAMPLEID": "HG003",
                "SAMPLE_EUID": "Z-HG003-SAMPLE-01",
                "SPECIMEN_ID": "HG003-specimen",
                "SAMPLEUSE": "positive-control",
            }
        ],
        "libraries.tsv": [
            {
                "LIBRARY_ID": "HG003-library-01",
                "LIBRARY_EUID": "Z-HG003-LIB-01",
                "SAMPLEID": "HG003",
                "LIBPREP": "PCRFREE",
            },
            {
                "LIBRARY_ID": "HG003-library-02",
                "LIBRARY_EUID": "Z-HG003-LIB-02",
                "SAMPLEID": "HG003",
                "LIBPREP": "PCRFREE",
            },
            {
                "LIBRARY_ID": "HG003-library-03",
                "LIBRARY_EUID": "Z-HG003-LIB-03",
                "SAMPLEID": "HG003",
                "LIBPREP": "PCRFREE",
            },
        ],
        "sequencing_inputs.tsv": [
            {
                "SEQUENCING_INPUT_UID": "HG003-ILMN-01",
                "LIBRARY_ID": "HG003-library-01",
                "MODALITY": "sr",
                "LAYOUT": "paired_fastq",
                "POOL_TUBE_EUID": "Z-HG003-POOL-01",
                "SEQUENCING_RUN_EUID": "Z-HG003-SEQUENCING-RUN-01",
                "SOURCE_ARTIFACT_EUID": "Z-HG003-SOURCE-ARTIFACT-01",
                "RUNID": "ILMN-RUN-01",
                "EXPERIMENTID": "ILMN-EXPERIMENT-01",
                "LANEID": "L001",
                "BARCODEID": "HG003-BC-01",
                "SEQ_PLATFORM": "NovaSeqXPlus",
                "SEQ_VENDOR": "ILLUMINA",
                "ILMN_R1_PATH": "/mounted/ilmn/HG003_L001_R1.fastq.gz",
                "ILMN_R2_PATH": "/mounted/ilmn/HG003_L001_R2.fastq.gz",
            },
            {
                "SEQUENCING_INPUT_UID": "HG003-ILMN-02",
                "LIBRARY_ID": "HG003-library-02",
                "MODALITY": "sr",
                "LAYOUT": "paired_fastq",
                "POOL_TUBE_EUID": "Z-HG003-POOL-02",
                "SEQUENCING_RUN_EUID": "Z-HG003-SEQUENCING-RUN-02",
                "SOURCE_ARTIFACT_EUID": "Z-HG003-SOURCE-ARTIFACT-02",
                "RUNID": "ILMN-RUN-01",
                "EXPERIMENTID": "ILMN-EXPERIMENT-01",
                "LANEID": "L002",
                "BARCODEID": "HG003-BC-02",
                "SEQ_PLATFORM": "NovaSeqXPlus",
                "SEQ_VENDOR": "ILLUMINA",
                "ILMN_R1_PATH": "/mounted/ilmn/HG003_L002_R1.fastq.gz",
                "ILMN_R2_PATH": "/mounted/ilmn/HG003_L002_R2.fastq.gz",
            },
            {
                "SEQUENCING_INPUT_UID": "HG003-ONT-01",
                "LIBRARY_ID": "HG003-library-03",
                "MODALITY": "lr",
                "LAYOUT": "single_fastq",
                "POOL_TUBE_EUID": "Z-HG003-POOL-03",
                "SEQUENCING_RUN_EUID": "Z-HG003-SEQUENCING-RUN-03",
                "SOURCE_ARTIFACT_EUID": "Z-HG003-SOURCE-ARTIFACT-03",
                "RUNID": "ONT-RUN-01",
                "EXPERIMENTID": "ONT-EXPERIMENT-01",
                "LANEID": "FLOWCELL",
                "BARCODEID": "HG003-BC-ONT",
                "SEQ_PLATFORM": "PromethION",
                "SEQ_VENDOR": "ONT",
                "ONT_R1_PATH": "/mounted/ont/HG003_chip02.fastq.gz",
                "ONT_R2_PATH": "",
            },
        ],
        "analysis_units.tsv": [
            {
                "ANALYSIS_UNIT_UID": "HG003-1x-hiomrs",
                "SAMPLEID": "HG003",
                "ANALYSIS_UNIT_EUID": "Z-HG003-ANALYSIS-UNIT-01",
                "DELIVERY_EUID": "Z-HG003-DELIVERY-01",
                "DELIVERY_PROFILE": "fixture-only",
                "CUSTOMER_DELIVERY_ID": "fixture-customer-delivery-01",
            }
        ],
        # Deliberately out of ordinal order: resolver order is explicit, not
        # accidental file row order.
        "analysis_unit_inputs.tsv": [
            {
                "ANALYSIS_UNIT_UID": "HG003-1x-hiomrs",
                "SEQUENCING_INPUT_UID": "HG003-ONT-01",
                "ROLE": "lr",
                "INPUT_ORDINAL": "3",
            },
            {
                "ANALYSIS_UNIT_UID": "HG003-1x-hiomrs",
                "SEQUENCING_INPUT_UID": "HG003-ILMN-01",
                "ROLE": "sr",
                "INPUT_ORDINAL": "1",
            },
            {
                "ANALYSIS_UNIT_UID": "HG003-1x-hiomrs",
                "SEQUENCING_INPUT_UID": "HG003-ILMN-02",
                "ROLE": "sr",
                "INPUT_ORDINAL": "2",
            },
        ],
    }


def test_resolves_hg003_across_three_physical_libraries_in_explicit_order():
    manifests = _hg003_three_library_manifests()
    original = copy.deepcopy(manifests)

    units = resolve_analysis_units(manifests)
    rows = resolve_analysis_unit_rows(manifests)

    assert manifests == original
    assert len(units) == 1
    unit = units[0]
    assert [item.input_ordinal for item in unit.inputs] == [1, 2, 3]
    assert unit.analysis_id == "HG003-1x-hiomrs"
    assert unit.analysis_unit_uid == THREE_LIBRARY_RUNTIME_ANALYSIS_UNIT_UID
    assert [item.sequencing_input_uid for item in unit.inputs] == [
        "HG003-ILMN-01",
        "HG003-ILMN-02",
        "HG003-ONT-01",
    ]
    assert [item.library_id for item in unit.inputs] == [
        "HG003-library-01",
        "HG003-library-02",
        "HG003-library-03",
    ]
    assert len(unit.sr_inputs) == 2
    assert len(unit.lr_inputs) == 1

    row = rows[0]
    assert row["ANALYSIS_ID"] == "HG003-1x-hiomrs"
    assert row["ANALYSIS_UNIT_UID"] == THREE_LIBRARY_RUNTIME_ANALYSIS_UNIT_UID
    assert row["CANONICAL_ANALYSIS_UNIT_ID"] == THREE_LIBRARY_CANONICAL_ANALYSIS_UNIT_ID
    assert row["ANALYSIS_UNIT_UID_ALGORITHM"] == ANALYSIS_UNIT_UID_FROM_EUID
    assert row["SAMPLEID"] == "HG003"
    assert row["SPECIMEN_ID"] == "HG003-specimen"
    assert row["SEQUENCING_INPUT_UIDS"] == ("HG003-ILMN-01,HG003-ILMN-02,HG003-ONT-01")
    assert row["LIBRARY_IDS"] == ("HG003-library-01,HG003-library-02,HG003-library-03")
    assert row["LIBRARY_EUID"] == ""
    assert row["LIBRARY_EUIDS"] == ("Z-HG003-LIB-01,Z-HG003-LIB-02,Z-HG003-LIB-03")
    assert row["SR_SEQUENCING_INPUT_UIDS"] == "HG003-ILMN-01,HG003-ILMN-02"
    assert row["LR_SEQUENCING_INPUT_UIDS"] == "HG003-ONT-01"
    assert row["ILMN_R1_PATH"] == (
        "/mounted/ilmn/HG003_L001_R1.fastq.gz,/mounted/ilmn/HG003_L002_R1.fastq.gz"
    )
    assert row["ONT_R1_PATH"] == "/mounted/ont/HG003_chip02.fastq.gz"
    assert row["RUNID"] == ""
    assert row["SR_RUNID"] == "ILMN-RUN-01"
    assert row["SR_LANEID"] == ""
    assert row["SR_LANEIDS"] == "L001,L002"
    assert row["SR_LIBRARY_EUID"] == ""
    assert row["SR_LIBRARY_EUIDS"] == "Z-HG003-LIB-01,Z-HG003-LIB-02"
    assert row["LR_RUNID"] == "ONT-RUN-01"

    receipt = json.loads(row["RESOLVED_INPUTS_JSON"])
    assert [record["input_ordinal"] for record in receipt] == [1, 2, 3]
    assert [record["library"]["LIBRARY_EUID"] for record in receipt] == [
        "Z-HG003-LIB-01",
        "Z-HG003-LIB-02",
        "Z-HG003-LIB-03",
    ]
    assert [record["sequencing_input"]["MODALITY"] for record in receipt] == [
        "sr",
        "sr",
        "lr",
    ]
    assert [record["sequencing_input"]["LAYOUT"] for record in receipt] == [
        "paired_fastq",
        "paired_fastq",
        "single_fastq",
    ]
    assert [
        record["sequencing_input"]["SOURCE_ARTIFACT_EUID"] for record in receipt
    ] == [
        "Z-HG003-SOURCE-ARTIFACT-01",
        "Z-HG003-SOURCE-ARTIFACT-02",
        "Z-HG003-SOURCE-ARTIFACT-03",
    ]
    assert all(
        value.startswith(TEST_ONLY_EUID_PREFIX)
        for value in (
            row["SPECIMEN_EUID"],
            row["SAMPLE_EUID"],
            row["ANALYSIS_UNIT_EUID"],
            row["DELIVERY_EUID"],
            *(record["library"]["LIBRARY_EUID"] for record in receipt),
            *(record["sequencing_input"]["SOURCE_ARTIFACT_EUID"] for record in receipt),
        )
    )


@pytest.mark.parametrize(
    ("source_field", "aligner_field", "source_path", "aligner"),
    [
        ("ONT_CRAM", "ONT_CRAM_ALIGNER", "/mounted/ont/HG003.cram", "ont"),
        ("ULTIMA_CRAM", "ULTIMA_CRAM_ALIGNER", "/mounted/ultima/HG003.cram", "ug"),
    ],
)
def test_projects_declared_source_alignment_metadata_with_native_alignment(
    source_field: str, aligner_field: str, source_path: str, aligner: str
) -> None:
    manifests = _hg003_three_library_manifests()
    source = manifests["sequencing_inputs.tsv"][2]
    source["LAYOUT"] = "aligned_cram"
    source["ONT_R1_PATH"] = ""
    source[source_field] = source_path
    source[aligner_field] = aligner
    if source_field == "ULTIMA_CRAM":
        source["MODALITY"] = "sr"
        manifests["sequencing_inputs.tsv"] = [source]
        manifests["libraries.tsv"] = [manifests["libraries.tsv"][2]]
        link = manifests["analysis_unit_inputs.tsv"][0]
        manifests["analysis_unit_inputs.tsv"] = [dict(link, ROLE="sr", INPUT_ORDINAL="1")]

    row = resolve_analysis_unit_rows(manifests)[0]

    assert row[source_field] == source_path
    assert row[aligner_field] == aligner


def test_ont_solo_selects_each_declared_input_producer_in_a_mixed_cohort() -> None:
    rows = [
        {"analysis_unit_uid": "aligned-au", "ONT_CRAM": "/input/source.cram",
         "ONT_CRAM_ALIGNER": "ont", "ONT_CRAM_SNV_CALLER": "sentdont"},
        {"analysis_unit_uid": "fastq-au", "ONT_R1_PATH": "/input/source.fastq.gz"},
        {"analysis_unit_uid": "ubam-au", "ONT_BAM": "/input/source.bam",
         "ONT_BAM_ALIGNER": "sentmm2ont"},
    ]
    assert ont_solo_alignment_lanes(rows) == {
        "aligned-au": {"ont"}, "fastq-au": {"sentmm2ont"}, "ubam-au": {"sentmm2ont"}
    }
    with pytest.raises(AnalysisInputResolutionError, match="aligned-au requires ONT FASTQ"):
        ont_solo_alignment_lanes([{**rows[0], "ONT_CRAM": ""}])


def test_preserves_activating_ultima_fraction_with_selected_ultima_cram() -> None:
    manifests = _hg003_three_library_manifests()
    source = manifests["sequencing_inputs.tsv"][2]
    source["MODALITY"] = "sr"
    source["LAYOUT"] = "aligned_cram"
    source["ONT_R1_PATH"] = ""
    source["ULTIMA_CRAM"] = "/mounted/ultima/HG003.cram"
    source["ULTIMA_CRAM_ALIGNER"] = "ug"
    manifests["sequencing_inputs.tsv"] = [source]
    manifests["libraries.tsv"] = [manifests["libraries.tsv"][2]]
    link = manifests["analysis_unit_inputs.tsv"][0]
    manifests["analysis_unit_inputs.tsv"] = [dict(link, ROLE="sr", INPUT_ORDINAL="1")]
    manifests["analysis_units.tsv"][0]["ULTIMA_SUBSAMPLE_PCT"] = "0.750"

    row = resolve_analysis_unit_rows(manifests)[0]

    assert row["ULTIMA_SUBSAMPLE_PCT"] == "0.750"
    assert row["ULTIMA_CRAM"] == "/mounted/ultima/HG003.cram"


def test_rejects_activating_ultima_fraction_with_ultima_fastq_input() -> None:
    manifests = _hg003_three_library_manifests()
    source = manifests["sequencing_inputs.tsv"][2]
    source["MODALITY"] = "sr"
    source["LAYOUT"] = "paired_fastq"
    source["ONT_R1_PATH"] = ""
    source["UG_R1_PATH"] = "/mounted/ultima/HG003_R1.fastq.gz"
    source["UG_R2_PATH"] = "/mounted/ultima/HG003_R2.fastq.gz"
    manifests["analysis_unit_inputs.tsv"][0]["ROLE"] = "sr"
    manifests["analysis_units.tsv"][0]["ULTIMA_SUBSAMPLE_PCT"] = "0.75"

    with pytest.raises(
        AnalysisInputResolutionError,
        match=r"ULTIMA_SUBSAMPLE_PCT='0.75'.*do not include an ULTIMA_CRAM",
    ):
        resolve_analysis_unit_rows(manifests)


@pytest.mark.parametrize(
    "value", ["", "None", "na", "0", "1", "-0.1", "1.1", "75", "junk", "nan", "inf"]
)
def test_nonactivating_ultima_fraction_is_noop_for_fastq_input(value: str) -> None:
    manifests = _hg003_three_library_manifests()
    source = manifests["sequencing_inputs.tsv"][2]
    source["MODALITY"] = "sr"
    source["LAYOUT"] = "paired_fastq"
    source["ONT_R1_PATH"] = ""
    source["UG_R1_PATH"] = "/mounted/ultima/HG003_R1.fastq.gz"
    source["UG_R2_PATH"] = "/mounted/ultima/HG003_R2.fastq.gz"
    manifests["analysis_unit_inputs.tsv"][0]["ROLE"] = "sr"
    manifests["analysis_units.tsv"][0]["ULTIMA_SUBSAMPLE_PCT"] = value

    row = resolve_analysis_unit_rows(manifests)[0]

    assert row["ULTIMA_SUBSAMPLE_PCT"] == value


def test_four_attempts_reuse_same_inputs_and_only_fourth_is_downsampled() -> None:
    manifests = _hg003_three_library_manifests()
    manifests["sequencing_inputs.tsv"][2]["ONT_R1_PATH"] = (
        "/mounted/ont/HG003_chip01.fastq.gz,/mounted/ont/HG003_chip02.fastq.gz"
    )
    base_unit = manifests["analysis_units.tsv"][0]
    units: list[dict[str, str]] = []
    links: list[dict[str, str]] = []
    fractions = (("", ""), ("na", "na"), ("1", "1.0"), ("0.9", "0.85"))
    input_uids = ("HG003-ILMN-01", "HG003-ILMN-02", "HG003-ONT-01")
    for attempt, (sr_fraction, lr_fraction) in enumerate(fractions, start=1):
        analysis_unit_uid = f"HG003-1x-hiomrs-attempt-{attempt}"
        units.append(
            {
                **base_unit,
                "ANALYSIS_UNIT_UID": analysis_unit_uid,
                "ANALYSIS_UNIT_EUID": f"Z-HG003-ANALYSIS-UNIT-{attempt:02d}",
                "DELIVERY_EUID": "",
                "DELIVERY_PROFILE": "",
                "CUSTOMER_DELIVERY_ID": "",
                "SUBSAMPLE_PCT": sr_fraction,
                "ONT_SUBSAMPLE_PCT": lr_fraction,
            }
        )
        links.extend(
            {
                "ANALYSIS_UNIT_UID": analysis_unit_uid,
                "SEQUENCING_INPUT_UID": input_uid,
                "ROLE": "sr" if ordinal < 3 else "lr",
                "INPUT_ORDINAL": str(ordinal),
            }
            for ordinal, input_uid in enumerate(input_uids, start=1)
        )
    manifests["analysis_units.tsv"] = units
    manifests["analysis_unit_inputs.tsv"] = links

    rows = resolve_analysis_unit_rows(manifests)

    assert [row["ANALYSIS_UNIT_UID"] for row in rows] == [
        f"na-Z-HG003-ANALYSIS-UNIT-{attempt:02d}"
        for attempt in range(1, 5)
    ]
    assert all(
        row["ANALYSIS_UNIT_UID_ALGORITHM"] == ANALYSIS_UNIT_UID_FROM_EUID
        for row in rows
    )
    assert [row["ANALYSIS_ID"] for row in rows] == [
        f"HG003-1x-hiomrs-attempt-{attempt}" for attempt in range(1, 5)
    ]
    assert {row["SAMPLEID"] for row in rows} == {"HG003"}
    assert {row["SEQUENCING_INPUT_UIDS"] for row in rows} == {
        "HG003-ILMN-01,HG003-ILMN-02,HG003-ONT-01"
    }
    assert {row["ONT_R1_PATH"] for row in rows} == {
        "/mounted/ont/HG003_chip01.fastq.gz,/mounted/ont/HG003_chip02.fastq.gz"
    }
    assert [(row["SUBSAMPLE_PCT"], row["ONT_SUBSAMPLE_PCT"]) for row in rows] == [
        ("", ""),
        ("na", "na"),
        ("1", "1.0"),
        ("0.9", "0.85"),
    ]


def test_output_is_deterministic_and_follows_analysis_units_manifest_order():
    manifests = _hg003_three_library_manifests()
    manifests["specimens.tsv"].append({"SPECIMEN_ID": "other-specimen", "SUBJECT_EUID": "fixture_subject_other-specimen"})
    manifests["samples.tsv"].append(
        {"SAMPLEID": "other-sample", "SPECIMEN_ID": "other-specimen"}
    )
    manifests["libraries.tsv"].append(
        {
            "LIBRARY_ID": "other-library",
            "SAMPLEID": "other-sample",
            "LIBPREP": "PCRFREE",
        }
    )
    manifests["sequencing_inputs.tsv"].append(
        {
            "SEQUENCING_INPUT_UID": "other-input",
            "LIBRARY_ID": "other-library",
            "MODALITY": "sr",
            "LAYOUT": "paired_fastq",
            "RUNID": "OTHER-RUN",
            "EXPERIMENTID": "OTHER-EXPERIMENT",
            "LANEID": "L001",
            "BARCODEID": "OTHER-BC",
            "SEQ_PLATFORM": "NovaSeqXPlus",
            "SEQ_VENDOR": "ILLUMINA",
            "ILMN_R1_PATH": "/mounted/ilmn/other_R1.fastq.gz",
            "ILMN_R2_PATH": "/mounted/ilmn/other_R2.fastq.gz",
        }
    )
    manifests["analysis_units.tsv"].insert(
        0,
        {
            "ANALYSIS_UNIT_UID": "other-analysis-unit",
            "SAMPLEID": "other-sample",
        },
    )
    manifests["analysis_unit_inputs.tsv"].append(
        {
            "ANALYSIS_UNIT_UID": "other-analysis-unit",
            "SEQUENCING_INPUT_UID": "other-input",
            "ROLE": "sr",
            "INPUT_ORDINAL": "1",
        }
    )

    first = resolve_analysis_unit_rows(manifests)
    second = resolve_analysis_unit_rows(copy.deepcopy(manifests))

    assert first == second
    assert [row["ANALYSIS_ID"] for row in first] == [
        "other-analysis-unit",
        "HG003-1x-hiomrs",
    ]
    assert CROCKFORD_TOKEN_RE.fullmatch(
        first[0]["ANALYSIS_UNIT_UID"].removeprefix("na-")
    )
    assert first[0]["ANALYSIS_UNIT_UID_ALGORITHM"] == (
        ANALYSIS_UNIT_UID_FROM_CANONICAL_DIGEST
    )
    assert first[1]["ANALYSIS_UNIT_UID"] == THREE_LIBRARY_RUNTIME_ANALYSIS_UNIT_UID


def test_non_subject_euids_are_optional_for_ordinary_analysis():
    manifests = _hg003_three_library_manifests()
    for manifest_name in (
        "specimens.tsv",
        "samples.tsv",
        "libraries.tsv",
        "sequencing_inputs.tsv",
        "analysis_units.tsv",
    ):
        for row in manifests[manifest_name]:
            for field in tuple(row):
                if field.endswith("_EUID") and field != "SUBJECT_EUID":
                    del row[field]

    row = resolve_analysis_unit_rows(manifests)[0]

    assert "SPECIMEN_EUID" not in row
    assert "SAMPLE_EUID" not in row
    assert "EUID" not in row["RESOLVED_INPUTS_JSON"]
    assert "ANALYSIS_UNIT_EUID" not in row
    assert "DELIVERY_EUID" not in row
    assert CROCKFORD_TOKEN_RE.fullmatch(
        row["ANALYSIS_UNIT_UID"].removeprefix("na-")
    )
    assert row["ANALYSIS_UNIT_UID_ALGORITHM"] == (
        ANALYSIS_UNIT_UID_FROM_CANONICAL_DIGEST
    )


@pytest.mark.parametrize(
    ("manifest_name", "key_field"),
    [
        ("specimens.tsv", "SPECIMEN_ID"),
        ("specimens.tsv", "SUBJECT_EUID"),
        ("samples.tsv", "SAMPLEID"),
        ("libraries.tsv", "LIBRARY_ID"),
        ("sequencing_inputs.tsv", "SEQUENCING_INPUT_UID"),
        ("analysis_units.tsv", "ANALYSIS_UNIT_UID"),
    ],
)
def test_rejects_duplicate_entity_keys(manifest_name: str, key_field: str):
    manifests = _hg003_three_library_manifests()
    duplicate = dict(manifests[manifest_name][0])
    manifests[manifest_name].append(duplicate)

    with pytest.raises(AnalysisInputResolutionError, match="duplicate key"):
        resolve_analysis_units(manifests)


def test_rejects_duplicate_join_and_duplicate_ordinal():
    duplicate_join = _hg003_three_library_manifests()
    duplicate_join["analysis_unit_inputs.tsv"].append(
        dict(duplicate_join["analysis_unit_inputs.tsv"][0])
    )
    with pytest.raises(AnalysisInputResolutionError, match="duplicate key"):
        resolve_analysis_units(duplicate_join)

    duplicate_ordinal = _hg003_three_library_manifests()
    duplicate_ordinal["analysis_unit_inputs.tsv"][0]["INPUT_ORDINAL"] = "2"
    with pytest.raises(AnalysisInputResolutionError, match="duplicate INPUT_ORDINAL"):
        resolve_analysis_units(duplicate_ordinal)


@pytest.mark.parametrize("ordinal", ["0", "01", "+1", "1.0", " 1"])
def test_rejects_noncanonical_input_ordinals(ordinal: str):
    manifests = _hg003_three_library_manifests()
    manifests["analysis_unit_inputs.tsv"][1]["INPUT_ORDINAL"] = ordinal

    with pytest.raises(AnalysisInputResolutionError, match="INPUT_ORDINAL"):
        resolve_analysis_units(manifests)


def test_rejects_noncontiguous_input_ordinals():
    manifests = _hg003_three_library_manifests()
    manifests["analysis_unit_inputs.tsv"][0]["INPUT_ORDINAL"] = "4"

    with pytest.raises(AnalysisInputResolutionError, match="contiguous 1..N"):
        resolve_analysis_units(manifests)


@pytest.mark.parametrize(
    ("manifest_name", "row_index", "field", "replacement", "parent_name"),
    [
        ("samples.tsv", 0, "SPECIMEN_ID", "missing-specimen", "specimens.tsv"),
        ("libraries.tsv", 0, "SAMPLEID", "missing-sample", "samples.tsv"),
        (
            "sequencing_inputs.tsv",
            0,
            "LIBRARY_ID",
            "missing-library",
            "libraries.tsv",
        ),
        (
            "analysis_unit_inputs.tsv",
            0,
            "ANALYSIS_UNIT_UID",
            "missing-analysis-unit",
            "analysis_units.tsv",
        ),
        (
            "analysis_unit_inputs.tsv",
            0,
            "SEQUENCING_INPUT_UID",
            "missing-input",
            "sequencing_inputs.tsv",
        ),
    ],
)
def test_rejects_missing_foreign_keys(
    manifest_name: str,
    row_index: int,
    field: str,
    replacement: str,
    parent_name: str,
):
    manifests = _hg003_three_library_manifests()
    manifests[manifest_name][row_index][field] = replacement

    with pytest.raises(AnalysisInputResolutionError, match=parent_name):
        resolve_analysis_units(manifests)


def test_rejects_unreferenced_entities():
    manifests = _hg003_three_library_manifests()
    manifests["sequencing_inputs.tsv"].append(
        {
            "SEQUENCING_INPUT_UID": "unreferenced-input",
            "LIBRARY_ID": "HG003-library-01",
            "MODALITY": "sr",
            "LAYOUT": "single_fastq",
            "ILMN_R1_PATH": "/mounted/ilmn/unreferenced_R1.fastq.gz",
        }
    )

    with pytest.raises(AnalysisInputResolutionError, match="unreferenced"):
        resolve_analysis_units(manifests)


def test_rejects_analysis_unit_crossing_samples():
    manifests = _hg003_three_library_manifests()
    manifests["specimens.tsv"].append({"SPECIMEN_ID": "other-specimen", "SUBJECT_EUID": "fixture_subject_other-specimen"})
    manifests["samples.tsv"].append(
        {"SAMPLEID": "other-sample", "SPECIMEN_ID": "other-specimen"}
    )
    manifests["libraries.tsv"][2]["SAMPLEID"] = "other-sample"

    with pytest.raises(AnalysisInputResolutionError, match="crosses SAMPLEID"):
        resolve_analysis_units(manifests)


def test_rejects_inputs_that_disagree_with_analysis_unit_sample_fk():
    manifests = _hg003_three_library_manifests()
    manifests["specimens.tsv"].append({"SPECIMEN_ID": "other-specimen", "SUBJECT_EUID": "fixture_subject_other-specimen"})
    manifests["samples.tsv"].append(
        {"SAMPLEID": "other-sample", "SPECIMEN_ID": "other-specimen"}
    )
    for library in manifests["libraries.tsv"]:
        library["SAMPLEID"] = "other-sample"
    manifests["libraries.tsv"].append(
        {
            "LIBRARY_ID": "HG003-spare-library",
            "SAMPLEID": "HG003",
            "LIBPREP": "PCRFREE",
        }
    )
    manifests["sequencing_inputs.tsv"].append(
        {
            "SEQUENCING_INPUT_UID": "HG003-spare-input",
            "LIBRARY_ID": "HG003-spare-library",
            "MODALITY": "sr",
            "LAYOUT": "paired_fastq",
            "RUNID": "SPARE-RUN",
            "EXPERIMENTID": "SPARE-EXPERIMENT",
            "LANEID": "L001",
            "BARCODEID": "SPARE-BC",
            "SEQ_PLATFORM": "NovaSeqXPlus",
            "SEQ_VENDOR": "ILLUMINA",
            "ILMN_R1_PATH": "/mounted/ilmn/spare_R1.fastq.gz",
            "ILMN_R2_PATH": "/mounted/ilmn/spare_R2.fastq.gz",
        }
    )
    manifests["analysis_units.tsv"].append(
        {"ANALYSIS_UNIT_UID": "HG003-spare-analysis", "SAMPLEID": "HG003"}
    )
    manifests["analysis_unit_inputs.tsv"].append(
        {
            "ANALYSIS_UNIT_UID": "HG003-spare-analysis",
            "SEQUENCING_INPUT_UID": "HG003-spare-input",
            "ROLE": "sr",
            "INPUT_ORDINAL": "1",
        }
    )

    with pytest.raises(AnalysisInputResolutionError, match="declares SAMPLEID"):
        resolve_analysis_units(manifests)


@pytest.mark.parametrize(
    ("role", "message"),
    [
        ("SR", "exact 'sr' or 'lr'"),
        ("long-read", "exact 'sr' or 'lr'"),
        ("other", "exact 'sr' or 'lr'"),
        (" sr", "leading or trailing whitespace"),
    ],
)
def test_rejects_any_role_other_than_exact_sr_or_lr(role: str, message: str):
    manifests = _hg003_three_library_manifests()
    manifests["analysis_unit_inputs.tsv"][0]["ROLE"] = role

    with pytest.raises(AnalysisInputResolutionError, match=message):
        resolve_analysis_units(manifests)


def test_join_role_must_equal_declared_input_modality():
    manifests = _hg003_three_library_manifests()
    manifests["analysis_unit_inputs.tsv"][0]["ROLE"] = "sr"

    with pytest.raises(
        AnalysisInputResolutionError, match="must equal declared MODALITY='lr'"
    ):
        resolve_analysis_units(manifests)


def test_rejects_opposite_role_source_fields():
    manifests = _hg003_three_library_manifests()
    manifests["sequencing_inputs.tsv"][0]["ONT_R1_PATH"] = (
        "/mounted/ont/wrong-role.fastq.gz"
    )

    with pytest.raises(AnalysisInputResolutionError, match="exactly one source bundle"):
        resolve_analysis_units(manifests)


def test_preserves_conflicting_same_role_scalar_metadata_without_guessing():
    manifests = _hg003_three_library_manifests()
    manifests["sequencing_inputs.tsv"][1]["RUNID"] = "ILMN-RUN-02"

    row = resolve_analysis_unit_rows(manifests)[0]
    assert row["SR_RUNID"] == ""
    assert row["SR_RUNIDS"] == "ILMN-RUN-01,ILMN-RUN-02"
    assert row["RUNID"] == ""


def test_rejects_duplicate_source_reference_in_one_analysis_unit():
    manifests = _hg003_three_library_manifests()
    manifests["sequencing_inputs.tsv"][1]["ILMN_R1_PATH"] = (
        "/mounted/ilmn/HG003_L001_R1.fastq.gz"
    )

    with pytest.raises(
        AnalysisInputResolutionError, match="repeats immutable source reference"
    ):
        resolve_analysis_units(manifests)


def test_rejects_implicit_combination_of_scalar_aligned_inputs():
    manifests = _hg003_three_library_manifests()
    manifests["sequencing_inputs.tsv"][2]["ONT_R1_PATH"] = ""
    manifests["sequencing_inputs.tsv"][2]["ONT_CRAM"] = "/mounted/ont/HG003_chip01.cram"
    manifests["sequencing_inputs.tsv"][2]["LAYOUT"] = "aligned_cram"
    manifests["libraries.tsv"].append(
        {
            "LIBRARY_ID": "HG003-library-04",
            "LIBRARY_EUID": "Z-HG003-LIB-04",
            "SAMPLEID": "HG003",
            "LIBPREP": "PCRFREE",
        }
    )
    manifests["sequencing_inputs.tsv"].append(
        {
            "SEQUENCING_INPUT_UID": "HG003-ONT-02",
            "LIBRARY_ID": "HG003-library-04",
            "MODALITY": "lr",
            "LAYOUT": "aligned_cram",
            "RUNID": "ONT-RUN-01",
            "EXPERIMENTID": "ONT-EXPERIMENT-01",
            "LANEID": "FLOWCELL",
            "BARCODEID": "HG003-BC-ONT",
            "SEQ_PLATFORM": "PromethION",
            "SEQ_VENDOR": "ONT",
            "ONT_CRAM": "/mounted/ont/HG003_chip02.cram",
        }
    )
    manifests["analysis_unit_inputs.tsv"].append(
        {
            "ANALYSIS_UNIT_UID": "HG003-1x-hiomrs",
            "SEQUENCING_INPUT_UID": "HG003-ONT-02",
            "ROLE": "lr",
            "INPUT_ORDINAL": "4",
        }
    )

    with pytest.raises(AnalysisInputResolutionError, match="cannot be combined"):
        resolve_analysis_units(manifests)


@pytest.mark.parametrize("invalid_library_id", ["HG003/library", "HG003.library"])
def test_runtime_identity_rejects_slash_and_dot_without_rewriting(
    invalid_library_id: str,
) -> None:
    manifests = _hg003_three_library_manifests()
    manifests["libraries.tsv"][0]["LIBRARY_ID"] = invalid_library_id
    manifests["sequencing_inputs.tsv"][0]["LIBRARY_ID"] = invalid_library_id

    with pytest.raises(
        AnalysisInputResolutionError,
        match="unsafe sequencing input" if "/" in invalid_library_id else "dots are not allowed",
    ):
        resolve_analysis_units(manifests)


def test_constructed_runtime_identity_preserves_underscores():
    value = construct_analysis_unit_id(sample_id="sample_a", specimen_id="specimen",
        library_ids=("library_one",), analysis_id="analysis")
    assert value == "sample_a-specimen-library_one-analysis"


def test_constructed_runtime_identity_uses_literal_hyphen_join() -> None:
    assert (
        construct_analysis_unit_id(
            sample_id="sample-A",
            specimen_id="specimen-B",
            library_ids=("library-C", "library-D"),
            analysis_id="attempt-E",
        )
        == "sample-A-specimen-B-library-C-library-D-attempt-E"
    )


def test_workflow_analysis_unit_uses_supplied_euid_verbatim_with_external_prefix() -> None:
    workflow_uid, algorithm = construct_workflow_analysis_unit_id(
        canonical_analysis_unit_id="sample-A-specimen-B-library-C-attempt-D",
        external_sample_id="HG003",
        analysis_unit_euid="M-BN-3V",
    )

    assert workflow_uid == "HG003-M-BN-3V"
    assert algorithm == ANALYSIS_UNIT_UID_FROM_EUID


def test_non_ursa_workflow_analysis_unit_uses_stable_lowercase_crockford_token() -> None:
    canonical = construct_analysis_unit_id(
        sample_id="sample-A",
        specimen_id="specimen-B",
        library_ids=("library-C", "library-D"),
        analysis_id="attempt-E",
    )
    first, first_algorithm = construct_workflow_analysis_unit_id(
        canonical_analysis_unit_id=canonical,
        external_sample_id="HG003",
        analysis_unit_euid="na",
    )
    second, second_algorithm = construct_workflow_analysis_unit_id(
        canonical_analysis_unit_id=canonical,
        external_sample_id="HG003",
        analysis_unit_euid="",
    )
    changed, _ = construct_workflow_analysis_unit_id(
        canonical_analysis_unit_id=canonical + "-different",
        external_sample_id="HG003",
        analysis_unit_euid="",
    )

    assert first == second
    assert first.startswith("HG003-")
    assert CROCKFORD_TOKEN_RE.fullmatch(first.removeprefix("HG003-"))
    assert first_algorithm == second_algorithm == ANALYSIS_UNIT_UID_FROM_CANONICAL_DIGEST
    assert changed != first


def test_non_ursa_workflow_analysis_unit_uses_na_prefix_when_external_id_is_blank() -> None:
    workflow_uid, algorithm = construct_workflow_analysis_unit_id(
        canonical_analysis_unit_id="sample-A-specimen-B-library-C-attempt-D",
        external_sample_id="",
        analysis_unit_euid="",
    )

    assert workflow_uid.startswith("na-")
    assert CROCKFORD_TOKEN_RE.fullmatch(workflow_uid.removeprefix("na-"))
    assert algorithm == ANALYSIS_UNIT_UID_FROM_CANONICAL_DIGEST


@pytest.mark.parametrize(
    ("external_sample_id", "analysis_unit_euid", "field"),
    [
        ("HG003/unsafe", "", "EXTERNAL_SAMPLE_ID"),
        ("HG003", "unsafe/component", "ANALYSIS_UNIT_EUID"),
    ],
)
def test_workflow_analysis_unit_rejects_unsafe_visible_identity_components(
    external_sample_id: str, analysis_unit_euid: str, field: str
) -> None:
    with pytest.raises(AnalysisInputResolutionError, match=field):
        construct_workflow_analysis_unit_id(
            canonical_analysis_unit_id="sample-A-specimen-B-library-C-attempt-D",
            external_sample_id=external_sample_id,
            analysis_unit_euid=analysis_unit_euid,
        )


def test_rejects_ambiguous_hyphen_join_collision_before_dag_construction() -> None:
    manifests = {
        "specimens.tsv": [
            {"SPECIMEN_ID": "C", "SUBJECT_EUID": "fixture_subject_C"},
            {"SPECIMEN_ID": "B-C", "SUBJECT_EUID": "fixture_subject_B-C"},
        ],
        "samples.tsv": [
            {"SAMPLEID": "A-B", "SPECIMEN_ID": "C"},
            {"SAMPLEID": "A", "SPECIMEN_ID": "B-C"},
        ],
        "libraries.tsv": [
            {"LIBRARY_ID": "D", "SAMPLEID": "A-B"},
            {"LIBRARY_ID": "D-E", "SAMPLEID": "A"},
        ],
        "sequencing_inputs.tsv": [
            {
                "SEQUENCING_INPUT_UID": "input-one",
                "LIBRARY_ID": "D",
                "MODALITY": "sr",
                "LAYOUT": "paired_fastq",
                "ILMN_R1_PATH": "/mounted/one_R1.fastq.gz",
                "ILMN_R2_PATH": "/mounted/one_R2.fastq.gz",
            },
            {
                "SEQUENCING_INPUT_UID": "input-two",
                "LIBRARY_ID": "D-E",
                "MODALITY": "sr",
                "LAYOUT": "paired_fastq",
                "ILMN_R1_PATH": "/mounted/two_R1.fastq.gz",
                "ILMN_R2_PATH": "/mounted/two_R2.fastq.gz",
            },
        ],
        "analysis_units.tsv": [
            {"ANALYSIS_UNIT_UID": "E-F", "SAMPLEID": "A-B"},
            {"ANALYSIS_UNIT_UID": "F", "SAMPLEID": "A"},
        ],
        "analysis_unit_inputs.tsv": [
            {
                "ANALYSIS_UNIT_UID": "E-F",
                "SEQUENCING_INPUT_UID": "input-one",
                "ROLE": "sr",
                "INPUT_ORDINAL": "1",
            },
            {
                "ANALYSIS_UNIT_UID": "F",
                "SEQUENCING_INPUT_UID": "input-two",
                "ROLE": "sr",
                "INPUT_ORDINAL": "1",
            },
        ],
    }

    with pytest.raises(
        AnalysisInputResolutionError,
        match="constructed runtime ANALYSIS_UNIT_UID collision",
    ):
        resolve_analysis_units(manifests)


def test_resolver_source_has_no_network_service_or_filesystem_mutation_surface():
    source_path = (
        Path(__file__).resolve().parents[1]
        / "daylily_omics_analysis"
        / "analysis_input_resolver.py"
    )
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    imported_roots: set[str] = set()
    called_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".", 1)[0])
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                called_names.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                called_names.add(node.func.attr)

    assert imported_roots <= {
        "__future__",
        "dataclasses",
        "daylily_omics_analysis",
        "hashlib",
        "json",
        "re",
        "typing",
    }
    assert called_names.isdisjoint(
        {
            "open",
            "copy",
            "copy2",
            "copyfile",
            "hardlink",
            "link",
            "makedirs",
            "mkdir",
            "rename",
            "replace",
            "request",
            "symlink",
            "urlopen",
            "write_bytes",
            "write_text",
        },
    )
