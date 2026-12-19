#!/usr/bin/env bash

dayoa_validate_sentieon_license_endpoint() {
    local endpoint="${1:-}"
    local host=""
    local port=""
    local label=""
    local old_ifs=""

    if [[ -z "$endpoint" ]]; then
        echo "ERROR: SENTIEON_LICENSE must be a non-empty host:port endpoint." >&2
        return 3
    fi
    if [[ -e "$endpoint" || "$endpoint" == /* || "$endpoint" == ./* ]]; then
        echo "ERROR: SENTIEON_LICENSE file paths are no longer supported." >&2
        echo "Configure daylily.sentieon_license.mode=server and daylily.sentieon_license.endpoint=<host:port>." >&2
        return 3
    fi
    if [[ "$endpoint" =~ [[:space:]/] || "$endpoint" == *"://"* ]]; then
        echo "ERROR: SENTIEON_LICENSE must use host:port syntax without a scheme, path, or whitespace." >&2
        return 3
    fi
    if [[ ! "$endpoint" =~ ^([A-Za-z0-9][A-Za-z0-9.-]*[A-Za-z0-9]):([0-9]{1,5})$ ]]; then
        echo "ERROR: SENTIEON_LICENSE is not a valid host:port endpoint." >&2
        return 3
    fi

    host="${BASH_REMATCH[1]}"
    port="${BASH_REMATCH[2]}"
    if [[ "$host" != *.* || "$host" == *..* ]]; then
        echo "ERROR: SENTIEON_LICENSE host must be a fully qualified DNS name." >&2
        return 3
    fi
    old_ifs="$IFS"
    IFS='.'
    for label in $host; do
        if [[ ${#label} -gt 63 || "$label" == -* || "$label" == *- ]]; then
            IFS="$old_ifs"
            echo "ERROR: SENTIEON_LICENSE contains an invalid DNS label." >&2
            return 3
        fi
    done
    IFS="$old_ifs"
    if (( 10#$port < 1 || 10#$port > 65535 )); then
        echo "ERROR: SENTIEON_LICENSE port must be between 1 and 65535: $port" >&2
        return 3
    fi
    return 0
}

dayoa_read_sentieon_license_config() {
    local config_file="${1:-}"
    local parsed=""
    local mode=""
    local endpoint=""

    if [[ -z "$config_file" || ! -f "$config_file" ]]; then
        echo "ERROR: Daylily config not found: $config_file" >&2
        return 3
    fi
    if grep -Eq '^[[:space:]]+sentieon_lic_path[[:space:]]*:' "$config_file"; then
        echo "ERROR: legacy daylily.sentieon_lic_path is not supported in $config_file." >&2
        echo "Configure daylily.sentieon_license.mode=server and daylily.sentieon_license.endpoint=<host:port>." >&2
        return 3
    fi

    parsed="$(awk '
        function trim(value) {
            sub(/^[[:space:]]+/, "", value)
            sub(/[[:space:]]+$/, "", value)
            gsub(/^\047|\047$/, "", value)
            gsub(/^\042|\042$/, "", value)
            return value
        }
        /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
        {
            indent = match($0, /[^ ]/) - 1
            line = substr($0, indent + 1)
        }
        indent == 0 && line == "daylily:" {
            in_daylily = 1
            in_license = 0
            next
        }
        indent == 0 {
            in_daylily = 0
            in_license = 0
        }
        in_daylily && indent == 2 && line == "sentieon_license:" {
            in_license = 1
            next
        }
        in_daylily && indent == 2 && line != "sentieon_license:" {
            in_license = 0
        }
        in_license && indent == 4 && line ~ /^mode[[:space:]]*:/ {
            value = line
            sub(/^[^:]*:/, "", value)
            mode = trim(value)
            next
        }
        in_license && indent == 4 && line ~ /^endpoint[[:space:]]*:/ {
            value = line
            sub(/^[^:]*:/, "", value)
            endpoint = trim(value)
            next
        }
        END {
            printf "%s\t%s\n", mode, endpoint
        }
    ' "$config_file")" || {
        echo "ERROR: failed to parse Sentieon license configuration from $config_file." >&2
        return 3
    }

    mode="${parsed%%$'\t'*}"
    endpoint="${parsed#*$'\t'}"
    if [[ "$mode" != "server" ]]; then
        echo "ERROR: daylily.sentieon_license.mode must be 'server' in $config_file; got '${mode:-missing}'." >&2
        return 3
    fi
    if [[ -z "$endpoint" ]]; then
        echo "ERROR: daylily.sentieon_license.endpoint is missing from $config_file." >&2
        return 3
    fi
    dayoa_validate_sentieon_license_endpoint "$endpoint" || return 3
    printf '%s\n' "$endpoint"
}

dayoa_export_sentieon_license_endpoint() {
    local endpoint="${1:-}"

    dayoa_validate_sentieon_license_endpoint "$endpoint" || return 3
    export SENTIEON_LICENSE="$endpoint"
    export APPTAINERENV_SENTIEON_LICENSE="$endpoint"
    export SINGULARITYENV_SENTIEON_LICENSE="$endpoint"
}

dayoa_resolve_sentieon_license_endpoint() {
    local config_file="${1:-}"
    local inherited_endpoint="${SENTIEON_LICENSE:-}"
    local configured_endpoint=""

    if [[ -f "$config_file" ]] && grep -Eq '^[[:space:]]+sentieon_lic_path[[:space:]]*:' "$config_file"; then
        echo "ERROR: legacy daylily.sentieon_lic_path is not supported in $config_file." >&2
        echo "Configure daylily.sentieon_license.mode=server and daylily.sentieon_license.endpoint=<host:port>." >&2
        return 3
    fi
    configured_endpoint="$(dayoa_read_sentieon_license_config "$config_file")" || return 3
    if [[ -n "$inherited_endpoint" && "$inherited_endpoint" != "$configured_endpoint" ]]; then
        echo "ERROR: inherited SENTIEON_LICENSE does not match the configured canonical endpoint." >&2
        return 3
    fi
    dayoa_export_sentieon_license_endpoint "$configured_endpoint" || return 3
    printf 'Using Sentieon license server endpoint: %s\n' "$SENTIEON_LICENSE"
}
