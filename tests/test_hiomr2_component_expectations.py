from __future__ import annotations

import pytest

from daylily_omics_analysis import hiomr2_component_expectations as expectations


def test_segdup_aliases_normalize_without_reordering() -> None:
    assert expectations.normalize_segdup_genes(["GBA1", "HBA", "RCCX1", "RHD"]) == (
        "GBA",
        "HBA",
        "RCCX",
        "RH",
    )


def test_duplicate_aliases_are_rejected() -> None:
    with pytest.raises(
        expectations.Hiomr2ComponentExpectationError,
        match="duplicate",
    ):
        expectations.normalize_segdup_genes(["GBA", "GBA1"])


def test_configuration_is_authoritative_for_expected_and_disabled_genes() -> None:
    payload = expectations.build_expectations(
        analysis_unit_uid="AU1",
        sample_id="S1",
        configured_segdup_genes=["HBA", "GBA1"],
    )

    assert payload["configured_component_ids"] == [
        *expectations.CORE_COMPONENT_IDS,
        *expectations.INDEPENDENT_COMPONENT_IDS,
        *expectations.DEPENDENT_COMPONENT_IDS,
        "segdup:HBA",
        "segdup:GBA",
    ]
    assert payload["configured_segdup_genes"] == ["HBA", "GBA"]
    disabled = {row["component_id"]: row["status"] for row in payload["not_configured"]}
    assert disabled["segdup:CFH"] == "NOT_CONFIGURED"
    assert "segdup:HBA" not in disabled
    assert "segdup:GBA" not in disabled
    assert payload["configured_optional_component_ids"] == []
    assert all(
        disabled[component] == "NOT_CONFIGURED"
        for component in expectations.OPTIONAL_COMPONENT_IDS
    )


def test_empty_segdup_configuration_disables_every_gene() -> None:
    payload = expectations.build_expectations(
        analysis_unit_uid="AU1",
        sample_id="S1",
        configured_segdup_genes=[],
    )

    assert payload["configured_component_ids"] == list(
        (
            *expectations.CORE_COMPONENT_IDS,
            *expectations.INDEPENDENT_COMPONENT_IDS,
            *expectations.DEPENDENT_COMPONENT_IDS,
        )
    )
    assert len(payload["not_configured"]) == (
        len(expectations.SUPPORTED_SEGDUP_GENES)
        + len(expectations.OPTIONAL_COMPONENT_IDS)
    )


def test_optional_components_follow_authoritative_per_au_order() -> None:
    assessment_id = "assessment-v1-" + "a" * 64
    configured = (
        "rtg_vcfeval",
        f"truvari:sniffles2:{assessment_id}",
        f"truvari:longreadsv:{assessment_id}",
        f"truvari:tiddit:{assessment_id}",
        f"truvari:tagged_trussv:{assessment_id}",
        "vcf_statistics",
        "ganon2_sr",
        "ganon2_lr",
    )
    payload = expectations.build_expectations(
        analysis_unit_uid="AU1",
        sample_id="S1",
        configured_segdup_genes=[],
        configured_optional_component_ids=configured,
    )

    assert payload["configured_optional_component_ids"] == list(configured)
    assert payload["configured_component_ids"][-len(configured) :] == list(configured)
    assert not any(
        row["component_id"] in configured for row in payload["not_configured"]
    )


def test_truvari_needs_assessment_identity() -> None:
    with pytest.raises(expectations.Hiomr2ComponentExpectationError, match="assessment IDs"):
        expectations.build_expectations(
            analysis_unit_uid="AU1",
            sample_id="S1",
            configured_segdup_genes=[],
            configured_optional_component_ids=["truvari:sniffles2"],
        )
