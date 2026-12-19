"""Native benchmark dispatch with explicit empty-domain reporting."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import subprocess
import sys


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--assessment-json', required=True)
    parser.add_argument('--output-root', required=True)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args=parser.parse_args()
    assessment=json.loads(args.assessment_json)
    command=args.command[1:] if args.command[:1]==['--'] else args.command
    root=Path(args.output_root)
    if assessment['region_binding']['status']=='EMPTY_DOMAIN':
        root.mkdir(parents=True,exist_ok=False)
        summary={'status':'EMPTY_DOMAIN','precision':None,'recall':None,'f1':None,
                 'TP-base':None,'TP-comp':None,'FP':None,'FN':None,'base cnt':None,'comp cnt':None,
                 'reason':'Requested BED intersected with declared truth domain is empty; no evaluation attempted'}
        (root/'summary.json').write_text(json.dumps(summary,indent=2)+'\n')
        status='EMPTY_DOMAIN'
    else:
        if not command: raise ValueError('An explicit native benchmark command is required')
        if command[:2]==['truvari','bench'] and '--refine' in command:
            command=[sys.executable,'-m','daylily_omics_analysis.truvari_dedup_refine',*command[2:]]
        subprocess.run(command,check=True)
        status='SUCCESS'
    (root/'assessment.json').write_text(json.dumps({'assessment':assessment,'status':status,
        'command':command if status=='SUCCESS' else [],'source_return_code':0 if status=='SUCCESS' else None},indent=2)+'\n')
    return 0

if __name__=='__main__':
    raise SystemExit(main())
