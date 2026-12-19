"""Validate native mosdepth full-reference BED evidence without inferring zeros."""
from decimal import Decimal, InvalidOperation
import gzip
from pathlib import Path
import re


def _integer(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value):
        raise ValueError(f"{label} must be a nonnegative integer")
    return int(value)


def _number(value, label):
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{label} must be finite and nonnegative") from exc
    if not number.is_finite() or number < 0:
        raise ValueError(f"{label} must be finite and nonnegative")
    return number


def _lengths(lengths):
    if not isinstance(lengths, dict) or not lengths or any(not isinstance(sn, str) or not sn or re.search(r"\s", sn)
                          or type(ln) is not int or ln <= 0 for sn, ln in lengths.items()):
        raise ValueError("Reference requires unique nonempty names and positive integer lengths")
    labels = list(lengths) + [sn + "_region" for sn in lengths] + ["total", "total_region"]
    if len(labels) != len(set(labels)):
        raise ValueError("Reference names collide with native summary labels")


def read_reference_lengths(explicit_fai):
    """Read the supplied FAI in its original order; never discover a reference."""
    lengths = {}
    for line in Path(explicit_fai).read_text(encoding="utf-8").splitlines():
        fields = line.split("\t")
        if len(fields) < 2 or fields[0] in lengths:
            raise ValueError("Malformed or repeated FAI target")
        lengths[fields[0]] = _integer(fields[1], "FAI length")
    _lengths(lengths)
    return lengths


def write_reference_bed(explicit_output, lengths):
    """Create one full-length interval per supplied target, refusing replacement."""
    _lengths(lengths)
    with Path(explicit_output).open("x", encoding="utf-8") as handle:
        for sn, ln in lengths.items():
            handle.write(f"{sn}\t0\t{ln}\n")


def read_full_reference_depth(explicit_summary, explicit_regions_gz, lengths):
    """Require complete full-BED evidence, including native no-record query zeros."""
    _lengths(lengths)
    rows = {}
    lines = Path(explicit_summary).read_text(encoding="utf-8").splitlines()
    if not lines or lines[0] != "chrom\tlength\tbases\tmean\tmin\tmax":
        raise ValueError("Expected native mosdepth summary header")
    allowed = set(lengths) | {sn + "_region" for sn in lengths} | {"total", "total_region"}
    for line in lines[1:]:
        fields = line.split("\t")
        if len(fields) != 6 or fields[0] not in allowed or fields[0] in rows:
            raise ValueError("Malformed, duplicate or unknown mosdepth summary row")
        ln, bases = (_integer(fields[i], "summary length/bases") for i in (1, 2))
        mean = _number(fields[3], "summary mean")
        low, high = (_integer(fields[i], "summary min/max") for i in (4, 5))
        if low > high or not low <= mean <= high or not ln * low <= bases <= ln * high:
            raise ValueError("Inconsistent mosdepth summary statistics")
        rows[fields[0]] = (ln, bases, mean, low, high)
    primary = {sn: rows[sn] for sn in lengths if sn in rows}
    expected = set(primary) | {sn + "_region" for sn in primary} | {"total", "total_region"}
    if set(rows) != expected:
        raise ValueError("Missing or unexpected full-BED summary auxiliary/total rows")
    for sn, row in primary.items():
        if row[0] != lengths[sn] or rows[sn + "_region"] != row:
            raise ValueError(f"Full-BED summary target/auxiliary differs: {sn}")
    reported = sum(row[0] for row in primary.values())
    covered = sum(row[1] for row in primary.values())
    if rows["total"][:2] != (reported, covered) or rows["total_region"] != rows["total"]:
        raise ValueError("Native summary aggregate length/bases or region aggregate differs")
    regions = {}
    try:
        with gzip.open(explicit_regions_gz, "rt", encoding="utf-8") as handle:
            for line in handle:
                fields = line.rstrip("\r\n").split("\t")
                if len(fields) != 4 or fields[0] not in lengths or fields[0] in regions:
                    raise ValueError("Malformed, duplicate or unknown full-reference region")
                sn = fields[0]
                if (_integer(fields[1], "region start"), _integer(fields[2], "region end")) != (0, lengths[sn]):
                    raise ValueError(f"Region does not cover the full reference target: {sn}")
                regions[sn] = _number(fields[3], "region depth")
    except (EOFError, gzip.BadGzipFile, UnicodeError) as exc:
        raise ValueError("Truncated or invalid native regions gzip") from exc
    if set(regions) != set(lengths):
        raise ValueError("Native regions do not cover every reference target")
    empty = [sn for sn in lengths if sn not in primary]
    if any(regions[sn] != 0 for sn in empty):
        raise ValueError("Summary-omitted target lacks explicit full-length zero-depth evidence")
    reference = sum(lengths.values())
    return {
        "reference_bases": reference, "covered_bases": covered,
        "reported_reference_bases": reported, "empty_query_contigs": empty,
        "mean_depth": str(Decimal(covered) / Decimal(reference)),
        "evidence": {"summary": str(Path(explicit_summary).resolve()),
                     "regions": str(Path(explicit_regions_gz).resolve()),
                     "reference_contigs": len(lengths), "reported_contigs": len(primary),
                     "full_length_region_intervals": len(regions),
                     "omitted_contig_evidence": "native full-length region depth equals zero",
                     "covered_bases_source": "exact integer sum of reported primary summary bases",
                     "aggregate_total": "matches reported primary and full-BED auxiliary sums"},
    }
