"""Versioned region selection and frozen, per-AU scientific asset bindings.

This module reads declared definitions and BED coordinates, never inventories or
checksums truth VCFs. Native callers own input parsing and execution results.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import gzip
import json
from pathlib import Path
from typing import Mapping

SCHEMA = 'dayoa.concordance/1'
FROZEN_SCHEMA = 'dayoa.concordance.bindings/1'
SV_DEFAULTS = ('hg38', 'clinvar_genes')
IDENTITY_FIELDS = ('controller', 'analysis_unit', 'query', 'aligner', 'deduper',
                   'caller', 'variant_domain', 'roi', 'reference_build',
                   'truth_release', 'truth_sample', 'profile')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def namespace(identity):
    missing = [key for key in IDENTITY_FIELDS if not isinstance(identity.get(key), str) or not identity[key]]
    if missing:
        raise ValueError(f'Assessment identity requires {missing}')
    dimensions = {key: identity[key] for key in IDENTITY_FIELDS}
    # This is an identity digest, not an asset checksum or success probe. Keep
    # the complete dimensions in every receipt; never use a digest to select rows.
    return 'assessment-v1-' + hashlib.sha256(canonical(dimensions).encode()).hexdigest()


def _mapping(value, label):
    if not isinstance(value, dict):
        raise ValueError(f'{label} must be a mapping')
    return value


def _selection(settings, label):
    if 'include_rois' in settings:
        values = settings['include_rois']
        if not isinstance(values, list) or not values or any(not isinstance(v, str) or not v for v in values):
            raise ValueError(f'{label}.include_rois must be a nonempty list of exact strings')
        if settings.get('select_all_rois') is True:
            raise ValueError(f'{label}: include_rois and select_all_rois=true conflict')
    if 'select_all_rois' in settings and type(settings['select_all_rois']) is not bool:
        raise ValueError(f'{label}.select_all_rois must be boolean')


def effective_settings(section, sample, analysis_unit, domain):
    result = {}
    layers = [section, section.get('samples', {}).get(sample, {}),
              section.get('analysis_units', {}).get(analysis_unit, {})]
    for scope in layers:
        layer = _mapping(scope, 'concordance override').get(domain, {})
        _mapping(layer, domain)
        _selection(layer, domain)
        # Selection is atomic: it replaces, rather than extends, inheritance.
        if 'include_rois' in layer or layer.get('select_all_rois') is True:
            result.pop('include_rois', None)
            result.pop('select_all_rois', None)
        result.update(deepcopy(layer))
    _selection(result, f'{analysis_unit}.{domain}')
    return result


def definitions(source, clone_root):
    source = _mapping(source, 'region source')
    mode = source.get('mode')
    if mode == 'explicit':
        if ('regions' in source) == ('definitions_file' in source):
            raise ValueError('Explicit source requires exactly one of regions or definitions_file')
        entries = _mapping(json.loads((Path(clone_root) / source['definitions_file']).read_text())['regions'] if 'definitions_file' in source else source.get('regions'), 'source.regions')
    elif mode == 'directory':
        root = Path(clone_root) / source['root']
        entries = {}
        # Only immediate JSON definitions or immediate directories with the
        # declared definition filename are eligible. Never infer a truth release.
        filename = source.get('definition_file', 'region.json')
        if Path(filename).name != filename:
            raise ValueError('definition_file must be a single filename')
        for child in sorted(root.iterdir()):
            definition = child / filename if child.is_dir() else child
            if child.is_dir() and not definition.is_file():
                continue
            if not child.is_dir() and child.suffix != '.json':
                continue
            record = json.loads(definition.read_text())
            if record.get('schema') != 'dayoa.concordance.region/1':
                continue
            name = record['roi']
            if name in entries:
                raise ValueError(f'Duplicate ROI definition {name!r} under {root}')
            entries[name] = {**record, 'definition_source': str(definition)}
    else:
        raise ValueError('region source.mode must be directory or explicit')
    if any(not isinstance(name, str) or not name for name in entries):
        raise ValueError('Region names must be nonempty exact strings')
    return entries


def _path(value, label):
    # Asset metadata can carry the owning URI/receipt in addition to the path.
    path = value.get('path') if isinstance(value, dict) else value
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise ValueError(f'{label} requires an absolute asset path')
    return path


def read_bed(path):
    intervals = {}
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rt") as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip() or line.startswith(('#', 'track ', 'browser ')):
                continue
            fields = line.split()
            if len(fields) < 3:
                raise ValueError(f'{path}:{number}: BED requires three columns')
            chrom, start, end = fields[0], int(fields[1]), int(fields[2])
            if not 0 <= start < end:
                raise ValueError(f'{path}:{number}: invalid zero-based half-open interval')
            intervals.setdefault(chrom, []).append((start, end))
    merged = {}
    for chrom, spans in intervals.items():
        result = []
        for start, end in sorted(spans):
            if result and start <= result[-1][1]:
                result[-1] = (result[-1][0], max(result[-1][1], end))
            else:
                result.append((start, end))
        merged[chrom] = result
    return merged


def intersect_intervals(left, right):
    result = []
    for chrom in sorted(set(left) & set(right)):
        a, b = left[chrom], right[chrom]
        i = j = 0
        while i < len(a) and j < len(b):
            start, end = max(a[i][0], b[j][0]), min(a[i][1], b[j][1])
            if start < end:
                result.append((chrom, start, end))
            if a[i][1] <= b[j][1]:
                i += 1
            else:
                j += 1
    return result


def intersect_beds(requested, truth_domain, output):
    rows = intersect_intervals(read_bed(requested), read_bed(truth_domain))
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    with Path(output).open('x') as handle:
        for row in rows:
            handle.write('\t'.join(map(str, row)) + '\n')
    return {'intervals': len(rows), 'bases': sum(end-start for _, start, end in rows),
            'status': 'READY' if rows else 'EMPTY_DOMAIN'}


def resolve_domain(settings, domain, *, analysis_unit, output_dir, clone_root, prepare_intervals=True):
    if not settings or settings.get('enabled') is False:
        return {'status': 'NOT_CONFIGURED', 'settings': settings, 'regions': {}}
    if settings.get('enabled') is not True:
        raise ValueError(f'{analysis_unit}.{domain}: enabled must be explicit')
    available = {name: record for name, record in definitions(settings.get('source'), clone_root).items() if domain in record.get('domains', ['snv', 'sv'])}
    selected = (sorted(set(settings['include_rois'])) if 'include_rois' in settings else
                sorted(available) if domain == 'snv' or settings.get('select_all_rois') is True else list(SV_DEFAULTS))
    if not selected:
        raise ValueError(f'{analysis_unit}.{domain}: enabled control has no eligible regions')
    regions = {}
    for roi in sorted(selected):
        label = f'{analysis_unit}.{domain}.{roi}'
        if roi not in available:
            raise ValueError(f'{label}: requested region is missing')
        definition = deepcopy(_mapping(available[roi], label))
        reference = definition.get('reference_build')
        if not isinstance(reference, str) or not reference:
            raise ValueError(f'{label}: reference_build is missing')
        truth = _mapping(settings.get('truth') if domain == 'sv' else definition.get('truth'), label+'.truth')
        for field in ('release', 'sample', 'reference_build'):
            if not isinstance(truth.get(field), str) or not truth[field]:
                raise ValueError(f'{label}: truth.{field} is missing')
        if truth['reference_build'] != reference:
            raise ValueError(f'{label}: truth/region reference build mismatch')
        vcf, tbi = (_path(truth.get(k), label+'.truth.'+k) for k in ('vcf', 'tbi'))
        requested_bed = _path(definition.get('bed'), label+'.bed')
        binding = {'roi': roi, 'reference_build': reference, 'truth_release': truth['release'],
                   'truth_sample': truth['sample'], 'truth_vcf': vcf, 'truth_tbi': tbi,
                   'requested_bed': requested_bed, 'definition': definition,
                   'truth': deepcopy(truth), 'variant_domain': domain, 'status': 'READY'}
        token = 'region-v1-' + hashlib.sha256(canonical(binding).encode()).hexdigest()
        if domain == 'sv':
            domain_bed = _path(truth.get('benchmark_bed'), label+'.truth.benchmark_bed')
            effective = Path(output_dir) / token / 'effective.bed'
            if prepare_intervals:
                rows = intersect_intervals(read_bed(requested_bed), read_bed(domain_bed))
                binding.update(intervals=len(rows), bases=sum(end-start for _,start,end in rows),
                               status='READY' if rows else 'EMPTY_DOMAIN', _prepared_intervals=rows)
            else:
                binding['status'] = 'PLANNED'
            binding.update(truth_bed=str(effective), truth_domain_bed=domain_bed)
        else:
            binding['truth_bed'] = requested_bed
        binding['region_token'] = token
        regions[token] = binding
    return {'status': 'CONFIGURED', 'settings': settings, 'selected_rois': sorted(selected), 'regions': regions}


def reject_legacy(config):
    legacy = [key for key in ('giab_concordance',) if key in config]
    if config.get('dragen_postprocess', {}).get('benchmark', {}).get('truthsets') is not None:
        legacy.append('dragen_postprocess.benchmark.truthsets')
    if config.get('truvari_sv_benchmark', {}).get('truthsets') is not None:
        legacy.append('truvari_sv_benchmark.truthsets')
    if legacy:
        raise ValueError('Legacy concordance settings require explicit migration: '+', '.join(legacy))


def freeze(config, sample_rows, clone_root, *, create, _plan_only=False):
    reject_legacy(config)
    section = config.get('concordance')
    def legacy_control(row):
        value = str(row.get('CONCORDANCE_CONTROL_PATH', '')).strip()
        return value and value.lower() not in ('na', 'n/a', 'none', 'nan', 'null')
    if section is None and any(legacy_control(row) for row in sample_rows):
        raise ValueError('CONCORDANCE_CONTROL_PATH requires explicit migration to the versioned concordance interface')
    if section is None:
        return {'schema': FROZEN_SCHEMA, 'analysis_units': {}}
    _mapping(section, 'concordance')
    if section.get('schema') != SCHEMA:
        raise ValueError(f'concordance.schema must be {SCHEMA}')
    units = {str(row['sample']): str(row['SAMPLEID']) for row in sample_rows}
    unknown = set(section.get('analysis_units', {})) - set(units)
    if unknown:
        raise ValueError(f'Unknown concordance analysis units: {sorted(unknown)}')
    root = Path(clone_root).resolve()
    target = (root / section['frozen_bindings']).resolve()
    if not target.is_relative_to(root):
        raise ValueError('Frozen concordance bindings must be inside the analysis clone')
    request = {'concordance': section, 'analysis_units': units}
    if target.exists():
        frozen = json.loads(target.read_text())
        if frozen.get('schema') != FROZEN_SCHEMA or frozen.get('requested') != request:
            raise ValueError('Concordance settings/units changed; use a fresh capsule and dry run')
        return frozen
    if not create and not _plan_only:
        raise ValueError('No frozen concordance bindings; run dayoa concordance freeze before dry execution')
    for row in sample_rows:
        if legacy_control(row) and not effective_settings(section, str(row['SAMPLEID']), str(row['sample']), 'snv'):
            raise ValueError(f"AU {row['sample']}: legacy control path requires explicit SNV region/truth definitions")
    resolved = {}
    for au, sample in sorted(units.items()):
        resolved[au] = {domain: resolve_domain(effective_settings(section, sample, au, domain), domain,
                       analysis_unit=au, output_dir=target.parent / 'regions' / au, clone_root=root,
                       prepare_intervals=not _plan_only)
                       for domain in ('snv', 'sv')}
    if _plan_only:
        return {'schema': FROZEN_SCHEMA, 'requested': request, 'analysis_units': resolved}
    for domains in resolved.values():
        for domain in domains.values():
            for region in domain['regions'].values():
                if '_prepared_intervals' in region:
                    rows = region.pop('_prepared_intervals')
                    bed = Path(region['truth_bed'])
                    bed.parent.mkdir(parents=True, exist_ok=True)
                    with bed.open('x') as handle:
                        for row in rows:
                            handle.write('\t'.join(map(str, row)) + '\n')
    frozen = {'schema': FROZEN_SCHEMA, 'requested': request, 'analysis_units': resolved}
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open('x') as handle:
        json.dump(frozen, handle, indent=2, sort_keys=True)
        handle.write('\n')
    return frozen


def plan(config, sample_rows, clone_root):
    """Declare validated region identities without reading BEDs or creating outputs.

    An existing frozen record retains the same immutable-request guard. Planned
    SV regions do not assert interval readiness; execution must depend on the
    shell-produced frozen bindings and effective BEDs.
    """
    return freeze(config, sample_rows, clone_root, create=False, _plan_only=True)


def binding(frozen, au, domain, token):
    try:
        return frozen['analysis_units'][str(au)][domain]['regions'][str(token)]
    except KeyError as exc:
        raise ValueError(f'Unconfigured concordance assessment: AU={au} domain={domain} region={token}') from exc


def migrate(config, replacement):
    """Explicit replacement: preserve the original bindings as historical data.

    The operator supplies a complete versioned interface. Truth versions and
    additional region paths cannot be recovered from a single legacy ROI.
    """
    if 'concordance' in config:
        raise ValueError('Migration refuses an existing concordance interface')
    if replacement.get('schema') != SCHEMA:
        raise ValueError(f'Replacement requires schema {SCHEMA}')
    result = deepcopy(config)
    original = {}
    if 'giab_concordance' in result:
        original['giab_concordance'] = result.pop('giab_concordance')
    sv = result.get('truvari_sv_benchmark', {})
    if 'truthsets' in sv:
        original['truvari_sv_benchmark.truthsets'] = sv.pop('truthsets')
    benchmark = result.get('dragen_postprocess', {}).get('benchmark', {})
    if 'truthsets' in benchmark:
        original['dragen_postprocess.benchmark.truthsets'] = benchmark.pop('truthsets')
    result['concordance'] = deepcopy(replacement)
    result['concordance_migration'] = {'schema': 'dayoa.concordance.migration/1',
                                     'legacy_settings': original,
                                     'runtime_compatibility': False}
    return result


def domain_regions(frozen, au, domain):
    return frozen['analysis_units'].get(str(au), {}).get(domain, {}).get('regions', {})


def assessment_identity(region, *, controller, analysis_unit, query, aligner, deduper, caller, profile):
    dimensions = {key: region[key] for key in ('variant_domain', 'roi', 'reference_build', 'truth_release', 'truth_sample')}
    dimensions.update(controller=controller, analysis_unit=analysis_unit, query=query,
                      aligner=aligner, deduper=deduper, caller=caller, profile=profile)
    return {'schema': 'dayoa.concordance.assessment/1', 'assessment_id': namespace(dimensions),
            **dimensions, 'region_binding': region}


def report_dimensions(assessment):
    return {'AssessmentID': assessment['assessment_id'],
            'AssessmentSchema': assessment['schema'], 'Controller': assessment['controller'],
            'AnalysisUnitUID': assessment['analysis_unit'], 'Aligner': assessment['aligner'],
            'Deduper': assessment['deduper'], 'Caller': assessment['caller'],
            'VariantDomain': assessment['variant_domain'], 'ROI': assessment['roi'],
            'ReferenceBuild': assessment['reference_build'], 'TruthRelease': assessment['truth_release'],
            'TruthSample': assessment['truth_sample'], 'AssessmentProfile': assessment['profile'],
            'Query': assessment['query'], 'AssessmentIdentityJSON': canonical(assessment)}


def report_assessment_id(identity_json, *, analysis_unit_uid):
    """Read the explicit assessment identity carried by an AU report row."""
    if not identity_json:
        return ''
    identity = json.loads(identity_json)
    if not isinstance(identity, dict) or identity.get('schema') != 'dayoa.concordance.assessment/1':
        raise ValueError('Report assessment requires dayoa.concordance.assessment/1')
    if identity.get('analysis_unit') != analysis_unit_uid:
        raise ValueError('Report assessment differs from its declared AnalysisUnitUID')
    if any(not isinstance(identity.get(key), str) or not identity[key] for key in IDENTITY_FIELDS):
        raise ValueError('Report assessment omits its scientific identity dimensions')
    value = identity.get('assessment_id', '')
    if not isinstance(value, str):
        raise ValueError('Report assessment ID must be a string')
    digest = value.removeprefix('assessment-v1-')
    if not value.startswith('assessment-v1-') or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
        raise ValueError('Report assessment ID must use the versioned assessment namespace')
    return value
