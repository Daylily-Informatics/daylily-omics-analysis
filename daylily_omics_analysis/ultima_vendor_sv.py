"""Run the explicitly supplied pinned Ultima germline WDL through Cromwell.

This adapter records the controlling engine result and materializes its named
outputs. It does not checksum, revalidate transfers, or audit successful tools.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess

VENDOR_COMMIT = "c1da6529c8109aed5a9f5c7f3ae6a418d24cd604"


def validate_runtime_bindings(cfg, inputs, lineage=None):
    required = {"vendor_wdl", "vendor_inputs", "vendor_options", "backend_config",
                "cromwell_jar", "metadata", "receipt", "output_vcf", "output_tbi",
                "vendor_source_commit", "input_cram", "input_crai", "sample_id", "execution_scope"}
    if "execution_scope" not in cfg:
        raise ValueError("Explicit Ultima germline execution_scope is required")
    scope = cfg["execution_scope"]
    if scope not in {"whole_germline", "remaining_germline", "germline_format_conversion"}:
        raise ValueError("Unsupported Ultima germline execution_scope")
    if scope != "whole_germline":
        required.add("stage_lineage")
    if set(cfg) != required or cfg["vendor_source_commit"] != VENDOR_COMMIT:
        raise ValueError("Exact explicit Ultima vendor WDL runtime bindings are required")
    for key in required - {"vendor_source_commit", "sample_id", "execution_scope"}:
        if not Path(cfg[key]).is_absolute():
            raise ValueError(f"{key} must be an explicit absolute path")
    if scope == "whole_germline":
        expected = {"SVPipeline.is_somatic": False, "SVPipeline.is_paired_end": False,
                    "SVPipeline.create_md5_checksum_outputs": False,
                    "SVPipeline.input_germline_crams": [cfg["input_cram"]],
                    "SVPipeline.input_germline_crams_indexes": [cfg["input_crai"]],
                    "SVPipeline.symbolic_vcf_format": True}
        if any(inputs.get(key) != value for key, value in expected.items()):
            raise ValueError("Explicit single-end germline inputs, official converted VCF and no checksum outputs required")
        return "official vendor ConvertVcfFormat germline SV VCF; linked source retained separately"
    if scope == "remaining_germline":
        source = lineage["source_workflow_inputs"]
        if (source["is_somatic"] is not False or source["is_paired_end"] is not False
                or source["create_md5_checksum_outputs"] is not False
                or source["input_germline_crams"] != [cfg["input_cram"]]
                or source["input_germline_crams_indexes"] != [cfg["input_crai"]]):
            raise ValueError("Remaining-stage lineage must bind the original single-end germline condition")
    else:
        source = lineage["source_caller_receipt"]
        if (lineage["source_native_status"] != "Succeeded"
                or source["engine_result"] != "SUCCESS"
                or source["sample_id"] != cfg["sample_id"]
                or source["input_cram"] != cfg["input_cram"]
                or source["input_crai"] != cfg["input_crai"]
                or source["vendor_source_commit"] != VENDOR_COMMIT):
            raise ValueError("Conversion lineage must bind the owning successful native caller")
    if inputs != lineage["declared_stage_inputs"]:
        raise ValueError("Stage inputs must exactly use the explicit native lineage bindings")
    return "official vendor ConvertVcfFormat germline SV VCF; linked source retained separately"


def run(config_path: Path) -> int:
    cfg = json.loads(config_path.read_text())
    inputs = json.loads(Path(cfg["vendor_inputs"]).read_text())
    lineage = None if cfg["execution_scope"] == "whole_germline" else json.loads(Path(cfg["stage_lineage"]).read_text())
    canonical = validate_runtime_bindings(cfg, inputs, lineage)
    for role in ("metadata", "receipt", "output_vcf", "output_tbi"):
        Path(cfg[role]).parent.mkdir(parents=True, exist_ok=True)
    command = ["java", "-Dconfig.file=" + cfg["backend_config"], "-jar", cfg["cromwell_jar"],
               "run", cfg["vendor_wdl"], "-i", cfg["vendor_inputs"], "-o", cfg["vendor_options"],
               "-m", cfg["metadata"]]
    result = subprocess.run(command, check=False)
    receipt = {"schema_version": "dayoa.ultima_vendor_sv.execution.v1",
               "vendor_source_commit": VENDOR_COMMIT, "sample_id": cfg["sample_id"],
               "execution_scope": cfg["execution_scope"],
               "input_cram": cfg["input_cram"], "input_crai": cfg["input_crai"],
               "command": command, "engine_exit_code": result.returncode,
               "engine_result": "SUCCESS" if result.returncode == 0 else "FAILED",
               "output_materialization": "NOT_ATTEMPTED", "metadata": cfg["metadata"]}
    receipt_path = Path(cfg["receipt"])
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n")
    if result.returncode:
        return result.returncode
    try:
        outputs = json.loads(Path(cfg["metadata"]).read_text())["outputs"]
        # Consume the owning engine's documented output map, without a success audit.
        vcf_key, index_key = (("SVPipeline.converted_vcf", "SVPipeline.converted_vcf_index")
                              if cfg["execution_scope"] == "whole_germline"
                              else ("SVPipeline.output_vcf", "SVPipeline.output_vcf_index"))
        shutil.copyfile(outputs[vcf_key], cfg["output_vcf"])
        shutil.copyfile(outputs[index_key], cfg["output_tbi"])
    except Exception as error:
        receipt.update(output_materialization="FAILED", materialization_error=str(error))
        receipt_path.write_text(json.dumps(receipt, indent=2) + "\n")
        raise
    receipt.update(output_materialization="SUCCESS", output_vcf=cfg["output_vcf"],
                   output_tbi=cfg["output_tbi"], canonical_vcf=canonical)
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("--runtime-json", type=Path, required=True)
    args = parser.parse_args()
    return run(args.runtime_json)


if __name__ == "__main__":
    raise SystemExit(main())
