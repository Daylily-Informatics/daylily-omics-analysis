"""DayOA-owned intermediates shared by jobs on different Slurm nodes."""

from pathlib import Path


def shared_workdir(capsule, results):
    """Keep the full capsule and results scope under the shared non-mirrored FSx root.

    The same analysis must resolve the same files after a controller restart.
    Construct paths only. Snakemake creates each job's parents at execution.
    """
    root = Path(capsule).resolve()
    relative = (root / results).resolve().relative_to(root)
    return str(Path("/fsx/scratch/dayoa") / root.relative_to("/") / relative) + "/"


def snv_chunks(workdir, caller, intervals):
    """Return Snakemake patterns for every VCF in genomic order, including subranges."""
    def start(interval):
        left = interval.split("-", 1)[0].replace("~", ":")
        return tuple(int(part) for part in left.split(":"))

    prefix = workdir + "{sample}/align/{alnr}/{ddup}/snv/" + caller + "/vcfs/"
    return [
        prefix + interval + "/{sample}.{alnr}.{ddup}." + caller + "." + interval + ".snv.sort.vcf.gz"
        for interval in sorted(intervals, key=start)
    ]
