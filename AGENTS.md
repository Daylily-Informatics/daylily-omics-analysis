# DayOA contributor guide

Use the active analysis clone and the selected release. Keep the controller JSON under the clone’s configuration directory. Run workflows with `dy-r`. Use the [controller guide](docs/ops/controller_analysis_units_inputs.md) for profile selection and source settings.

## Headnode access

For DYEC-managed clusters, SSM is the only supported access model. Do not use direct SSH. Use the approved Session Manager connection for the cluster and keep the controller in its named terminal session.

## Log Locations for SLURM-based Workflows

- The analysis clone contains `day_cmd.log`, which records the submitted command. Use `day-monitor --workdir` with the absolute path to that clone to follow the run.
- For a scheduled job, use `scontrol show job` with its job ID. The `StdOut`, `StdErr` and `WorkDir` fields identify the streams and working directory selected by the active profile.
- Rule logs are declared in the workflow. Follow the rule’s log directive and the [results directory guide](docs/ops/results_directory_structure.md) to locate its output.

A command log records an invocation. Use the controller’s terminal status for the outcome.
