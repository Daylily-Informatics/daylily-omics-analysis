"""Project native attempt identity and exact command arguments for MultiQC."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shlex


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--status-path", type=Path, required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--workflow-argv-json", required=True)
    parser.add_argument("--dyec-catalog-key")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    status = json.loads(args.status_path.read_text())
    attempt = next(item for item in status["attempts"] if item["attempt_id"] == args.attempt_id)
    wrapper_argv = attempt["day_run"]["argv"]
    dy_r_argv = ["dy-r", *wrapper_argv[1:]]
    workflow_argv = json.loads(args.workflow_argv_json)
    context = {
        "schema_version": "dayoa.execution_context.v1",
        "command_captured_at": datetime.now(timezone.utc).isoformat(),
        "analysis": status["analysis"],
        "attempt_id": attempt["attempt_id"],
        "attempt_sequence": attempt["sequence"],
        "origin": attempt["origin"],
        "mode": attempt["mode"],
        "requested_command": attempt["requested_command"],
        "dyec_catalog_key": args.dyec_catalog_key,
        "dy_r": {"command": shlex.join(dy_r_argv), "argv": dy_r_argv},
        "wrapper": {"command": shlex.join(wrapper_argv), "argv": wrapper_argv},
        "workflow_engine": {"command": shlex.join(workflow_argv), "argv": workflow_argv},
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(context, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
