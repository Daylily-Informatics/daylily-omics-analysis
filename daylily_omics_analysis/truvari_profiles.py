"""Versioned matching policies shared by Truvari commands and receipts."""

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class TruvariProfile:
    name: str
    version: int
    status: str
    maximum_reference_distance_bp: int
    size_similarity_minimum: float
    sequence_similarity_minimum: float
    overlap_minimum: float
    refine: bool = False

    def arguments(self) -> tuple[str, ...]:
        return (
            "--passonly", "--sizemin", "50", "--sizefilt", "50", "--sizemax", "-1",
            "--refdist", str(self.maximum_reference_distance_bp),
            "--pctsize", str(self.size_similarity_minimum),
            "--pctseq", str(self.sequence_similarity_minimum),
            "--pctovl", str(self.overlap_minimum), "--pick", "ac" if self.refine else "single",
        ) + (("--chunksize", "5000", "--refine", "--dup-to-ins") if self.refine else ())

    def parameters(self) -> dict:
        return {
            **{key: value for key, value in asdict(self).items() if key != "refine"},
            "types": ["DEL", "INS"],
            "minimum_size_bp": 50,
            "maximum_size_bp": None,
            "region_policy": "Truvari includebed after native preparation" if self.refine else "record_contained_within_truth_bed",
            "pass_only": True,
            "preserve_native_query_filter": True,
            "overlap_definition": "Truvari overlap divided by longest span",
            "match_pick_policy": "ac" if self.refine else "single",
            "exact_filter_args": list(self.arguments()),
            **({"refinement": {"align": "poa", "threads": 4, "buffer": 100},
                "dup_to_ins": True, "reported_stage": "refined", "query_preparation": "native-comparison-preparation.v1",
                "query_type_scope": "sequence-compatible alleles including retained DUP"} if self.refine else {}),
        }


STRICT = TruvariProfile("strict_v1", 1, "established_diagnostic", 500, 0.7, 0.7, 0.0)
TIDDIT_INTERVAL = TruvariProfile("tiddit_interval_v1", 1, "exploratory", 1000, 0.5, 0.0, 0.5)
NIST_B = TruvariProfile("nist_b_refined_dup_to_ins_v1", 1, "selected_draft_method", 2000, 0.7, 0.7, 0.0, True)
PROFILES = {profile.name: profile for profile in (STRICT, TIDDIT_INTERVAL, NIST_B)}
PROFILE_SET = NIST_B.name
QUERY_PROFILES = {
    name: NIST_B.name for name in (
        "jasmine_full", "jasmine_final", "jasmine_companion", "cnvscope",
        "longreadsv", "sniffles2", "sniffles1_iris", "hard_snv",
        "sniffles1_iris_sharded", "sniffles1_iris_sentieon", "nicu_jasmine",
        "tagged_trussv",
    )
}
QUERY_PROFILES["tiddit"] = NIST_B.name
QUERY_PROFILES["external_sv"] = NIST_B.name
QUERY_PROFILES["nicu_jasmine"] = STRICT.name
for _dragen_query in ("dragen_sv", "dragen_cnv", "dragen_cyto", "dragen_ploidy"):
    QUERY_PROFILES[_dragen_query] = NIST_B.name


def query_profile(query: str) -> str:
    if query not in QUERY_PROFILES:
        raise ValueError(f"no configured Truvari profile for query: {query!r}")
    return QUERY_PROFILES[query]


def resolve_profile(name: str, query: str) -> TruvariProfile:
    query_profile(query)  # Unknown callers never receive an inferred default.
    if name not in PROFILES:
        raise ValueError(f"missing or unknown Truvari profile: {name!r}")
    if name == TIDDIT_INTERVAL.name and query != "tiddit":
        raise ValueError("the TIDDIT interval profile is restricted to native TIDDIT queries")
    return PROFILES[name]
