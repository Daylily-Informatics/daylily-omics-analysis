"""NIST-B native comparison preparation, ported from the reconciled HG002 experiment.

No native callsets are edited. No preliminary size or FILTER exclusion; Truvari
owns scoring. Unknown symbolic sequence is excluded with lineage, never modeled.
"""
from __future__ import annotations
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import gzip
import json
import re
import subprocess
import time

PROFILE = "nist-b-refined-dup-to-ins-tv540"

def write_json(path, data):
    Path(path).write_text(json.dumps(data, indent=2, default=str)+'\n')

def now():
    return datetime.now(timezone.utc).isoformat()

class Receipt:
    def __init__(self, path, **metadata):
        if path.exists():
            raise RuntimeError(f'Refusing existing receipt: {path}')
        self.path = path
        self.data = dict(status='STARTED', started_utc=now(), commands=[], **metadata)
        self.save()
    def save(self):
        write_json(self.path, self.data)
    def run(self, argv, log):
        record = dict(argv=[str(a) for a in argv], started_utc=now(), log=str(log))
        self.data['commands'].append(record)
        self.save()
        start = time.monotonic()
        with log.open('wb') as stream:
            result = subprocess.run(record['argv'], stdout=stream, stderr=subprocess.STDOUT)
        record.update(returncode=result.returncode, elapsed_seconds=time.monotonic()-start, finished_utc=now())
        self.save()
        if result.returncode:
            raise RuntimeError(f'Command failed rc={result.returncode}: {log}')
    def finish(self, error=None):
        self.data.update(status='FAILED' if error else 'COMPLETE', finished_utc=now())
        if error:
            self.data['error'] = f'{type(error).__name__}: {error}'
        self.save()

def binding(path):
    return dict(path=str(path))


def _pangenome_lr_depth_header(tagged, dest):
    """Repair one known producer's comparison-copy metadata, never its calls.

    PangenomeSV 202503.04 and 202503.05 can declare AD_LR1/2 Number=A while
    emitting ref+ALT depths. Only a uniformly R-shaped field is repaired. Valid A-shaped fields
    stay A; mixed/unknown shapes fail before decomposition. No --force/drop is
    used. The rewrite copies non-header lines verbatim without a readback gate.
    """
    header = []
    with tagged.open('rb') as reader:
        for line in reader:
            if not line.startswith(b'#'):
                break
            header.append(line)
    producer_headers = [
        line for line in header if line.startswith(b'##SentieonCommandLine.PangenomeSV=<')
    ]
    version_05 = any(b'Version="sentieon-genomics-202503.05"' in line for line in producer_headers)
    producer = version_05 or any(
        b'Version="sentieon-genomics-202503.04"' in line for line in producer_headers
    )
    policy = ('pangenomesv_20250305_lr_depth_cardinality.v1' if version_05
              else 'pangenomesv_20250304_lr_depth_cardinality.v1')
    audit = dict(policy=policy,
                 source_producer_matched=producer, repairs=[],
                 record_handling='header-only rewrite; no hash or content readback')
    candidates = {}
    if producer:
        for field in ('AD_LR1', 'AD_LR2'):
            prefix = f'##FORMAT=<ID={field},Number=A,Type=Integer,'.encode()
            matches = [line for line in header if line.startswith(prefix)]
            if len(matches) > 1:
                raise ValueError(f'Duplicate native FORMAT declaration: {field}')
            if matches:
                candidates[field] = matches[0]
    if not candidates:
        return tagged, audit
    shapes = {field: Counter() for field in candidates}
    with tagged.open('rb') as reader:
        for line in reader:
            if line.startswith(b'#'):
                continue
            fields = line.decode().rstrip('\n').split('\t')
            nalt = len(fields[4].split(','))
            keys, values = fields[8].split(':'), fields[9].split(':')
            for field in candidates:
                if field not in keys:
                    continue
                index = keys.index(field)
                value = values[index] if index < len(values) else '.'
                if value == '.':
                    shapes[field]['missing'] += 1
                    continue
                count = len(value.split(','))
                shape = 'A' if count == nalt else 'R' if count == nalt + 1 else 'invalid'
                shapes[field][shape] += 1
    replacements = {}
    for field, counts in shapes.items():
        if counts['invalid']:
            raise ValueError(f'Unsupported native cardinality for FORMAT/{field}: {dict(counts)}')
        if counts['A'] and counts['R']:
            raise ValueError(f'mixed native A/R cardinality for FORMAT/{field}: {dict(counts)}')
        if counts['R']:
            old = candidates[field]
            new = old.replace(b'Number=A,', b'Number=R,', 1)
            replacements[old] = new
            audit['repairs'].append(dict(field=field, source_number='A', comparison_number='R',
                                         observed_records=dict(counts), source_header=old.decode().rstrip(),
                                         comparison_header=new.decode().rstrip()))
    if not replacements:
        return tagged, audit
    corrected = dest / 'source-tagged.header-corrected.vcf'
    with tagged.open('rb') as reader, corrected.open('xb') as writer:
        for line in reader:
            writer.write(replacements.get(line, line))
    return corrected, audit


def prepare(q, dest, reference):
    import pysam
    dest.mkdir()
    receipt = Receipt(dest/'receipt.json', source=q, policy='native-comparison-preparation.v1')
    source = Path(q['vcf']['path'])
    source_index = Path(q['index']['path'])
    original = {}
    counts = Counter()
    exclusions = dest/'exclusions.jsonl'
    try:
        receipt.data['source_bindings'] = [binding(source), binding(source_index)]
        receipt.data['input_handling'] = 'read-only source; writes use the new preparation directory; no hash/readback gate'
        receipt.save()
        tagged = dest/'source-tagged.vcf'
        with gzip.open(source, 'rt') as reader, tagged.open('w') as writer, exclusions.open('w') as reject:
            for line in reader:
                if line.startswith('#CHROM'):
                    writer.write('##INFO=<ID=NIST_SRC,Number=1,Type=Integer,Description="One-based original native record ordinal">\n')
                if line.startswith('#'):
                    writer.write(line)
                    continue
                counts['source_records'] += 1
                ordinal = counts['source_records']
                fields = line.rstrip('\n').split('\t')
                original[ordinal] = line.rstrip('\n')
                try:
                    assert len(fields) == 10
                    assert int(fields[1]) > 0
                    assert fields[3] and all(fields[4].split(','))
                    assert 'NIST_SRC=' not in fields[7]
                except (ValueError, AssertionError):
                    reject.write(json.dumps(dict(source_ordinal=ordinal, reason='malformed_native_fields', raw_record=original[ordinal]))+'\n')
                    counts['malformed_source_records'] += 1
                    continue
                counts['source_alt_alleles'] += len(fields[4].split(','))
                fields[7] = ('' if fields[7] == '.' else fields[7]+';') + f'NIST_SRC={ordinal}'
                writer.write('\t'.join(fields)+'\n')
        tagged, cardinality = _pangenome_lr_depth_header(tagged, dest)
        receipt.data['pre_split_header_cardinality'] = cardinality
        receipt.save()
        split = dest/'split.vcf.gz'
        receipt.run(['bcftools','norm','--no-version','-m','-any','--multi-overlaps','0',
                     '--old-rec-tag','NIST_ORIG','-Oz','-o',split,tagged], dest/'split.log')
        counts_by_reason = Counter()
        with pysam.VariantFile(str(split)) as reader, pysam.FastaFile(str(reference)) as fa, \
             exclusions.open('a') as reject, (dest/'allele-ledger.jsonl').open('w') as audit, \
             pysam.VariantFile(str(dest/'prepared.unsorted.vcf.gz'),'wz',header=reader.header) as writer, \
             pysam.VariantFile(str(dest/'excluded.split.vcf.gz'),'wz',header=reader.header) as excluded_vcf:
            for rec in reader:
                counts['split_alleles'] += 1
                ordinal = rec.info['NIST_SRC']
                raw = original[ordinal]
                entry = dict(source_ordinal=ordinal, source_id=raw.split('\t')[2],
                             split_identity=rec.info.get('NIST_ORIG'), chrom=rec.chrom, pos=rec.pos,
                             original_gt=raw.split('\t')[9].split(':')[raw.split('\t')[8].split(':').index('GT')] if 'GT' in raw.split('\t')[8].split(':') else None,
                             projected_gt=rec.samples[q['sample']].get('GT'),
                             projected_phased=rec.samples[q['sample']].phased,
                             filter=list(rec.filter), split_record=str(rec).rstrip())
                reason = None
                transform = 'literal_unchanged'
                try:
                    if len(rec.alts or ()) != 1:
                        raise ValueError('not_biallelic_after_split')
                    gt = rec.samples[q['sample']].get('GT')
                    if gt is None or any(v not in (None,0,1) for v in gt):
                        raise ValueError('missing_or_invalid_GT')
                    alt = rec.alts[0]
                    if rec.chrom not in fa.references:
                        raise ValueError('contig_absent_from_reference')
                    if alt == '<DEL>':
                        if not rec.start < rec.stop <= fa.get_reference_length(rec.chrom):
                            raise ValueError('invalid_symbolic_deletion_coordinates')
                        seq = fa.fetch(rec.chrom,rec.start,rec.stop).upper()
                        if len(seq) <= 1 or re.search('[^ACGT]',seq):
                            raise ValueError('unresolvable_deletion_reference_sequence')
                        if rec.ref.upper() not in ('N',seq[0]):
                            raise ValueError('symbolic_deletion_anchor_mismatch')
                        svlen = rec.info.get('SVLEN')
                        if isinstance(svlen,tuple):
                            svlen = svlen[0] if len(svlen)==1 else None
                        if svlen is not None and abs(int(svlen)) != len(seq)-1:
                            raise ValueError('deletion_END_SVLEN_disagree')
                        rec.alleles = (seq,seq[0])
                        transform = 'symbolic_DEL_reference_POS_through_END'
                    elif alt == '<INS>':
                        # Only a field explicitly naming inserted sequence is admitted.
                        seq = rec.info.get('SVINSSEQ')
                        if isinstance(seq,tuple):
                            seq = seq[0] if len(seq)==1 else None
                        if not isinstance(seq,str) or not seq or re.search('[^ACGT]',seq.upper()):
                            raise ValueError('symbolic_INS_without_unambiguous_SVINSSEQ')
                        anchor = fa.fetch(rec.chrom,rec.start,rec.start+1).upper()
                        if rec.ref.upper() not in ('N',anchor) or anchor not in 'ACGT':
                            raise ValueError('symbolic_insertion_anchor_mismatch')
                        svlen = rec.info.get('SVLEN')
                        if isinstance(svlen,tuple):
                            svlen = svlen[0] if len(svlen)==1 else None
                        if svlen is not None and abs(int(svlen)) != len(seq):
                            raise ValueError('insertion_sequence_SVLEN_disagree')
                        rec.alleles = (anchor,anchor+seq.upper())
                        transform = 'symbolic_INS_caller_SVINSSEQ'
                    elif '[' in alt or ']' in alt or alt == '<BND>':
                        raise ValueError('unsupported_BND_or_multicontig_assessment')
                    elif not re.fullmatch('[ACGTacgt]+',alt) or not re.fullmatch('[ACGTacgt]+',rec.ref):
                        raise ValueError('unsupported_symbolic_breakend_star_or_ambiguous_allele')
                    elif fa.fetch(rec.chrom,rec.start,rec.start+len(rec.ref)).upper() != rec.ref.upper():
                        raise ValueError('literal_REF_reference_mismatch')
                except ValueError as error:
                    reason = str(error)
                if reason:
                    entry.update(status='EXCLUDED',reason=reason,raw_record=raw)
                    reject.write(json.dumps(entry)+'\n')
                    # Preserve the untouched split record, even if a later check fails.
                    excluded_vcf.write(rec)
                    counts['excluded_alleles'] += 1
                    counts_by_reason[reason] += 1
                    if entry['filter'] in ([],['PASS']) and 1 in (entry['projected_gt'] or ()):
                        counts['excluded_pass_nonreference_alleles'] += 1
                else:
                    writer.write(rec)
                    entry.update(status='PREPARED',transformation=transform)
                    counts['prepared_alleles'] += 1
                    counts[transform] += 1
                audit.write(json.dumps(entry)+'\n')
        assert counts['split_alleles'] == counts['source_alt_alleles']
        assert counts['split_alleles'] == counts['prepared_alleles'] + counts['excluded_alleles']
        prepared = dest/'prepared.vcf.gz'
        receipt.run(['bcftools','sort','-Oz','-o',prepared,dest/'prepared.unsorted.vcf.gz'],dest/'sort.log')
        # Approved cardinality-only correction: keep every variant record unchanged.
        header = subprocess.check_output(['bcftools', 'view', '-h', str(prepared)], text=True)
        corrected = header
        changes = []
        for field in ('NIST_ORIG', 'CALLERS'):
            before = f'##INFO=<ID={field},Number=1,Type=String,'
            after = f'##INFO=<ID={field},Number=.,Type=String,'
            if before in corrected:
                corrected = corrected.replace(before, after, 1)
                changes.append(field)
        if changes:
            header_path = dest/'comparison.header.txt'
            header_path.write_text(corrected)
            corrected_vcf = dest/'prepared.header-corrected.vcf.gz'
            receipt.run(['bcftools','reheader','--header',header_path,'--output',corrected_vcf,prepared],dest/'reheader.log')
            prepared = corrected_vcf
        receipt.data['header_cardinality_fields'] = changes
        receipt.run(['bcftools','index','-t',prepared],dest/'index.log')
        receipt.data.update(counts=dict(counts),exclusion_reasons=dict(counts_by_reason),
                            prepared=binding(prepared), prepared_index=binding(Path(str(prepared)+'.tbi')),
                            genotype_projection='bcftools norm -m -any --multi-overlaps 0; nonselected ALT maps to 0; original GT and allele index retained',
                            evaluation_scope='benchmark-compatible subset' if counts['excluded_alleles'] or counts['malformed_source_records'] else 'all native alleles')
        receipt.finish()
        return prepared
    except BaseException as e:
        receipt.data['counts'] = dict(counts)
        receipt.finish(e)
        raise

