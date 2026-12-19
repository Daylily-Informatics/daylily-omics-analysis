"""DayOA operator command line interface."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
from typing import Sequence


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dayoa")
    commands = parser.add_subparsers(dest="command", required=True)
    inputs = commands.add_parser("inputs", help="inspect the canonical analysis inputs JSON")
    input_commands = inputs.add_subparsers(dest="inputs_command", required=True)
    validate = input_commands.add_parser("validate", help="validate one offline analysis inputs JSON")
    validate.add_argument("--inputs-json", required=True)
    validate.add_argument("--receipt")
    freeze = input_commands.add_parser("freeze", help="materialize selected profile/tool defaults into the canonical JSON before the first dry run")
    freeze.add_argument("--inputs-json", required=True)
    freeze.add_argument("--profile", required=True)
    freeze.add_argument("--biome", required=True)
    freeze.add_argument("--source-version", required=True)
    freeze.add_argument("--source-commit", required=True)
    freeze.add_argument("--genome-build", required=True)
    destination = freeze.add_mutually_exclusive_group(required=True)
    destination.add_argument("--in-place", action="store_true")
    destination.add_argument("--output")
    dragen = commands.add_parser("dragen", help="construct explicit native DRAGEN runtime settings")
    dc = dragen.add_subparsers(dest="dragen_command", required=True)
    runtime = dc.add_parser("build-runtime", help="bind a native runtime template inside a new inputs JSON")
    runtime.add_argument("--inputs-json", required=True)
    runtime.add_argument("--analysis-root", required=True)
    runtime.add_argument("--template", required=True)
    runtime.add_argument("--output", required=True)
    concordance = commands.add_parser("concordance", help="freeze declared concordance regions")
    cc = concordance.add_subparsers(dest="concordance_command", required=True)
    freeze = cc.add_parser("freeze", help="resolve regions declared in controller_analysis_units_inputs.json before dry execution")
    freeze.add_argument("--inputs-json", required=True)
    freeze.add_argument("--clone-root", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    from daylily_omics_analysis.analysis_inputs import load_analysis_inputs, validation_receipt
    args = build_parser().parse_args(argv)
    if args.command == "inputs" and args.inputs_command == "freeze":
        from daylily_omics_analysis.analysis_inputs import freeze_analysis_inputs
        result = freeze_analysis_inputs(
            args.inputs_json, profile=args.profile, biome=args.biome,
            source_version=args.source_version, source_commit=args.source_commit,
            genome_build=args.genome_build, in_place=args.in_place, output=args.output,
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    if args.command == "inputs":
        receipt = validation_receipt(load_analysis_inputs(args.inputs_json))
        if args.receipt:
            from daylily_omics_analysis.manifest_contract import _atomic_json
            _atomic_json(Path(args.receipt).resolve(), receipt)
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 0
    if args.command == "concordance":
        from daylily_omics_analysis import concordance_regions
        inputs = load_analysis_inputs(args.inputs_json)
        result = concordance_regions.freeze(inputs.settings, inputs.records["samples"], args.clone_root, create=True)
        print(json.dumps({"schema": result["schema"], "analysis_units": list(result["analysis_units"])}))
        return 0
    if args.command == "dragen":
        from daylily_omics_analysis.dragen_runtime import materialize_native_runtime
        result = materialize_native_runtime(
            inputs_json=args.inputs_json, analysis_root=args.analysis_root,
            template_path=args.template, output=args.output,
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    raise AssertionError(f"unhandled command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
