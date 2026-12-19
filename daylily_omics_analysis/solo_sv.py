"""Standalone solo SV callers. All subprocesses fail on nonzero exit."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
from daylily_omics_analysis.solo_giab import sha256_file

VENDOR_COMMIT = "71d05199f69d50cc887b0ad1de5fcfe2c37abb1f"
VENDOR_IMAGES = {
    "assembly": ("ultimagenomics/make_examples", "3.3.2"),
    "alignment": ("ultimagenomics/alignment", "3.0.8"),
    "gridss": ("ultimagenomics/gridss", "1.0.2"),
    "rematcher": ("ultimagenomics/rematcher", "1.1.2_08f0df1"),
    "gatk": ("broadinstitute/gatk", "4.6.0.0"),
}


def run(argv, *, cwd=None, capture=False):
    argv = [str(item) for item in argv]
    print(shlex.join(argv), flush=True)
    result = subprocess.run(argv, cwd=cwd, check=True, text=True,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout if capture else None


def pipeline(commands, destination):
    """Checked argv-only pipe; never ignore an earlier subprocess failure."""
    processes = []
    previous = None
    with Path(destination).open("wb") as output:
        try:
            for index, argv in enumerate(commands):
                print(shlex.join([str(value) for value in argv]), flush=True)
                proc = subprocess.Popen([str(value) for value in argv], stdin=previous,
                                        stdout=output if index == len(commands) - 1 else subprocess.PIPE)
                if previous is not None:
                    previous.close()
                previous = proc.stdout
                processes.append(proc)
            codes = [proc.wait() for proc in processes]
            if any(codes):
                raise RuntimeError(f"SV pipeline subprocess failure: {codes}")
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait()


def sort_index(source, target, threads):
    run(["samtools", "sort", "-@", threads, "-o", target, source])
    run(["samtools", "index", "-@", threads, target])


def normalize_query(source, output, sample, expected_source_sample, threads):
    names = run(["bcftools", "query", "-l", source], capture=True).splitlines()
    if names != [expected_source_sample]:
        raise ValueError(f"Native SV VCF sample {names!r} contradicts source {expected_source_sample!r}")
    rename = output / "query-sample-map.tsv"
    rename.write_text(f"{expected_source_sample}\t{sample}\n")
    reheadered = output / "query.reheader.vcf.gz"
    run(["bcftools", "reheader", "--samples", rename, "--output", reheadered, source])
    query = output / "query.vcf.gz"
    run(["bcftools", "sort", "-Oz", "-o", query, reheadered])
    run(["bcftools", "index", "--tbi", "--threads", threads, query])
    if run(["bcftools", "query", "-l", query], capture=True).splitlines() != [sample]:
        raise ValueError("Benchmark SV VCF does not contain the exact analysis unit")
    return {"source_vcf_sample": expected_source_sample, "benchmark_vcf_sample": sample,
            "transform": "sample_header_only_then_coordinate_sort", "variant_filter": None}


def sniffles(args, output, native):
    version = run(["sniffles", "--version"], capture=True).strip()
    if re.search(r"(?<![0-9.])2\.8\.0(?![0-9.])", version) is None:
        raise ValueError(f"Required Sniffles2 2.8.0; observed {version!r}")
    vcf = native / "sniffles2.vcf.gz"
    command = ["sniffles", "--input", args.cram, "--reference", args.reference,
               "--threads", args.threads, "--sample-id", args.analysis_unit,
               "--vcf", vcf, "--snf", native / "sniffles2.snf"]
    run(command)
    run(["bcftools", "index", "--force", "--tbi", "--threads", args.threads, vcf])
    if not (native / "sniffles2.snf").is_file():
        raise ValueError("Sniffles2 did not produce its declared SNF")
    transform = normalize_query(vcf, output, args.analysis_unit, args.analysis_unit, args.threads)
    return {"caller": "sniffles2", "version": version,
            "command": [str(value) for value in command], "benchmark_transform": transform}


def ultima(args, output, native):
    cfg = json.loads(args.configuration_json)
    if cfg.get("workflow_version") != "1.34.0" or cfg.get("workflow_commit") != VENDOR_COMMIT:
        raise ValueError("Ultima SV requires the approved healthomics-workflows v1.34.0 commit")
    if args.threads < 2:
        raise ValueError("Ultima SV requires at least two allocated threads")
    resources = cfg["reference_assets"]
    required = {"reference_fasta", "reference_fai", "reference_dict", "reference_alt", "ua_index", "interval_list", "blacklist"}
    if set(resources) != required:
        raise ValueError("Ultima SV reference_assets must contain the exact seven declared resources")
    for role, asset in resources.items():
        path = Path(asset["path"])
        if not path.is_absolute() or not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f"Ultima SV missing explicit {role}: {path}")
        if not str(asset.get("s3_uri", "")).startswith("s3://"):
            raise ValueError(f"Ultima SV {role} lacks its exact source URI")
        if re.fullmatch(r"[0-9a-f]{64}", str(asset.get("sha256", ""))) is None:
            raise ValueError(f"Ultima SV {role} lacks its SHA-256")
        if sha256_file(path) != asset["sha256"]:
            raise ValueError(f"Ultima SV {role} checksum mismatch")
    if Path(resources["reference_fasta"]["path"]).resolve() != Path(args.reference).resolve():
        raise ValueError("Ultima vendor reference differs from the configured DayOA alignment reference")
    paths = {role: str(Path(asset["path"]).resolve()) for role, asset in resources.items()}
    work = output / "work"
    work.mkdir()
    # GRIDSS/Picard locate the dictionary and FAI beside the reference name.
    for name, role in (("reference.fasta", "reference_fasta"), ("reference.fasta.fai", "reference_fai"),
                       ("reference.dict", "reference_dict")):
        (work / name).symlink_to(paths[role])
    args.reference = str(work / "reference.fasta")
    images = {}
    for role, (repository, version) in VENDOR_IMAGES.items():
        declared = cfg["images"][role]
        uri = declared.get("uri", "")
        if (declared.get("version") != version
                or re.fullmatch(r"docker://" + re.escape(repository) + r"@sha256:[0-9a-f]{64}", uri) is None):
            raise ValueError(f"Ultima SV {role} requires its approved version and immutable image digest")
        image = work / f"{role}.sif"
        run(["apptainer", "pull", image, uri])
        images[role] = image

    def container(role, argv, cwd=work):
        return ["apptainer", "exec", "--cleanenv", "--bind", "/fsx:/fsx:ro",
                "--bind", f"{output}:{output}:rw", "--pwd", cwd, images[role], *argv]

    header = run(["samtools", "view", "-H", args.cram], capture=True)
    sample_names = {field[3:] for line in header.splitlines() if line.startswith("@RG\t")
                    for field in line.split("\t") if field.startswith("SM:")}
    if len(sample_names) != 1:
        raise ValueError("Ultima germline SV requires one unambiguous source CRAM SM")
    source_sample = next(iter(sample_names))
    intervals = work / "intervals"
    run(container("gatk", ["gatk", "IntervalListTools", f"INPUT={paths['interval_list']}",
        f"OUTPUT={intervals}", "SCATTER_COUNT=200", "SUBDIVISION_MODE=BALANCING_WITHOUT_INTERVAL_SUBDIVISION_WITH_OVERFLOW",
        "UNIQUE=true", "SORT=true", "BREAK_BANDS_AT_MULTIPLES_OF=10000000"]))
    interval_files = sorted(intervals.glob("*/scattered.interval_list"))
    if len(interval_files) != 200:
        raise ValueError(f"Expected 200 vendor germline intervals, received {len(interval_files)}")

    def assemble(item):
        index, interval = item
        shard = work / f"shard-{index:03d}"
        shard.mkdir()
        bed = shard / "interval.bed"
        run(container("gatk", ["gatk", "IntervalListToBed", "-I", interval, "-O", bed], shard))
        prefix = shard / "assembly"
        run(container("assembly", ["tool", "--input", args.cram, "--cram-index", args.crai,
            "--output", prefix, "--ref", args.reference, "--bed", bed,
            "--min-base", "0", "--min-mapq", "5", "--median-coverage", "1",
            "--background-median-coverage", "1", "--max-reads-per-region", "1500",
            "--min-feature-length", "10", "--min-mismatch-count", "5",
            "--max-num-haps", "40", "--prog", "--sv", "--realigned-sam"], shard))
        bam = shard / "assembly.bam"
        sort_index(str(prefix) + "_hap_out.sam", bam, 1)
        return shard, bed, bam

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.threads // 2)) as pool:
        shards = list(pool.map(assemble, enumerate(interval_files)))
    assembly = work / "assembly.bam"
    run(["samtools", "merge", "-@", args.threads, "-o", assembly, *[item[2] for item in shards]])
    run(["samtools", "index", assembly])
    aligned = work / "ua.bam"
    pipeline([
        ["samtools", "view", "-h", "-@", "1", assembly],
        container("alignment", ["/ua/ua", "--index", paths["ua_index"], "--align", "true",
            "--progress", "--tp", "reference", "--alt=" + paths["reference_alt"],
            "--json=" + str(work / "ua.%s.json"), "--nthread", max(1, args.threads - 4),
            "--sam-input", "-", "--sam-output", "-", "--seed-score-ratio", "0.5",
            "--vector", "--soft-clipping", "--realignment-tag", "re", "--mismatch-cost", "-6"]),
        ["samtools", "view", "-b", "-@", "1", "-"]], aligned)
    best = work / "best.unsorted.bam"
    run(container("gridss", ["python3", "/opt/gridss/choose_best_haplotype_realignment.py",
        "--alignment_source", assembly, "--alignment_source", aligned, "--output", best,
        "--min_mapping_quality", "60"]))
    best_sorted = work / "best.bam"
    sort_index(best, best_sorted, args.threads)
    homopolymer = work / "homopolymer.unsorted.bam"
    run(container("gridss", ["python3", "/opt/gridss/align_long_homopolymers.py", "--input", best_sorted,
        "--output", homopolymer, "--reference", args.reference, "--homopolymer_length", "10"]))
    homopolymer_sorted = work / "homopolymer.bam"
    sort_index(homopolymer, homopolymer_sorted, args.threads)

    def rematch(item):
        shard, bed, _ = item
        matches = shard / "matches.tsv"
        run(container("rematcher", ["sv_rematch", "-b", bed, "-j", "2", "-t", "-a", "-v",
            "-l", "10", "-s", "5", "-m", "5", "-L", "50000", args.cram,
            homopolymer_sorted, args.reference, matches], shard))
        return matches

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.threads // 2)) as pool:
        matches = list(pool.map(rematch, shards))
    all_matches = work / "all_matches.tsv"
    pipeline([["env", "LC_ALL=C", "sort", "-T", work, "-m", "-k1,1", "-k3,3rn", *matches],
              ["awk", "$1 != prev { print; prev = $1 }"],
              ["env", "LC_ALL=C", "sort", "-T", work, "-k2,2"]], all_matches)
    name_sorted = work / "assembly.name.bam"
    run(["samtools", "sort", "-N", "-@", args.threads, "-o", name_sorted, homopolymer_sorted])
    support_names = work / "support.name.bam"
    run(container("rematcher", ["sv_rematch", "-v", "-S", "-M", all_matches,
        name_sorted, args.reference, support_names]))
    support = work / "support.bam"
    sort_index(support_names, support, args.threads)
    gridss_config = native / "gridss.config"
    gridss_config.write_text("\n".join([
        "variantcalling.breakpointLowQuality = 120.0", "variantcalling.breakendLowQuality = 120.0",
        "variantcalling.writeFiltered = true", "variantcalling.requireReadPair = false",
        "variantcalling.requireSplitRead = false", "variantcalling.callUnassembledBreakends = true",
        "variantcalling.callUnassembledBreakpoints = true", "variantcalling.breakendMaxAssemblySupportBias = 100",
        "variantcalling.breakpointMaxAssemblySupportBias = 100", "variantcalling.includeSingleAssemblyFilter = false",
        "variantcalling.requiredReadAndAssemblyBreakpointOverlap = 5"]) + "\n")
    jar = "/opt/gridss/gridss--gridss-jar-with-dependencies.jar"
    identified = native / "identified.vcf"
    run(container("gridss", ["java", "-Xmx14g", "-cp", jar, "gridss.IdentifyVariants",
        "SAMPLE_NAMES=" + source_sample, "R=" + args.reference, "O=" + str(identified),
        "BLACKLIST=" + paths["blacklist"], "ASSEMBLY=" + str(support), "C=" + str(gridss_config)]))
    filtered = native / "prefiltered.vcf.gz"
    run(["bcftools", "view", "-Oz", "-i", "QUAL>120", "-o", filtered, identified])
    run(["bcftools", "index", "-t", filtered])
    annotated = native / "annotated.vcf"
    run(container("gridss", ["java", "-Xmx56g", "-cp", jar, "gridss.AnnotateVariants",
        "INPUT_VCF=" + str(filtered), "R=" + args.reference, "I=" + args.cram,
        "BLACKLIST=" + paths["blacklist"], "ASSEMBLY=" + str(support), "C=" + str(gridss_config),
        "OUTPUT_VCF=" + str(annotated), "THREADS=" + str(args.threads)]))
    annotated_gz = native / "annotated.vcf.gz"
    run(["bcftools", "view", "-Oz", "-o", annotated_gz, annotated])
    run(["bcftools", "index", "-t", annotated_gz])
    linked = native / "linked.vcf"
    run(container("gridss", ["Rscript", "/opt/gridss/link_breakpoints.R", "--input", annotated_gz,
        "--fulloutput", linked, "--ref", args.reference, "--scriptdir", "/opt/gridss/"]))
    converted = native / "converted.vcf"
    run(container("gridss", ["Rscript", "/opt/gridss/convert_vcf_format.R", "--input_vcf", str(linked) + ".bgz",
        "--output_vcf", converted, "--reference", args.reference, "--n_jobs", args.threads]))
    final_native = native / "ultima_gridss.vcf.gz"
    run(["bcftools", "sort", "-Oz", "-o", final_native, str(converted) + ".bgz"])
    run(["bcftools", "index", "-t", final_native])
    transform = normalize_query(final_native, output, args.analysis_unit, source_sample, args.threads)
    return {"caller": "ultima_gridss", "workflow_version": "1.34.0", "workflow_commit": VENDOR_COMMIT,
            "images": cfg["images"], "reference_assets": resources, "germline": True,
            "assembly_intervals": 200, "ua_realignment": True, "germline_linking": True,
            "symbolic_vcf_conversion": True, "prefilter": "QUAL>120", "benchmark_transform": transform}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("caller", choices=("sniffles2", "ultima_gridss"))
    parser.add_argument("--analysis-unit", required=True)
    parser.add_argument("--cram", required=True)
    parser.add_argument("--crai", required=True)
    parser.add_argument("--reference", required=True)
    parser.add_argument("--threads", required=True, type=int)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--configuration-json")
    args = parser.parse_args()
    if args.threads < 1 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.analysis_unit):
        raise ValueError("Invalid analysis unit or allocated thread count")
    source_cram = Path(args.cram).resolve(strict=True)
    source_crai = Path(args.crai).resolve(strict=True)
    args.reference = str(Path(args.reference).resolve(strict=True))
    source_reference = args.reference
    for path in (source_cram, source_crai, args.reference + ".fai"):
        if not Path(path).is_file():
            raise ValueError(f"Required caller index is missing: {path}")
    output = Path(args.output_dir).resolve()
    native = output / "native"
    native.mkdir(parents=True, exist_ok=False)
    # Keep caller-created metrics beside a local name; source run data stays read-only.
    (output / "input.cram").symlink_to(source_cram)
    (output / "input.cram.crai").symlink_to(source_crai)
    args.cram = str(output / "input.cram")
    args.crai = str(output / "input.cram.crai")
    os.environ["TMPDIR"] = str(output)
    result = sniffles(args, output, native) if args.caller == "sniffles2" else ultima(args, output, native)
    result.update(schema="dayoa.solo_sv/1", analysis_unit=args.analysis_unit,
                  source_cram=str(source_cram), source_crai=str(source_crai), reference_fasta=source_reference)
    (native / "provenance.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
