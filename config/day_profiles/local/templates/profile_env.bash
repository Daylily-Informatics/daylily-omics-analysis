dayoa_user="$(id -un)"
dayoa_host="${HOSTNAME:-$(hostname)}"

if [[ "${DAY_BIOME:-}" == "MAC" ]]; then
    if [[ -z "${DAYOA_MAC_STATE_DIR:-}" ]]; then
        echo "ERROR: DAYOA_MAC_STATE_DIR is not set for macOS local mode." >&2
        return 1
    fi
    export APPTAINER_TMPDIR="${DAYOA_MAC_STATE_DIR}/apptainer_tmp/${dayoa_user}"
    export APPTAINER_CACHEDIR="${DAYOA_MAC_STATE_DIR}/apptainer_cache/${dayoa_user}/${dayoa_host}"
else
    export APPTAINER_TMPDIR="/tmp/dayoa_apptainer_tmp/${dayoa_user}/${dayoa_host}"
    export APPTAINER_CACHEDIR="/tmp/dayoa_apptainer_cache/${dayoa_user}/${dayoa_host}"
fi
export SINGULARITY_TMPDIR="${APPTAINER_TMPDIR}"
export SINGULARITY_CACHEDIR="${APPTAINER_CACHEDIR}"

mkdir -p "${APPTAINER_TMPDIR}" "${APPTAINER_CACHEDIR}" || return 1

if [[ -z "${DAY_ROOT:-}" ]]; then
    echo "ERROR: DAY_ROOT is not set; cannot validate SENTIEON_LICENSE." >&2
    return 1
fi
source "${DAY_ROOT}/bin/util/sentieon_license_endpoint.bash" || return 1
dayoa_export_sentieon_license_endpoint "${SENTIEON_LICENSE:-}" || return 1


return 0
