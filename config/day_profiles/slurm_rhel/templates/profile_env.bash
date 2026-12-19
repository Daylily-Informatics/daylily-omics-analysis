. /opt/slurm/etc/slurm.sh

dayoa_user="$(id -un)"
dayoa_host="${HOSTNAME:-$(hostname)}"

export DAYOA_RUNTIME_TMPDIR="/tmp/dayoa_runtime_tmp_${dayoa_user}_${dayoa_host}"
export TMPDIR="${DAYOA_RUNTIME_TMPDIR}"
export TMP="${TMPDIR}"
export TEMP="${TMPDIR}"
export APPTAINER_TMPDIR="/tmp/dayoa_apptainer_tmp/${dayoa_user}/${dayoa_host}"
export SINGULARITY_TMPDIR="${APPTAINER_TMPDIR}"
export APPTAINER_CACHEDIR="/tmp/dayoa_apptainer_cache/${dayoa_user}/${dayoa_host}"
export SINGULARITY_CACHEDIR="${APPTAINER_CACHEDIR}"

mkdir -p "${DAYOA_RUNTIME_TMPDIR}" || return 1
mkdir -p "${APPTAINER_TMPDIR}" "${APPTAINER_CACHEDIR}" || return 1

if [[ -z "${DAY_ROOT:-}" ]]; then
    echo "ERROR: DAY_ROOT is not set; cannot validate SENTIEON_LICENSE." >&2
    return 1
fi
source "${DAY_ROOT}/bin/util/sentieon_license_endpoint.bash" || return 1
dayoa_export_sentieon_license_endpoint "${SENTIEON_LICENSE:-}" || return 1


return 0
