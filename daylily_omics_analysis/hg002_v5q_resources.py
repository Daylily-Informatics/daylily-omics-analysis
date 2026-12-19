"""Seed HG002 small-variant siblings from explicit, retained source assets.

This is resource derivation, not concordance execution or scientific acceptance.
All evaluated BEDs are intersections with the paired v5.0q smvar benchmark.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil

from .concordance_regions import read_bed, intersect_intervals


def seed(*, vcf, tbi, benchmark_bed, hg38_bed, clinvar_bed, cmrg_bed,
         output_root, source_uris, definitions):
    root = Path(output_root)
    # A new resource generation must not overwrite an existing generation.
    root.mkdir(parents=True, exist_ok=False)
    domain = read_bed(benchmark_bed)
    footprints = {'hg38': hg38_bed, 'clinvar_genes': clinvar_bed,
                  'v5q': benchmark_bed, 'v5q-cmrg': cmrg_bed}
    provenance = {
        'schema': 'dayoa.hg002.smvar.resources/1',
        'truth_release': 'v5.0q', 'truth_sample': 'HG002',
        'reference_build': 'GRCh38',
        'vcf': str(vcf), 'tbi': str(tbi),
        'benchmark_bed': str(benchmark_bed),
        'source_uris': source_uris,
        'operation': 'merge each source BED, then intersect with merged v5.0q smvar benchmark; zero-based half-open',
        'regions': {},
    }
    for roi, source in footprints.items():
        directory = root / roi
        directory.mkdir()
        with (directory / 'region.json').open('x') as handle:
            json.dump(definitions['regions'][roi], handle, indent=2)
            handle.write('\n')
        shutil.copyfile(vcf, directory / 'HG002.vcf.gz')
        shutil.copyfile(tbi, directory / 'HG002.vcf.gz.tbi')
        rows = intersect_intervals(read_bed(source), domain)
        with (directory / 'HG002.bed').open('x') as handle:
            for row in rows:
                handle.write('\t'.join(map(str, row)) + '\n')
        provenance['regions'][roi] = {
            'label': 'v5.0q, CMRG gene footprint' if roi == 'v5q-cmrg' else roi,
            'source_bed': str(source),
            'effective_bed': str(directory / 'HG002.bed'),
            'intervals': len(rows), 'bases': sum(end-start for _, start, end in rows),
            'status': 'READY' if rows else 'EMPTY_DOMAIN',
        }
    with (root / 'RESOURCE_PROVENANCE.json').open('x') as handle:
        json.dump(provenance, handle, indent=2)
        handle.write('\n')
    return provenance


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('vcf', 'tbi', 'benchmark-bed', 'hg38-bed', 'clinvar-bed',
                 'cmrg-bed', 'output-root', 'source-uris', 'definitions'):
        parser.add_argument('--' + name, required=True, type=Path)
    args = vars(parser.parse_args())
    args['source_uris'] = json.loads(args['source_uris'].read_text())
    args['definitions'] = json.loads(args['definitions'].read_text())
    result = seed(**args)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
