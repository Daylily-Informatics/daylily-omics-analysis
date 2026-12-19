# Run QC and final MultiQC

A controller explicitly enables Ultima run QC by selecting a parser-backed run-QC target. Routine final MultiQC reads analysis results independently. See [Ultima run QC](../workflows/ultima_run_qc.md) for the report contract.

The following target names accept a `run_qc` [controller document](controller_analysis_units_inputs.md). Select the target matching the platform and the available run inputs.

| Platform | Target |
| --- | --- |
| Illumina | `produce_illumina_run_qc` |
| ONT | `produce_ont_run_qc`, `produce_ont_demux_fastq_qc`, `produce_ont_run_qc_and_demux_multiqc` |
| Ultima | `produce_ultima_run_qc`, `produce_ultima_demux_fastq_qc`, `produce_ultima_run_qc_and_demux_multiqc` |

Demultiplexing and analysis targets require their own inputs. The report configuration uses the standard MultiQC template. The presence of a report alone does not establish delivery or acceptance.
