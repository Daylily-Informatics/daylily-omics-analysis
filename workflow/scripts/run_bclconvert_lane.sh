#!/usr/bin/env bash
set -euo pipefail

if [[ "$#" -ne 26 ]]; then
  echo "run_bclconvert_lane.sh expected 26 arguments, got $#; pass __dayoa_no_force__ or -f for the force argument" >&2
  exit 2
fi

container_uri="$1"
run_dir="$2"
lane_output_dir="$3"
sample_sheet="$4"
lane_number="$5"
lane_sample_sheet="$6"
strict_mode="$7"
first_tile_only="$8"
sampleproject_subdirectories="$9"
fastq_gzip_compression_level="${10}"
parallel_tiles="${11}"
conversion_threads="${12}"
compression_threads="${13}"
decompression_threads="${14}"
shared_thread_odirect_output="${15}"
output_legacy_stats="${16}"
num_unknown_barcodes_reported="${17}"
sample_sheet_settings_json="${18}"
sample_sheet_settings_by_lane_json="${19}"
force_arg="${20}"
threads="${21}"
log_path="${22}"
fastq_list="${23}"
demux_stats="${24}"
done_path="${25}"
tile_regex="${26:-}"
engine="${DAYOA_BCLCONVERT_ENGINE:-}"
dragen_binary="${DAYOA_DRAGEN_BINARY:-}"
dragen_expected_version="${DAYOA_DRAGEN_EXPECTED_VERSION:-}"
dragen_license_file="${DAYOA_DRAGEN_LICENSE_FILE:-}"

if [[ "$engine" != "bclconvert" && "$engine" != "dragen" ]]; then
  echo "DAYOA_BCLCONVERT_ENGINE must be explicitly set to bclconvert or dragen" >&2
  exit 2
fi

final_output_dir="$lane_output_dir"
mkdir -p "$(dirname "$final_output_dir")" "$(dirname "$lane_sample_sheet")" "$(dirname "$log_path")"
: > "$log_path"
exec >> "$log_path" 2>&1
source workflow/scripts/dayoa_spool_publish.bash
dayoa_spool_init "bclconvert-lane-${lane_number}"
run_output_dir="$DAYOA_SPOOL_DIR/output"
local_lane_sample_sheet="$DAYOA_SPOOL_DIR/SampleSheet.csv"
local_done="$DAYOA_SPOOL_DIR/bclconvert.done"
if [[ "$force_arg" == "__dayoa_no_force__" ]]; then
  force_arg=""
elif [[ "$force_arg" != "-f" ]]; then
  echo "BCL force argument must be __dayoa_no_force__ or -f: $force_arg" >> "$log_path"
  exit 2
fi
if [[ ! -d "$run_dir" ]]; then
  echo "BCL input directory does not exist: $run_dir" >> "$log_path"
  exit 2
fi
mkdir -p "$run_output_dir"

python workflow/scripts/prepare_bclconvert_lane_samplesheet.py \
  --sample-sheet "$sample_sheet" \
  --out "$local_lane_sample_sheet" \
  --lane "$lane_number" \
  --settings-json "$sample_sheet_settings_json" \
  --settings-by-lane-json "$sample_sheet_settings_by_lane_json" \
  >> "$log_path" 2>&1

echo "run_bclconvert_lane L$(printf '%03d' "$lane_number") started: $(date -Is)" >> "$log_path"
echo "host: $(hostname)" >> "$log_path"
echo "engine: $engine" >> "$log_path"
echo "threads: $threads" >> "$log_path"
echo "TMPDIR: $TMPDIR" >> "$log_path"
echo "local_storage_backend: $DAYOA_SPOOL_BACKEND" >> "$log_path"
echo "run_output_dir: $run_output_dir" >> "$log_path"
echo "final_output_dir: $final_output_dir" >> "$log_path"
echo "bcl_input_directory: $run_dir" >> "$log_path"
echo "output_directory: $run_output_dir" >> "$log_path"
echo "sample_sheet: $local_lane_sample_sheet" >> "$log_path"
echo "bcl_only_lane: $lane_number" >> "$log_path"
echo "tile_regex: ${tile_regex:-<none>}" >> "$log_path"
echo "sample_sheet_settings_json: $sample_sheet_settings_json" >> "$log_path"
echo "sample_sheet_settings_by_lane_json: $sample_sheet_settings_by_lane_json" >> "$log_path"
echo "output_legacy_stats: $output_legacy_stats" >> "$log_path"
echo "num_unknown_barcodes_reported: $num_unknown_barcodes_reported" >> "$log_path"
nproc >> "$log_path" 2>&1 || true
df -h "$TMPDIR" "$run_dir" "$(dirname "$run_output_dir")" "$(dirname "$final_output_dir")" >> "$log_path" 2>&1 || true

runtime_command=()
if [[ "$engine" == "bclconvert" ]]; then
  command -v singularity >> "$log_path" 2>&1
  singularity_bind_args=(--bind /fsx:/fsx --bind "$DAYOA_SPOOL_ROOT:$DAYOA_SPOOL_ROOT")
  echo "singularity_bind_args: ${singularity_bind_args[*]}" >> "$log_path"
  runtime_command=(singularity exec "${singularity_bind_args[@]}" "$container_uri" bcl-convert)
  "${runtime_command[@]}" --version >> "$log_path" 2>&1
else
  if [[ -z "$dragen_binary" || -z "$dragen_expected_version" || -z "$dragen_license_file" ]]; then
    echo "native DRAGEN BCL conversion requires binary, expected version, and license file" >> "$log_path"
    exit 2
  fi
  if [[ ! -x "$dragen_binary" ]]; then
    echo "native DRAGEN binary is missing or not executable: $dragen_binary" >> "$log_path"
    exit 2
  fi
  if [[ ! -s "$dragen_license_file" ]]; then
    echo "native DRAGEN license file is missing or empty: $dragen_license_file" >> "$log_path"
    exit 2
  fi
  if [[ "$(stat -c '%a' "$dragen_license_file")" != "600" ]]; then
    echo "native DRAGEN license file mode must be 600: $dragen_license_file" >> "$log_path"
    exit 2
  fi
  stat -c 'DRAGEN_LICENSE_METADATA=%U:%G:%a:%s:%n' "$dragen_license_file" >> "$log_path"
  ulimit -n 65535
  ulimit -l unlimited
  if [[ "$(ulimit -l)" != "unlimited" ]]; then
    echo "native DRAGEN BCL conversion requires unlimited memlock" >> "$log_path"
    exit 2
  fi
  unset LD_PRELOAD
  version_output=$("$dragen_binary" --version 2>&1)
  printf '%s\n' "$version_output" >> "$log_path"
  if ! grep -Fq "$dragen_expected_version" <<< "$version_output"; then
    echo "native DRAGEN version does not match expected version: $dragen_expected_version" >> "$log_path"
    exit 2
  fi
  runtime_command=("$dragen_binary")
fi

heavy_threads="$((parallel_tiles * conversion_threads + compression_threads + decompression_threads))"
if [[ "$heavy_threads" -lt 1 ]]; then
  echo "BCL Convert CPU-heavy thread total must be >= 1" >> "$log_path"
  exit 2
fi
if [[ "$heavy_threads" -gt "$threads" ]]; then
  echo "BCL Convert thread allocation exceeds requested threads: heavy_threads=$heavy_threads threads=$threads" >> "$log_path"
  exit 2
fi

echo "bcl_num_parallel_tiles: $parallel_tiles" >> "$log_path"
echo "bcl_num_conversion_threads: $conversion_threads" >> "$log_path"
echo "bcl_num_compression_threads: $compression_threads" >> "$log_path"
echo "bcl_num_decompression_threads: $decompression_threads" >> "$log_path"
echo "bcl_cpu_heavy_threads: $heavy_threads" >> "$log_path"

bcl_flags=(
  --bcl-input-directory "$run_dir"
  --output-directory "$run_output_dir"
  --sample-sheet "$local_lane_sample_sheet"
  --strict-mode "$strict_mode"
  --first-tile-only "$first_tile_only"
  --bcl-sampleproject-subdirectories "$sampleproject_subdirectories"
  --fastq-gzip-compression-level "$fastq_gzip_compression_level"
  --bcl-num-parallel-tiles "$parallel_tiles"
  --bcl-num-conversion-threads "$conversion_threads"
  --bcl-num-compression-threads "$compression_threads"
  --bcl-num-decompression-threads "$decompression_threads"
  --shared-thread-odirect-output "$shared_thread_odirect_output"
  --output-legacy-stats "$output_legacy_stats"
  --num-unknown-barcodes-reported "$num_unknown_barcodes_reported"
)
if [[ "$engine" == "dragen" ]]; then
  bcl_flags=(
    --bcl-conversion-only true
    "${bcl_flags[@]}"
    --lic-credentials "$dragen_license_file"
  )
fi
if [[ -n "$tile_regex" ]]; then
  bcl_flags+=(--tiles "$tile_regex")
else
  bcl_flags+=(--bcl-only-lane "$lane_number")
fi
if [[ -n "$force_arg" ]]; then
  bcl_flags+=("$force_arg")
fi

printf 'bcl-convert command:' >> "$log_path"
printf ' %q' "${runtime_command[@]}" "${bcl_flags[@]}" >> "$log_path"
printf '\n' >> "$log_path"
"${runtime_command[@]}" "${bcl_flags[@]}" >> "$log_path" 2>&1

local_fastq_list="$run_output_dir/Reports/fastq_list.csv"
local_demux_stats="$run_output_dir/Reports/Demultiplex_Stats.csv"
test -f "$local_fastq_list"
test -f "$local_demux_stats"
python workflow/scripts/rewrite_bclconvert_fastq_list_paths.py \
  --fastq-list "$local_fastq_list" \
  --from-root "$run_output_dir" \
  --to-root "$final_output_dir" \
  >> "$log_path" 2>&1
python workflow/scripts/publish_scratch_directory.py \
  --source "$run_output_dir" \
  --destination "$final_output_dir" \
  --scratch-root "$DAYOA_SPOOL_DIR" \
  >> "$log_path" 2>&1
printf 'complete\n' > "$local_done"
dayoa_publish_stage "$local_lane_sample_sheet" "$lane_sample_sheet" >/dev/null
sample_sheet_partial="$DAYOA_PUBLISH_PARTIAL_PATH"
dayoa_publish_stage "$local_done" "$done_path" >/dev/null
done_partial="$DAYOA_PUBLISH_PARTIAL_PATH"
dayoa_publish_commit "$sample_sheet_partial" "$lane_sample_sheet"
dayoa_publish_commit_marker "$done_partial" "$done_path"
df -h "$TMPDIR" "$run_dir" "$final_output_dir" >> "$log_path" 2>&1 || true
echo "run_bclconvert_lane L$(printf '%03d' "$lane_number") finished: $(date -Is)" >> "$log_path"
dayoa_spool_finish
