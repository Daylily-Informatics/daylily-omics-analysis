# Portable Python components

These modules are available to Python callers. The links open the source and its public interfaces. The [controller input guide](ops/controller_analysis_units_inputs.md) describes the command line and catalog. This inventory includes library routines that callers may use independently of the public workflow rules.

| Component | Responsibility |
| --- | --- |
| [analysis inputs](../daylily_omics_analysis/analysis_inputs.py) | Load the controller document and freeze a selected profile. |
| [analysis input resolver](../daylily_omics_analysis/analysis_input_resolver.py) | Resolve analysis records from the supplied inputs. |
| [manifest contract](../daylily_omics_analysis/manifest_contract.py) | Interpret typed records and their relationships. |
| [analysis artifacts](../daylily_omics_analysis/analysis_artifacts.py) | Render workflow graphs and manage analysis manifests. |
| [operator CLI](../daylily_omics_analysis/cli.py) | Dispatch input, runtime and concordance commands. |
| [analysis downsampling](../daylily_omics_analysis/analysis_downsampling.py) | Established per-analysis downsampling command fragments. |
| [bjuice packaging acceptance](../daylily_omics_analysis/bjuice_packaging_acceptance.py) | Evaluate Bjuice v1 analytical-packaging terminal receipts. |
| [bjuice quality](../daylily_omics_analysis/bjuice_quality.py) | Bjuice minimum QC decisions from native summary metrics, without data scans. |
| [blendseq truvari](../daylily_omics_analysis/blendseq_truvari.py) | Independent blend-seq matching policy on v5.0q; never edits native VCFs. |
| [budget observation](../daylily_omics_analysis/budget_observation.py) | Optional native AWS budget telemetry; never an admission decision. |
| [component pruning](../daylily_omics_analysis/component_pruning.py) | Plan and quarantine receipt- and rule-scoped recoverable components. |
| [concordance bench](../daylily_omics_analysis/concordance_bench.py) | Native benchmark dispatch with explicit empty-domain reporting. |
| [concordance regions](../daylily_omics_analysis/concordance_regions.py) | Versioned region selection and frozen, per-AU scientific asset bindings. |
| [control qc](../daylily_omics_analysis/control_qc.py) | Manifest-owned negative-control QC eligibility; never infer from names. |
| [cost context](../daylily_omics_analysis/cost_context.py) | Resolve and verify the canonical DYEC cost context for DayOA. |
| [dragen postprocess](../daylily_omics_analysis/dragen_postprocess.py) | Explicit native DRAGEN assets for caller-free downstream analysis. |
| [failed component pruning](../daylily_omics_analysis/failed_component_pruning.py) | Quarantine canonical failed HIOMR2 receipts and their failed artifacts. |
| [ganon2 component results](../daylily_omics_analysis/ganon2_component_results.py) | Aggregate receipt-authorized Ganon2 SR/LR result directories. |
| [hg002 v5q resources](../daylily_omics_analysis/hg002_v5q_resources.py) | Seed HG002 small-variant siblings from explicit, retained source assets. |
| [hiomr2 cnv copy state](../daylily_omics_analysis/hiomr2_cnv_copy_state.py) | Directional copy-state benchmarking for HG002 CNVscope calls. |
| [hiomr2 component expectations](../daylily_omics_analysis/hiomr2_component_expectations.py) | Authoritative per-AU HIOMR2 component and SegDup configuration matrix. |
| [hiomr2 component status](../daylily_omics_analysis/hiomr2_component_status.py) | Strict terminal component receipts for resilient HIOMR2 delivery. |
| [hiomr2 gvcf report statistics](../daylily_omics_analysis/hiomr2_gvcf_report_statistics.py) | Build the receipt-bound HIOMR2 gVCF statistics sidecar from indexed shards. |
| [hiomr2 jasmine gt repair](../daylily_omics_analysis/hiomr2_jasmine_gt_repair.py) | Normalize generated HIOMR2 Jasmine VCF genotypes to a biallelic contract. |
| [hiomr2 jasmine integration](../daylily_omics_analysis/hiomr2_jasmine_integration.py) | Lossless Jasmine integration for native HIOMR2 structural callsets. |
| [hiomr2 jasmine rtg](../daylily_omics_analysis/hiomr2_jasmine_rtg.py) | Diagnostic RTG vcfeval for sequence-resolved HIOMR2 Jasmine calls <=50 bp. |
| [hiomr2 nicu normalize](../daylily_omics_analysis/hiomr2_nicu_normalize.py) | Prepare one caller VCF for deterministic six-caller NICU normalization. |
| [hiomr2 observed sex](../daylily_omics_analysis/hiomr2_observed_sex.py) | Observed X/Y routing and auditable Sentieon Hybrid BED selection. |
| [hiomr2 read group contract](../daylily_omics_analysis/hiomr2_read_group_contract.py) | Final HIOMR2 read-group identity contract. |
| [hiomr2 rtg component results](../daylily_omics_analysis/hiomr2_rtg_component_results.py) | Aggregate per-ROI RTG results into one configured per-AU component. |
| [hiomr2 scratch](../daylily_omics_analysis/hiomr2_scratch.py) | Claim strict partition-selected HIOMR2 compute-local work space. |
| [hiomr2 segdup status](../daylily_omics_analysis/hiomr2_segdup_status.py) | Classify SegDup terminal outcomes without fabricating scientific artifacts. |
| [hiomr2 severus vcf repair](../daylily_omics_analysis/hiomr2_severus_vcf_repair.py) | Repair Severus 1.7 placeholder VCF anchors against an indexed reference. |
| [hiomr2 tiddit vcf repair](../daylily_omics_analysis/hiomr2_tiddit_vcf_repair.py) | Repair TIDDIT 3.9.7 placeholder VCF anchors against an indexed reference. |
| [hiomr2 truvari component status](../daylily_omics_analysis/hiomr2_truvari_component_status.py) | Translate one analytical Truvari terminal record into a delivery receipt. |
| [hiomr2 truvari query source](../daylily_omics_analysis/hiomr2_truvari_query_source.py) | Gate and publish a receipt-backed tagged TrusSV benchmark query. |
| [hiomr2 vcf sv stats](../daylily_omics_analysis/hiomr2_vcf_sv_stats.py) | Create and validate explicitly unhashed vcf-sv-stats summaries for HIOMR2. |
| [hiomrs scratch](../daylily_omics_analysis/hiomrs_scratch.py) | Claim strict compute-local NVMe scratch for one HIOMRS sample. |
| [illumina testing generation](../daylily_omics_analysis/illumina_testing_generation.py) | Finish an Illumina TESTING demultiplexing generation from the files DayOA emitted. |
| [indexed snv assessment](../daylily_omics_analysis/indexed_snv_assessment.py) | Native RTG evaluation of an existing query and already-qualified GIAB truth. |
| [io measurements](../daylily_omics_analysis/io_measurements.py) | Helper-operation timing carried by the existing benchmark record and rule log. |
| [local work](../daylily_omics_analysis/local_work.py) | Strict partition-aware compute-local work-root selection. |
| [multiqc bundle](../daylily_omics_analysis/multiqc_bundle.py) | Materialize native MultiQC .18 offline bundles without losing relative links. |
| [multiqc io](../daylily_omics_analysis/multiqc_io.py) | Local report workspace and existing atomic publication for MultiQC rules. |
| [multiqc logging](../daylily_omics_analysis/multiqc_logging.py) | Persist native MultiQC DEBUG events independently of its temporary data tree. |
| [multiqc runtime context](../daylily_omics_analysis/multiqc_runtime_context.py) | Bind an explicit runtime observation and its assets to one MultiQC report. |
| [nist sv](../daylily_omics_analysis/nist_sv.py) | NIST-B native comparison preparation, ported from the reconciled HG002 experiment. |
| [nvme io](../daylily_omics_analysis/nvme_io.py) | Render explicit file/prefix localization around an unchanged rule command. |
| [ont hours](../daylily_omics_analysis/ont_hours.py) | Single per-analysis-unit contract for ONT elapsed-hour selection. |
| [package materialize](../daylily_omics_analysis/package_materialize.py) | Materialize a requested portable copy of a native-reference package. |
| [packaging io](../daylily_omics_analysis/packaging_io.py) | Independent package inputs: originals are opened only for reading. |
| [pangenome input preparation](../daylily_omics_analysis/pangenome_input_preparation.py) | Explicit aligned-input sampling and reference projection contracts. |
| [prodv3 environments](../daylily_omics_analysis/prodv3_environments.py) | Resolve explicit YAML selectors to already-published prodv3 environments. |
| [prodv3 short reads](../daylily_omics_analysis/prodv3_short_reads.py) | Bind canonical short-read alignment and deduplication to declared inputs. |
| [qualified ont reference](../daylily_omics_analysis/qualified_ont_reference.py) | Measure retained GIAB ONT reads against their QC-cleared original acquisition and source FASTQ. |
| [read group contract](../daylily_omics_analysis/read_group_contract.py) | Read-group identity contracts shared by DayOA alignment rules. |
| [reference depth](../daylily_omics_analysis/reference_depth.py) | Validate native mosdepth full-reference BED evidence without inferring zeros. |
| [segdup resources](../daylily_omics_analysis/segdup_resources.py) | Placement policy for SegDup only, including analysis-specific overrides. |
| [sentieon cli compat](../daylily_omics_analysis/sentieon_cli_compat.py) | DayOA's narrow compatibility entry point for pinned ``sentieon-cli``. |
| [slurm submit](../daylily_omics_analysis/slurm/slurm_submit.py) | Submit ordinary and grouped Snakemake jobs to Slurm. |
| [spot partition choice](../daylily_omics_analysis/slurm/spot_partition_choice.py) | Choose a bounded Spot partition set immediately before Slurm submission. |
| [smn12 packaging](../daylily_omics_analysis/smn12_packaging.py) | Truth-independent, existing-output SMN interpretation packaging (GRCh38). |
| [solo giab](../daylily_omics_analysis/solo_giab.py) | Explicit, provider-neutral solo GIAB configuration and truth validation. |
| [solo outputs](../daylily_omics_analysis/solo_outputs.py) | Archive explicitly declared solo caller and benchmark result directories. |
| [solo segdup result](../daylily_omics_analysis/solo_segdup_result.py) | Terminal result construction for supported solo-platform SegDup callers. |
| [solo segdup status](../daylily_omics_analysis/solo_segdup_status.py) | Receipt-authorized status reporting for solo-platform SegDup callers. |
| [solo sv](../daylily_omics_analysis/solo_sv.py) | Standalone solo SV callers. All subprocesses fail on nonzero exit. |
| [terminal branch](../daylily_omics_analysis/terminal_branch.py) | Execution-time contracts for statically declared conditional branches. |
| [terminal dag](../daylily_omics_analysis/terminal_dag.py) | Physical Snakemake edges with explicit conditional component receipts. |
| [truvari dedup refine](../daylily_omics_analysis/truvari_dedup_refine.py) | Truvari 5.4 POA refinement with deduplication and monitored workers. |
| [truvari profiles](../daylily_omics_analysis/truvari_profiles.py) | Versioned matching policies shared by Truvari commands and receipts. |
| [ultima vendor sv](../daylily_omics_analysis/ultima_vendor_sv.py) | Run the explicitly supplied pinned Ultima germline WDL through Cromwell. |
| [validation evidence report](../daylily_omics_analysis/validation_evidence_report.py) | Supplemental reporting from existing native tables. |
| [workflow resources](../daylily_omics_analysis/workflow_resources.py) | Shared Snakemake resource helpers for DayOA workflows. |
| [workflow scratch](../daylily_omics_analysis/workflow_scratch.py) | DayOA-owned intermediates shared by jobs on different Slurm nodes. |
