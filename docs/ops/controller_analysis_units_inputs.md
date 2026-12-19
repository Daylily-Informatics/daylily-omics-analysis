# Controller input and execution

## Which input belongs to a run?

Keep the analysis clone, settings and input together. The operator or controller supplies `config/controller_analysis_units_inputs.json` inside that clone. The [loader](../../daylily_omics_analysis/analysis_inputs.py) accepts one `dayoa.analysis_inputs.v1` document.

```mermaid
flowchart LR
    A[Input records and settings] --> C[Controller JSON]
    B[Release, profile and build] --> D[Freeze settings]
    C --> D
    D --> E[Dry run]
    E -->|Same clone and inputs| F[Authorized execution]
    E -->|Configuration changed| G[New analysis clone]
```

| Field | Meaning |
| --- | --- |
| `schema_version` and `kind` | Use `dayoa.analysis_inputs.v1` and either `analysis` or `run_qc`. |
| `runs` and `sources` | Explicit run metadata and source bindings. Preserve the full path relative to the configured storage root. |
| `specimens`, `samples`, `libraries`, `sequencing_inputs`, `analysis_units` and `analysis_unit_inputs` | Use the [manifest contract](../../daylily_omics_analysis/manifest_contract.py) for analysis records. For run QC, supply at least one run and keep all six arrays empty. |
| `settings` | Typed analysis options, including the selected `recipe_generation`. Choose a generation supported by the selected workflow. |
| `provenance` | Input provenance. Freeze records the selected source, profile, build and effective settings here. |

The [synthetic example](../../config/examples/run_qc/controller_analysis_units_inputs.json) illustrates the record layout only. For a mounted sequencing root the controller must declare `SEQUENCING_DATA_S3_URI` and `SOURCE_S3_URI`. `RUN_DIR` preserves every component under that root. A startup mount has no per-run mount identifier.

For catalog clients, pass `inputs_json` in `input_context.provided_inputs` to `render_workflow_command`. Apply its returned `settings` to the request before freeze. Its `argv` holds the wrapper arguments, including the in-clone file. A preview does not write, freeze or launch a request.

## Prepare the environment

1. Select the exact released checkout, profile and genome build. The source version must be a numeric three-part release and the source commit must be its full Git identity. Use an explicit repository URL and ref when provisioning through another controller.
2. Provide the [DayOA environment](../../config/day/day.yaml), compatible compute resources and the selected reference files. Set `DAYLILY_CLI_GLOBAL_CONFIG` to a private copy of the [configuration template](../../config/daylily_cli_global.yaml). Configure the authorized license server using `daylily.sentieon_license.mode` set to `server` and `daylily.sentieon_license.endpoint` set to the DNS host and port. The template supplies no endpoint or source URL.
3. Keep one interactive Bash login session in a named tmux session on the authorized head node. Slurm profiles require the cluster-provided `DAYOA_CLUSTER_CACHE_NAMESPACE`. Supply the budget identity and cost center selected by the controller. Choose the established budget policy for the cluster. The example uses strict checking.

```bash
cd "$DAYOA_SOURCE"
source dyoainit --cluster-budget-name "$DYEC_CLUSTER_BUDGET_NAME" --cost-center "$DYEC_COST_CENTER_NAME" --strict-cluster-budget-check
dy-a "$PROFILE" "$GENOME_BUILD"
```

## Freeze and use the same clone

For a ParallelCluster profile, the controller can explicitly freeze the active request after profile activation. The variables below come from the selected release, active profile and operator request.

```bash
python -m daylily_omics_analysis.cli inputs freeze \
  --inputs-json config/controller_analysis_units_inputs.json \
  --profile "$PROFILE" --biome AWSPC --genome-build "$GENOME_BUILD" \
  --source-version "$DAYOA_VERSION" --source-commit "$DAYOA_COMMIT" --in-place
dy-r "$TARGET" --inputs-json config/controller_analysis_units_inputs.json -p -k -j "$JOBS" -n
```

Once the dry run succeeds and live execution is authorized, repeat that exact command with only `-n` removed. Keep the same analysis identity, root, checkout, active profile, input and settings. Changed inputs, options or pins require a deliberate new analysis and a new dry run.

The input file replaces external TSV bundles, runtime YAML overrides and command-line analysis settings. Run results, reports and any separate delivery receipts have distinct meanings. A successful offline validation establishes the document structure alone.
