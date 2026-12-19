"""Bind canonical short-read alignment and deduplication to declared inputs."""

from dataclasses import dataclass
from urllib.parse import quote

from daylily_omics_analysis.analysis_downsampling import normalize_subsample_fraction


ALIGNERS = frozenset({"bmem3", "bwa2a", "sent", "sentcg"})
_VENDOR_PLATFORMS = {
    "CG": "DNBSEQ",
    "DNBSEQ": "DNBSEQ",
    "ILLUMINA": "ILLUMINA",
    "ILMN": "ILLUMINA",
    "MGI": "DNBSEQ",
}
_EMPTY = {"", "na", "none", "null"}


@dataclass(frozen=True)
class ReadGroup:
    key: str
    id: str
    sample: str
    library: str
    platform: str
    platform_unit: str
    r1: str
    r2: str

    @property
    def sam_header(self):
        fields = [
            "@RG", f"ID:{self.id}", f"SM:{self.sample}",
            f"LB:{self.library}", f"PL:{self.platform}",
        ]
        if self.platform_unit:
            fields.append(f"PU:{self.platform_unit}")
        return r"\t".join(fields)


def _duplicate_group_libraries(record, pairs, prepared_read_groups, context):
    source = record["sequencing_input"]
    if source.get("SOURCE_PROVENANCE_KIND") != "derived_sample_dataset":
        library = record["library_id"]
        if not library or library.lower() in _EMPTY:
            raise ValueError(f"{context} requires a physical LIBRARY_ID for duplicate grouping")
        return [library] * len(pairs)

    uid = record["sequencing_input_uid"]
    declaration = prepared_read_groups.get(uid) if isinstance(prepared_read_groups, dict) else None
    if (not isinstance(declaration, dict) or declaration.get("source_dataset_id") != source["SOURCE_DATASET_ID"]
            or not isinstance(declaration.get("pairs"), list)):
        raise ValueError(f"{context} requires its preparation's original library assignment for each FASTQ pair")
    libraries = {}
    for group in declaration["pairs"]:
        if not isinstance(group, dict) or any(not isinstance(group.get(k), str) for k in ("r1", "r2", "library")):
            raise ValueError(f"{context} has an incomplete prepared read-group assignment")
        key = (group["r1"], group["r2"])
        library = group["library"]
        if key in libraries or library.strip().casefold() in _EMPTY | {"unknown", "unknownlibrary"}:
            raise ValueError(f"{context} requires one declared original library per prepared FASTQ pair")
        libraries[key] = library
    if len(pairs) != len(libraries) or set(pairs) != libraries.keys():
        raise ValueError(f"{context} original library assignments must match the selected paired FASTQs")
    return [libraries[pair] for pair in pairs]


def short_read_groups(sample, resolved_sr_records, *, parse_pairs, subsample=None, prepared_read_groups=None):
    """Use one pairing stream per read group and its original library for duplicate grouping."""
    if normalize_subsample_fraction(subsample, field_name="SUBSAMPLE_PCT"):
        raise ValueError(f"prodv3 canonical alignment for {sample!r} requires full-depth reads")
    groups = []
    for record in resolved_sr_records:
        uid = record["sequencing_input_uid"]
        source = record["sequencing_input"]
        context = f"prodv3 analysis unit {sample!r}, sequencing input {uid!r}"
        platform = _VENDOR_PLATFORMS.get(source["SEQ_VENDOR"].upper())
        if source["LAYOUT"] != "paired_fastq" or not platform:
            raise ValueError(f"{context} requires declared Illumina or MGI paired FASTQ")
        if source.get("ILMN_TRIM_READ_LENGTH", "").lower() not in _EMPTY | {"0"}:
            raise ValueError(f"{context} requires full-length FASTQ without ILMN_TRIM_READ_LENGTH")

        run = source["RUNID"]
        lane = source["LANEID"]
        platform_unit = f"{run}.{lane}" if all(v.lower() not in _EMPTY for v in (run, lane)) else ""
        r1_paths, r2_paths = parse_pairs(
            source["ILMN_R1_PATH"], source["ILMN_R2_PATH"], context=context, require_r2=True,
        )
        if not r1_paths:
            raise ValueError(f"{context} has no paired FASTQ paths")
        pairs = list(zip(r1_paths, r2_paths, strict=True))
        libraries = _duplicate_group_libraries(record, pairs, prepared_read_groups, context)
        for chunk, ((r1, r2), library) in enumerate(zip(pairs, libraries, strict=True), start=1):
            if any(set(value) & {"\\", "\t", "\r", "\n"} for value in (library, platform_unit)):
                raise ValueError(f"{context} has fields incompatible with the SAM read-group header")
            key = f"{record['input_ordinal']}_{chunk}"
            read_group_id = f"input.{quote(uid, safe='')}"
            if len(r1_paths) > 1:
                read_group_id += f":{chunk}"
            groups.append(ReadGroup(key, read_group_id, sample, library, platform, platform_unit, r1, r2))
    if not groups:
        raise ValueError(f"prodv3 analysis unit {sample!r} has no supported short-read input")
    return tuple(groups)
