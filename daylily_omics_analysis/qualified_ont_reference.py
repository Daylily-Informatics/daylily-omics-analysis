"""Measure retained GIAB ONT reads against their QC-cleared original acquisition and source FASTQ."""

import argparse
from collections import Counter
import gzip
import json
from pathlib import Path
import subprocess
import sys


QUALIFIED_ONT_ROOT = "results/qualified_ont_5x"
QUALIFIED_ONT_FIVEFOLD = QUALIFIED_ONT_ROOT + "/{donor}/fivefold"
QUALIFIED_ONT_RECEIPT = QUALIFIED_ONT_ROOT + "/preparation-results.json"


def ont_fivefold(panel, donor):
    if donor in panel["existing_5x"]:
        return f"{QUALIFIED_ONT_ROOT}/reused/{donor}/fivefold"
    return QUALIFIED_ONT_FIVEFOLD.format(donor=donor)

def stream_fastq(paths, out):
    """Preserve read names, bases and qualities; carry the specific source file into SAM's ZS tag."""
    for name in paths:
        source = Path(name).name.encode("ascii")
        with gzip.open(name, "rb") as handle:
            for headline in handle:
                read_name = headline.split(None, 1)[0]
                bases, plus, qualities = handle.readline(), handle.readline(), handle.readline()
                if not read_name.startswith(b"@") or not plus.startswith(b"+") or len(bases.rstrip()) != len(qualities.rstrip()):
                    raise ValueError(f"Malformed FASTQ in {name}")
                out.write(read_name + b" ZS:Z:" + source + b"\n")
                out.write(bases)
                out.write(plus)
                out.write(qualities)


def measure_reference(cram, reference, inputs):
    """Count each selected primary record once, keeping provider and source-file identity."""
    expected = {row["provider_protocol"]: row for row in inputs}
    files = {protocol: {Path(p).name for p in row["read_paths"]} for protocol, row in expected.items()}
    counts = {protocol: Counter() for protocol in expected}
    argv = ["samtools", "view", "-T", str(reference), "-F", "2304", str(cram)]
    with subprocess.Popen(argv, stdout=subprocess.PIPE) as reader:
        for record in reader.stdout:
            tags = {v[:2]: v[5:] for v in record.rstrip().split(b"\t")[11:] if v.startswith((b"RG:Z:", b"ZS:Z:"))}
            protocol = tags[b"RG"].decode("ascii")
            filename = tags[b"ZS"].decode("ascii")
            if protocol not in files or filename not in files[protocol]:
                raise ValueError(f"Read identifies a file outside its admitted acquisition: {protocol} {filename}")
            counts[protocol][filename] += 1
        rc = reader.wait()
        if rc:
            raise subprocess.CalledProcessError(rc, argv)
    return [{"provider_protocol": protocol, "bloom_run_euid": expected[protocol]["bloom_run_euid"],
             "carrier": expected[protocol]["carrier_identifier"], "carrier_type": expected[protocol]["carrier_type"],
             "runtime_hours": expected[protocol]["runtime_hours"], "barcode": expected[protocol]["barcode"],
             "total_fastq_count": len(files[protocol]), "selected_fastq_count": len(selected),
             "selected_pass_filter_reads": sum(selected.values()), "reads_by_original_file": dict(sorted(selected.items()))}
            for protocol, selected in sorted(counts.items())]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="operation", required=True)
    stream = sub.add_parser("stream")
    stream.add_argument("paths", nargs="+")
    fraction = sub.add_parser("fraction")
    fraction.add_argument("parent_measurement", type=Path)
    fraction.add_argument("target_depth", type=float)
    count = sub.add_parser("counts")
    count.add_argument("cram", type=Path)
    count.add_argument("reference", type=Path)
    count.add_argument("input_families", type=Path)
    count.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.operation == "stream":
        stream_fastq(args.paths, sys.stdout.buffer)
    elif args.operation == "fraction":
        depth = float(json.loads(args.parent_measurement.read_text())["WgsCoverageMean"])
        if depth < args.target_depth:
            raise ValueError(f"Only {depth}× was measured in the approved source alignments")
        print(args.target_depth / depth)
    else:
        rows = json.loads(args.input_families.read_text())
        result = measure_reference(args.cram, args.reference, rows)
        args.output.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
