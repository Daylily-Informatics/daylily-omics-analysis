# DayOA controller commands

Use `dy-r --version` to report the installed package version. Follow the [controller guide](controller_analysis_units_inputs.md) for activation and run inputs. Use `day-monitor --help` to inspect the workflow status and log options.

The wrapper introduces a randomized 0--5 second launch delay. Keep the [concurrent controller safeguard](dyr_concurrent_safeguard.md) enabled. The explicit `--skip-concurrent-safeguard` option bypasses admission checks and can put multiple controllers in conflict.
