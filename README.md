# Daylily Omics Analysis

DayOA connects the [workflow rules](workflow/rules) to a single versioned analysis input. Operators can inspect a request offline, select a compute profile, freeze its settings and run the released workflow through `dy-r`. The [Python components](docs/portable-components.md) also expose reusable interfaces for reports, packaging and resource accounting.

## Inspect the input format

Select a local checkout of the revision you intend to use. Set `DAYOA_SOURCE` to its absolute path. The Python package requires Python 3.11 or newer and the Graphviz development libraries for PyGraphviz. Package versioning uses Git metadata.

```bash
cd "$DAYOA_SOURCE"
python -m pip install -e "$DAYOA_SOURCE"
dayoa inputs validate --inputs-json config/examples/run_qc/controller_analysis_units_inputs.json
```

The [example](config/examples/run_qc/controller_analysis_units_inputs.json) contains an invented run label and a placeholder directory. Validation reads the document. No sequencing files or cloud credentials are needed for this example.

## Run a released workflow

Follow the [controller input guide](docs/ops/controller_analysis_units_inputs.md) for profile selection, explicit source pins and the dry run. The [command reference](docs/markdown/cli_help_brief.md) lists the main entry points. [Run QC](docs/ops/multiqc_qc_targets.md) and routine final MultiQC have distinct scopes.

- The workflow requires a selected numeric release and its full commit, an active execution environment, authorized inputs, compatible reference assets and site configuration. Use DayOA `24.0.0` with [Daylily Ephemeral Cluster 26.0.0](https://github.com/Daylily-Informatics/daylily-ephemeral-cluster/tree/26.0.0). The three run reports in this pair remain unvalidated.
- The [environment](config/day/day.yaml) pins the workflow engine. Configure licensed tools through an operator-owned copy of the [site configuration template](config/daylily_cli_global.yaml).
- The [MultiQC environment](workflow/envs/multiqc_v0.2.yaml) and [run QC environment](workflow/envs/run_qc_reports_v0.1.yaml) select the public reporting release. This tree uses the standard template. Private builds, site-specific packaging, operational records and run exports are excluded.

## Source and license

[Source repository](https://github.com/Daylily-Informatics/daylily-omics-analysis) · [License](LICENSE) · [Command line guide](docs/ops/dycli.md)
