"""Truvari 5.4 POA refinement with deduplication and monitored workers.

This explicit execution route preserves native refinement regions, haplotype
construction, POA alignment, variant matching and original-record accounting.
It does not patch the installed package or replace functions at runtime.
Upstream algorithm: https://github.com/ACEnglish/truvari/blob/v5.4.0/truvari/refine.py
Deduplication: https://github.com/ACEnglish/truvari/wiki/phab#--no-dedup
"""

from __future__ import annotations

import functools
import hashlib
import importlib.metadata
import json
import logging
import os
from pathlib import Path
import re
import sys
import subprocess
import tempfile


SEEDED_POA_MIN_LENGTH = 10_000
ABPOA_VERSION = "1.5.7"
ABPOA_SEEDED_ARGS = [
    "-S", "-r", "1", "-m", "0", "-M", "2", "-X", "4",
    "-O", "4,24", "-E", "2,1", "-b", "10", "-f", "0.01",
    "-k", "19", "-w", "10", "-n", "500", "-d", "1",
]


def _poa_with_long_region_seeding(haplotypes, *, evidence_dir):
    """Select the reviewed seeded abPOA route for long haplotypes before MSA."""
    from truvari import phab

    longest = max(map(len, haplotypes.values()))
    if longest <= SEEDED_POA_MIN_LENGTH:
        return phab.run_poa(haplotypes)
    binary = Path(sys.executable).parent / "abpoa"
    if not binary.is_file():
        raise RuntimeError(f"Required pinned abPOA executable is missing: {binary}")
    version = subprocess.run(
        [str(binary), "--version"], check=True, capture_output=True, text=True
    ).stdout.strip()
    if version != ABPOA_VERSION:
        raise RuntimeError(f"Expected abPOA {ABPOA_VERSION}, observed {version}")
    scratch = os.environ.get("TMPDIR")
    if not scratch or not Path(scratch).is_dir():
        raise RuntimeError("Seeded POA requires an explicit existing TMPDIR")
    # Preserve Truvari 5.4's descending (length, sequence, name) input order.
    parts = sorted((len(seq), seq, name) for name, seq in haplotypes.items())
    parts.reverse()
    names = [name for _, _, name in parts]
    ids = [f"dayoa_h{index}" for index in range(len(parts))]
    with tempfile.TemporaryDirectory(prefix="dayoa-seeded-poa-", dir=scratch) as tmp:
        source = Path(tmp) / "haplotypes.fa"
        source.write_text("".join(
            f">{key}\n{seq}\n" for key, (_, seq, _) in zip(ids, parts)
        ))
        command = [str(binary), *ABPOA_SEEDED_ARGS, str(source)]
        logging.info("Seeded POA for %s: longest=%d haplotypes=%d", names, longest, len(parts))
        completed = subprocess.run(command, capture_output=True, text=True)
        sys.stderr.write(completed.stderr)
        completed.check_returncode()
        records = list(phab.fasta_reader(completed.stdout))
    if len(records) != len(ids) or {key for key, _ in records} != set(ids):
        raise RuntimeError("Seeded POA did not retain every input haplotype ID")
    aligned = dict(records)
    widths = {len(seq) for seq in aligned.values()}
    if len(widths) != 1 or 0 in widths:
        raise RuntimeError("Seeded POA returned an empty or inconsistent MSA")
    for key, (_, seq, _) in zip(ids, parts):
        if aligned[key].replace("-", "").upper() != seq.upper():
            raise RuntimeError(f"Seeded POA changed the haplotype sequence: {key}")
    locus = next(name for name in names if name.startswith("ref_"))
    record = {
        "schema": "dayoa.seeded_poa_region/1.0", "locus": locus,
        "backend": "abpoa_seeded_cli", "abpoa_version": version,
        "maximum_haplotype_length": longest, "haplotype_count": len(parts),
        "arguments": ABPOA_SEEDED_ARGS, "input_order": names,
        "sequence_sha256": {
            name: hashlib.sha256(seq.encode()).hexdigest() for _, seq, name in parts
        },
        "alignment_columns": next(iter(widths)),
        "all_input_haplotypes_reconstructed": True,
        "matching_thresholds_changed": False,
        "harmonization_seeding_changed": True,
    }
    path = evidence_dir / (hashlib.sha256(locus.encode()).hexdigest() + ".json")
    with path.open("x") as out:
        json.dump(record, out, indent=2)
        out.write("\n")
    return {name: aligned[key] for name, key in zip(names, ids)}


class _PhabCompletion(logging.Handler):
    """Require every requested region to finish; upstream permits partial output."""

    def __init__(self, expected: int):
        super().__init__()
        self.expected = expected
        self.finished = False
        self.errors: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if record.levelno >= logging.ERROR:
            self.errors.append(message)
        match = re.fullmatch(r"Completed (\d+) / (\d+) \(\d+%\) Loci; (\d+) Failed", message)
        if match:
            completed, total, failed = map(int, match.groups())
            self.finished = completed == total == self.expected and failed == 0

    def require_complete(self) -> None:
        if self.errors or not self.finished:
            raise RuntimeError(
                "PHAB did not complete every region; refusing refined metrics: "
                + json.dumps({"expected": self.expected, "all_complete": self.finished,
                              "errors": self.errors})
            )


def _refine(benchdir: str, *, seeded_long_regions: bool) -> None:
    import truvari
    from truvari import phab, refine
    from truvari.make_ga4gh import make_ga4gh

    args = refine.parse_args([benchdir])
    params = refine.check_params(args)
    if (args.align, args.threads, args.buffer, args.coords,
            args.use_original_vcfs, args.write_phab, args.subset) != (
            "poa", 4, 100, "R", False, False, False):
        raise RuntimeError("Unexpected Truvari 5.4 refinement contract")
    root = Path(benchdir)
    truvari.setup_logging(
        args.debug, truvari.LogFileStderr(str(root / "refine.log.txt")), show_version=True
    )
    logging.info("Params:\n%s", json.dumps(vars(args), indent=4))
    # Separate evaluation coordinates from haplotype reconstruction context.
    # Native refine.resolve_regions expands the evaluation regions by buffer;
    # use the original BED for counts/GA4GH and retain 100 bp only in PHAB.
    from argparse import Namespace
    evaluation_args = Namespace(**{**vars(args), "buffer": 0})
    regions = refine.initial_stratify(
        args.benchdir, refine.resolve_regions(params, evaluation_args), args.threads
    )
    base_vcf, comp_vcf = refine.consolidate_bench_vcfs(args.benchdir)
    regions["refined"] = (regions["in_fn"] > 0) & (regions["in_fp"] > 0)
    regions["refined"] |= (regions["in_fn"] > 0) & (
        regions[["in_tp", "in_fp"]].sum(axis=1) > 0
    )
    regions["refined"] |= (regions["in_fp"] > 0) & (
        regions[["in_tpbase", "in_fn"]].sum(axis=1) > 0
    )
    selected = regions[regions["refined"]]
    coordinates = selected[["chrom", "start", "end"]].to_numpy().tolist()
    logging.info("%d regions to be refined", len(coordinates))
    reeval_bed = str(root / "refine.selected_regions.bed")
    selected.to_csv(reeval_bed, sep="\t", header=False, index=False)
    phab_vcf = str(root / "phab.output.vcf.gz")
    info = phab.VCFtoHaplotypes(
        reference_fn=args.reference, vcf_fns=[base_vcf, comp_vcf],
        samples=[params.bSample, params.cSample],
        passonly=params.passonly, max_size=params.sizemax,
    )
    region_evidence = root / "seeded_poa_regions"
    region_evidence.mkdir()
    completion = _PhabCompletion(len(coordinates))
    logging.getLogger().addHandler(completion)
    try:
        # The native monitored route detects dead workers. Deduplication retains
        # the original sample/haplotype names after aligning unique sequences.
        # With no loci, the native in-memory route writes a header-only VCF;
        # the monitored implementation would divide by zero for an empty list.
        phab.run_phab(
            info, coordinates, phab_vcf, buffer=args.buffer,
            align_method=(functools.partial(
                _poa_with_long_region_seeding, evidence_dir=region_evidence
            ) if seeded_long_regions else phab.run_poa),
            dedup=True, in_mem=not bool(coordinates), threads=args.threads,
        )
        if coordinates:
            completion.require_complete()
    finally:
        logging.getLogger().removeHandler(completion)
    if params.bSample == params.cSample:
        params.cSample += ":1"
        logging.warning("Comparision sample %s renamed to avoid name collision", params.cSample)
    logging.info("Running bench")
    outdir = str(root / "phab_bench")
    truvari.Bench(
        params=truvari.VariantParams(params, no_ref="a", short_circuit=True),
        base_vcf=phab_vcf, comp_vcf=phab_vcf, outdir=outdir,
        includebed=reeval_bed,
    ).run()
    regions = refine.refined_stratify(outdir, coordinates, regions, args.threads)
    report = refine.make_region_report(regions)
    regions.to_csv(root / "refine.regions.txt", sep="\t", index=False)
    (root / "refine.region_summary.json").write_text(
        json.dumps(report, indent=4) + "\n"
    )
    output = make_ga4gh(args.benchdir, str(root / "refine"), pull_refine=True,
                       write_phab=args.write_phab, subset=args.subset)
    (root / "refine.variant_summary.json").write_text(
        json.dumps(output.stats, indent=4) + "\n"
    )
    (root / "refinement_execution.json").write_text(json.dumps({
        "schema": "dayoa.truvari_refinement_execution/1.0",
        "truvari": "5.4.0", "adapter": "bounded_evaluation_poa_v3",
        "evaluation_bed": params.includebed, "evaluation_buffer": 0,
        "haplotype_context_buffer": 100, "seeded_long_regions": seeded_long_regions,
        "align": "poa", "threads": 4, "buffer": 100,
        "deduplicate_haplotypes": True, "monitored_workers": bool(coordinates),
        "selected_regions": len(coordinates), "all_regions_completed": True,
        "matching_thresholds_changed": False,
        "harmonization_seeding_changed": seeded_long_regions,
        "seeded_poa_minimum_length_exclusive": SEEDED_POA_MIN_LENGTH,
        "seeded_region_count": len(list(region_evidence.glob("*.json"))),
        "seeded_region_receipts": "seeded_poa_regions/",
        "abpoa_version": ABPOA_VERSION,
    }, indent=2) + "\n")
    logging.info("Stats: %s", json.dumps(output.stats, indent=4))
    logging.info("Finished refine")


def main(argv: list[str] | None = None) -> int:
    if importlib.metadata.version("truvari") != "5.4.0":
        raise RuntimeError("POA dedup adapter requires pinned Truvari 5.4.0")
    if importlib.metadata.version("pyabpoa") != ABPOA_VERSION:
        raise RuntimeError("Seeded POA adapter requires pinned pyabpoa " + ABPOA_VERSION)
    from truvari import bench

    command = list(sys.argv[1:] if argv is None else argv)
    if command.count("--refine") != 1:
        raise ValueError("Expected exactly one native bench --refine flag")
    seeded = "--dayoa-seeded-long-regions" in command
    if seeded:
        command.remove("--dayoa-seeded-long-regions")
    parsed = bench.parse_args(command)
    command.remove("--refine")
    bench.bench_main(command)
    _refine(parsed.output, seeded_long_regions=seeded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
