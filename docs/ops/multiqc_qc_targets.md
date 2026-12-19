# Run QC and final MultiQC

A controller explicitly enables Ultima run QC by selecting a parser-backed run-QC target. Routine final MultiQC reads analysis results independently. See [Ultima run QC](../workflows/ultima_run_qc.md) for the report contract.

The following target names accept a `run_qc` [controller document](controller_analysis_units_inputs.md). Select the target matching the platform and the available run inputs.

| Platform | Target |
| --- | --- |
| Illumina | `produce_illumina_run_qc` |
| ONT | `produce_ont_run_qc`, `produce_ont_demux_fastq_qc`, `produce_ont_run_qc_and_demux_multiqc` |
| Ultima | `produce_ultima_run_qc`, `produce_ultima_demux_fastq_qc`, `produce_ultima_run_qc_and_demux_multiqc` |

Demultiplexing and analysis targets require their own inputs. The report configuration uses the standard MultiQC template. The presence of a report alone does not establish delivery or acceptance.

## Target Families

| Target | Scope |
|---|---|
| `produce_multiqc_input_data` | Sequence-data QC report. |
| `produce_multiqc_cram` | CRAM/alignment QC report. |
| `produce_multiqc_snv` | SNV/small-variant QC report. |
| `produce_multiqc_sv` | SV QC report. |
| `produce_multiqc_sample_qc` | Sample-level QC such as contamination and relatedness. |
| `produce_multiqc_variant_annotation` | Annotation QC when enabled. |
| `produce_multiqc_all` | Canonical all-routine-QC final report. |
| `produce_multiqc_seq_data` | Deprecated target in existing workflows. |
| `produce_multiqc_alignment` | Deprecated target in existing workflows. |
| `produce_multiqc_variants` | Deprecated target in existing workflows. |
| `produce_multiqc_final` | Deprecated target in existing workflows. |
| `produce_multiqc_final_wgs` | Deprecated target in existing workflows. |
| `produce_dayoa_evidence_manifest` | Emit the final local DayOA evidence manifest after report generation. |

## Runtime Gating

The standard profiles use the following defaults. Enable optional tools explicitly and supply the reference files they need.

```yaml
multiqc_qc:
  runtime_gate_minutes: 45
  enable_tools: []
```

The Global contamination/identity bundle includes the site_mix genotype-free contamination estimate. Its results support review. FASTV is retired from active Snakemake execution. VerifyBamID2 is also archived.

**QC gap:** A missing output may mean the tool was disabled or lacked usable input. Check the target selection and its input requirements before interpreting missing results.

## Staging Contract

All current reports use staged inputs under `reports/multiqc_inputs/<stage>/`.

```mermaid
%%{init: {"theme":"base","themeVariables":{"primaryColor":"#0f172a","primaryTextColor":"#ffffff","primaryBorderColor":"#38bdf8","lineColor":"#38bdf8","secondaryColor":"#14532d","tertiaryColor":"#7f1d1d","fontFamily":"Inter,Arial,sans-serif"}}}%%
flowchart LR
  A["native QC outputs"] --> B["custom _mqc.tsv"]
  A --> C["stage_multiqc_inputs.py"]
  B --> C
  C --> D["reports/multiqc_inputs/<stage>/"]
  C --> E["manifest.tsv"]
  D --> F["multiqc_* rules"]
```

Duplicate `(module, Sample)` pairs fail during staging. Stage-scoped identifiers preserve analysis depth.

- `<sample>.<aligner>.<deduper>.<snv_caller>`
- `<sample>.<aligner>.<deduper>.<sv_caller>`

Peddy CSVs and Somalier native files are rewritten before MultiQC. Haplocheck and read_haps native evidence is staged when the global contamination/identity bundle is enabled. MultiQC sections use `parent_id` / `parent_name` grouping to keep related evidence together.

## Optional reports

Select `produce_read_fate_river` for the Illumina read-fate summary. The GIAB structural variant benchmark exports `giab_sv_concordance_mqc.tsv` when the required comparisons are configured.

| Target | Report |
| --- | --- |
| `produce_unmapped_metagenomics_quick` | Kraken2 |
| `produce_unmapped_metagenomics_ganon2_quick` | Ganon2 |
| `produce_unmapped_metagenomics_sourmash_gather` | sourmash gather |
| `produce_metagenomics` | All three screens |

These targets require operator-supplied references. The following selection guidelines describe the intended reference set. The workflow does not provision these databases.

1. Prefer the RefSeq reference genome when available.
2. Else prefer the RefSeq representative genome.
3. Else prefer a GenBank representative assembly.
4. Keep one assembly per species by default.
5. For bacteria and archaea, optionally use GTDB representatives instead of NCBI species representatives.
6. Include all RefSeq viral genomes because viral genomes are small and underrepresented by species-level logic.
7. Include organellar genomes such as chloroplasts, mitochondria, and useful plasmids.
8. Include UniVec, PhiX, common adapters, and vector sequences as explicit process-artifact bins.
9. Include the exact human reference used upstream as a host-residue bin.
10. Freeze the manifest with assembly accession, taxid, source, assembly level, MD5/SHA256, and build date.
