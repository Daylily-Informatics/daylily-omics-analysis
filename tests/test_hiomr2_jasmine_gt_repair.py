from __future__ import annotations

import pytest

from daylily_omics_analysis.hiomr2_jasmine_gt_repair import (
    Hiomr2JasmineGtRepairError,
    normalize_biallelic_genotype,
    normalize_genotype_for_alt_count,
)
from daylily_omics_analysis.hiomr2_jasmine_integration import (
    Cluster,
    Hiomr2JasmineIntegrationError,
    SourceRecord,
    _partition_clusters_by_sample,
    _sample_gt,
)


@pytest.mark.parametrize(
    ("native", "expected"),
    (
        ("0/0", "0/0"),
        ("0/1", "0/1"),
        ("1|2", "1|1"),
        ("2/0", "1/0"),
        ("./2", "./1"),
        ("2", "1"),
        (".", "."),
    ),
)
def test_normalize_biallelic_genotype(native: str, expected: str) -> None:
    assert normalize_biallelic_genotype(native) == expected


@pytest.mark.parametrize("native", ("1||2", "A/1", "1/", "/1"))
def test_normalize_biallelic_genotype_rejects_malformed(native: str) -> None:
    with pytest.raises(Hiomr2JasmineGtRepairError):
        normalize_biallelic_genotype(native)


def test_normalize_genotype_preserves_valid_multiallelic_indexes() -> None:
    assert normalize_genotype_for_alt_count("1|2", alt_count=2) == "1|2"
    assert normalize_genotype_for_alt_count("2|3", alt_count=2) == "2|1"


def _record(sample: str = "HG002-AU") -> SourceRecord:
    return SourceRecord(
        source_key="SRC_test",
        source_id="JSRC_test",
        sample=sample,
        caller="longreadsv",
        source_path="/tmp/source.vcf.gz",
        ordinal=1,
        chrom="chr1",
        pos=100,
        original_id="record-1",
        ref="A",
        alt="<DEL>",
        native_filter="PASS",
        native_info="SVTYPE=DEL;END=150;SVLEN=-50",
        native_format="GT",
        native_sample="1|2",
        genotype="1|2",
        cn=None,
        normalized_svtype="DEL",
        normalized_end=150,
        normalized_svlen=-50,
        raw_line_sha256="0" * 64,
        mergeable=True,
        companion_reason="jasmine_compatible",
    )


def test_integrated_sample_gt_collapses_multiallelic_native_index() -> None:
    record = _record()

    assert _sample_gt((record,), "HG002-AU") == "1|1"


def test_partition_clusters_by_sample_preserves_cluster_identity() -> None:
    hg002 = _record("HG002-AU")
    hg003 = _record("HG003-AU")
    cluster = Cluster(
        cluster_id="JASMINE_CLUSTER_1",
        members=(hg002, hg003),
        destination="final",
        routing_reason="merged",
    )

    partitioned = _partition_clusters_by_sample((cluster,), ("HG002-AU", "HG003-AU"))

    assert partitioned["HG002-AU"][0].cluster_id == cluster.cluster_id
    assert partitioned["HG002-AU"][0].members == (hg002,)
    assert partitioned["HG003-AU"][0].members == (hg003,)


def test_partition_clusters_by_sample_rejects_undeclared_sample() -> None:
    cluster = Cluster(
        cluster_id="JASMINE_CLUSTER_1",
        members=(_record("UNDECLARED-AU"),),
        destination="final",
        routing_reason="merged",
    )

    with pytest.raises(Hiomr2JasmineIntegrationError, match="undeclared sample"):
        _partition_clusters_by_sample((cluster,), ("HG002-AU",))
