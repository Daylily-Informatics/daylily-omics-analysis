#!/usr/bin/env bash

# Canonical compute-job local storage and atomic FSx publication interface.
# Callers must open their declared FSx log before dayoa_spool_init. Selection is
# explicit and immutable for the allocated partition: NVMe /scratch or tmpfs
# /dev/shm. A failed selected backend is a hard failure. Capacity is check-only;
# concurrent jobs can exhaust a backend after selection.

source workflow/scripts/dayoa_io_measurements.bash

DAYOA_SPOOL_ACTIVE="${DAYOA_SPOOL_ACTIVE:-0}"
DAYOA_SPOOL_FINISHED="${DAYOA_SPOOL_FINISHED:-0}"
DAYOA_SPOOL_CLEANING="${DAYOA_SPOOL_CLEANING:-0}"
DAYOA_SPOOL_OWNER_BASHPID="${DAYOA_SPOOL_OWNER_BASHPID:-}"
DAYOA_SPOOL_OWNER_SUBSHELL="${DAYOA_SPOOL_OWNER_SUBSHELL:-}"
DAYOA_SPOOL_FORBIDDEN_OVERRIDE=""

for _dayoa_spool_override in \
    DAYOA_LOCAL_STORAGE_ROOT DAYOA_RUNTIME_TMP_ROOT DAYOA_SCRATCH_ROOT \
    DAYOA_SPOOL_ROOT_OVERRIDE DAYOA_TMP_BASE; do
    if declare -p "$_dayoa_spool_override" >/dev/null 2>&1; then
        DAYOA_SPOOL_FORBIDDEN_OVERRIDE="$_dayoa_spool_override"
        break
    fi
done
unset _dayoa_spool_override

_dayoa_spool_error() {
    printf 'ERROR: dayoa spool: %s\n' "$*" >&2
}

_dayoa_spool_warn() {
    printf 'WARNING: dayoa spool: %s\n' "$*" >&2
}

_dayoa_spool_signal() {
    exit "$1"
}

_dayoa_spool_path_is_safe_absolute() {
    local path="${1:-}"
    local description="${2:-path}"
    local rest component current=""

    if [[ -z "$path" || "$path" != /* || "$path" == / ]]; then
        _dayoa_spool_error "$description must be an absolute non-root path: $path"
        return 2
    fi
    case "$path" in
        *$'\n'*|*$'\r'*|*$'\t'*)
            _dayoa_spool_error "$description contains a control character"
            return 2
            ;;
        */)
            _dayoa_spool_error "$description must not end with '/': $path"
            return 2
            ;;
    esac

    rest="${path#/}"
    while [[ -n "$rest" ]]; do
        if [[ "$rest" == */* ]]; then
            component="${rest%%/*}"
            rest="${rest#*/}"
        else
            component="$rest"
            rest=""
        fi
        if [[ -z "$component" || "$component" == . || "$component" == .. ]]; then
            _dayoa_spool_error "$description contains an unsafe path component: $path"
            return 2
        fi
        current="${current}/${component}"
        if [[ -L "$current" ]]; then
            _dayoa_spool_error "$description traverses a symbolic link: $current"
            return 2
        fi
    done
}

_dayoa_spool_reject_candidate() {
    DAYOA_SPOOL_CANDIDATE_DIAGNOSTIC="$1"
    return 1
}

_dayoa_spool_validate_owner_mode() {
    local root="$1"
    local fields owner mode symbolic uid

    fields="$(stat -c '%u %a %A' -- "$root" 2>/dev/null)" ||
        _dayoa_spool_reject_candidate "cannot inspect ownership and mode: $root" || return
    read -r owner mode symbolic <<< "$fields"
    uid="$(id -u)" || return
    if [[ ! "$owner" =~ ^[0-9]+$ || ! "$mode" =~ ^[0-7]+$ || -z "$symbolic" ]]; then
        _dayoa_spool_reject_candidate "invalid ownership or mode metadata: $root ($fields)" || return
    fi
    case "$owner" in
        "$uid") ;;
        0|65534)
            # Unprivileged Apptainer maps host-root-owned bind mounts to the
            # kernel overflow UID 65534. Such a shared root is acceptable only
            # after backend/mount validation and with sticky-bit isolation.
            if [[ "$symbolic" != *t ]]; then
                _dayoa_spool_reject_candidate \
                    "shared writable root lacks sticky-bit isolation: $root ($symbolic)" || return
            fi
            ;;
        *)
            _dayoa_spool_reject_candidate "unsafe owner uid $owner for $root" || return
            ;;
    esac
}

_dayoa_spool_validate_nvme_source() {
    local source="$1"
    local type transport extra disk_count=0

    [[ "$source" == /dev/* ]] ||
        _dayoa_spool_reject_candidate "scratch source is not a local block device: $source" || return
    while read -r type transport extra; do
        [[ -n "$type" ]] || continue
        if [[ -n "$extra" ]]; then
            _dayoa_spool_reject_candidate "malformed lsblk evidence for $source" || return
        fi
        if [[ "$type" == disk ]]; then
            disk_count=$((disk_count + 1))
            if [[ "$transport" != nvme ]]; then
                _dayoa_spool_reject_candidate \
                    "scratch source has a non-NVMe backing disk: $source ($transport)" || return
            fi
        fi
    done < <(lsblk -s -n -o TYPE,TRAN -- "$source" 2>/dev/null) ||
        _dayoa_spool_reject_candidate "cannot inspect block ancestry: $source" || return
    if (( disk_count == 0 )); then
        _dayoa_spool_reject_candidate "scratch source has no proven NVMe backing disk: $source" || return
    fi
}

_dayoa_spool_validate_headroom() {
    local root="$1"
    local fields capacity_mib available_mib headroom_mib

    fields="$(LC_ALL=C df -Pm -- "$root" | awk 'NR == 2 {print $2, $4}')" ||
        _dayoa_spool_reject_candidate "cannot inspect filesystem capacity: $root" || return
    read -r capacity_mib available_mib <<< "$fields"
    if [[ ! "$capacity_mib" =~ ^[1-9][0-9]*$ || ! "$available_mib" =~ ^[0-9]+$ ]]; then
        _dayoa_spool_reject_candidate "invalid filesystem capacity metadata: $root ($fields)" || return
    fi
    headroom_mib=$(((capacity_mib + 9) / 10))
    if (( available_mib < headroom_mib )); then
        _dayoa_spool_reject_candidate \
            "10% headroom check failed: root=$root capacity=${capacity_mib}MiB available=${available_mib}MiB required=${headroom_mib}MiB" || return
    fi
}

_dayoa_spool_validate_candidate() {
    local root="$1"
    local backend="$2"
    local evidence target source fstype

    DAYOA_SPOOL_CANDIDATE_DIAGNOSTIC=""
    if [[ -L "$root" ]]; then
        _dayoa_spool_reject_candidate "candidate is a symbolic link: $root" || return
    fi
    if [[ ! -d "$root" || ! -w "$root" || ! -x "$root" ]]; then
        _dayoa_spool_reject_candidate "candidate is not a writable directory: $root" || return
    fi
    if ! mountpoint -q -- "$root"; then
        _dayoa_spool_reject_candidate "candidate is not a distinct mounted filesystem: $root" || return
    fi
    evidence="$(findmnt -rn -M "$root" -o TARGET,SOURCE,FSTYPE 2>/dev/null)" ||
        _dayoa_spool_reject_candidate "cannot inspect mounted filesystem: $root" || return
    read -r target source fstype <<< "$evidence"
    if [[ "$target" != "$root" || -z "$source" || -z "$fstype" ]]; then
        _dayoa_spool_reject_candidate "incomplete mount evidence: $root ($evidence)" || return
    fi

    case "$backend" in
        scratch)
            if [[ "$fstype" != xfs && "$fstype" != ext4 ]]; then
                _dayoa_spool_reject_candidate \
                    "scratch filesystem is not local ext4/xfs: $root ($fstype)" || return
            fi
            _dayoa_spool_validate_nvme_source "$source" || return
            ;;
        shm)
            if [[ "$fstype" != tmpfs ]]; then
                _dayoa_spool_reject_candidate \
                    "shared-memory candidate is not tmpfs: $root ($fstype)" || return
            fi
            case "$source" in
                tmpfs|shm|none) ;;
                *)
                    _dayoa_spool_reject_candidate \
                        "shared-memory candidate has unexpected source: $root ($source)" || return
                    ;;
            esac
            ;;
        *)
            _dayoa_spool_reject_candidate "unknown backend class: $backend" || return
            ;;
    esac
    _dayoa_spool_validate_owner_mode "$root" || return
    _dayoa_spool_validate_headroom "$root" || return
}

_dayoa_spool_select_root() {
    case "${SLURM_JOB_PARTITION:-}" in
        i8|i96nvme|i128nvme|i192nvme|i192hugenvme|i384nvme|dragen-ondemand)
            DAYOA_SPOOL_ROOT=/scratch; DAYOA_SPOOL_BACKEND=scratch ;;
        i128shm|i192shm|i384shm)
            DAYOA_SPOOL_ROOT=/dev/shm; DAYOA_SPOOL_BACKEND=shm ;;
        *)
            _dayoa_spool_error "unknown or missing allocated partition: ${SLURM_JOB_PARTITION:-unset}"
            return 2 ;;
    esac
    if ! _dayoa_spool_validate_candidate "$DAYOA_SPOOL_ROOT" "$DAYOA_SPOOL_BACKEND"; then
        _dayoa_spool_error "$DAYOA_SPOOL_ROOT rejected: $DAYOA_SPOOL_CANDIDATE_DIAGNOSTIC"
        return 2
    fi
    export DAYOA_SPOOL_ROOT DAYOA_SPOOL_BACKEND
}

_dayoa_spool_require_active() {
    if [[ "${DAYOA_SPOOL_ACTIVE:-0}" != 1 || "${DAYOA_SPOOL_FINISHED:-0}" == 1 ]]; then
        _dayoa_spool_error "dayoa_spool_init must succeed before this operation"
        return 2
    fi
}

_dayoa_spool_is_owner() {
    [[ "${BASH_SUBSHELL:-0}" == "${DAYOA_SPOOL_OWNER_SUBSHELL:-}" ]] || return 1
    if [[ -n "${BASHPID:-}" ]]; then
        [[ "$BASHPID" == "${DAYOA_SPOOL_OWNER_BASHPID:-}" ]] || return 1
    fi
}

_dayoa_spool_require_owner() {
    if ! _dayoa_spool_is_owner; then
        _dayoa_spool_error "only the spool owner shell may publish or finalize"
        return 2
    fi
}

_dayoa_spool_require_local_file() {
    local path="$1"

    _dayoa_spool_path_is_safe_absolute "$path" "local spool file" || return
    case "$path" in
        "${DAYOA_SPOOL_DIR}"/*) ;;
        *)
            _dayoa_spool_error "local file is outside the claimed job root: $path"
            return 2
            ;;
    esac
    if [[ ! -f "$path" || -L "$path" ]]; then
        _dayoa_spool_error "local source is not a regular non-symlink file: $path"
        return 2
    fi
}

_dayoa_spool_resolve_destination() {
    local destination="$1"
    local working_dir

    if [[ "$destination" == /* ]]; then
        DAYOA_SPOOL_RESOLVED_DESTINATION="$destination"
    else
        working_dir="$(pwd -P)" || {
            _dayoa_spool_error \
                "cannot resolve working directory for relative publication destination: $destination"
            return 1
        }
        DAYOA_SPOOL_RESOLVED_DESTINATION="${working_dir%/}/$destination"
    fi
    _dayoa_spool_path_is_safe_absolute \
        "$DAYOA_SPOOL_RESOLVED_DESTINATION" "publication destination" || return
}

_dayoa_spool_prepare_destination() {
    local destination="$1"
    local parent

    _dayoa_spool_path_is_safe_absolute "$destination" "publication destination" || return
    parent="$(dirname -- "$destination")" || return
    mkdir -p -- "$parent" || {
        _dayoa_spool_error "cannot create destination parent: $parent"
        return 1
    }
    _dayoa_spool_path_is_safe_absolute "$destination" "publication destination" || return
    if [[ ! -d "$parent" || ! -w "$parent" || ! -x "$parent" ]]; then
        _dayoa_spool_error "destination parent is not a writable directory: $parent"
        return 2
    fi
    if [[ -e "$destination" && ( ! -f "$destination" || -L "$destination" ) ]]; then
        _dayoa_spool_error "destination exists and is not a regular non-symlink file: $destination"
        return 2
    fi
}

_dayoa_spool_partial_matches_destination() {
    local partial="$1"
    local destination="$2"
    local parent base partial_parent partial_base

    parent="$(dirname -- "$destination")" || return 1
    base="$(basename -- "$destination")" || return 1
    partial_parent="$(dirname -- "$partial")" || return 1
    partial_base="$(basename -- "$partial")" || return 1
    [[ "$partial_parent" == "$parent" && "$partial_base" == ".${base}.dayoa-partial."* ]]
}

_dayoa_spool_partial_is_tracked() {
    local wanted_partial="$1"
    local wanted_destination="$2"
    local partial destination

    while IFS=$'\t' read -r partial destination; do
        if [[ "$partial" == "$wanted_partial" && "$destination" == "$wanted_destination" ]]; then
            return 0
        fi
    done < "$DAYOA_SPOOL_PARTIALS_FILE"
    return 1
}

_dayoa_spool_untrack_partial() {
    local wanted_partial="$1"
    local wanted_destination="$2"
    local partial destination
    local rewritten="${DAYOA_SPOOL_PARTIALS_FILE}.rewrite.$$"

    : > "$rewritten" || return 1
    while IFS=$'\t' read -r partial destination; do
        if [[ "$partial" != "$wanted_partial" || "$destination" != "$wanted_destination" ]]; then
            printf '%s\t%s\n' "$partial" "$destination" >> "$rewritten" || {
                rm -f -- "$rewritten"
                return 1
            }
        fi
    done < "$DAYOA_SPOOL_PARTIALS_FILE"
    mv -f -- "$rewritten" "$DAYOA_SPOOL_PARTIALS_FILE"
}

_dayoa_spool_remove_partials() {
    local partial destination rc=0

    [[ -n "${DAYOA_SPOOL_PARTIALS_FILE:-}" && -f "$DAYOA_SPOOL_PARTIALS_FILE" ]] || return 0
    while IFS=$'\t' read -r partial destination; do
        [[ -n "$partial" ]] || continue
        if ! _dayoa_spool_partial_matches_destination "$partial" "$destination"; then
            _dayoa_spool_error "refusing to remove malformed tracked partial: $partial"
            rc=1
            continue
        fi
        rm -f -- "$partial" || rc=1
    done < "$DAYOA_SPOOL_PARTIALS_FILE"
    : > "$DAYOA_SPOOL_PARTIALS_FILE" || rc=1
    return "$rc"
}

_dayoa_spool_finalize() {
    local rc=0

    [[ "${DAYOA_SPOOL_ACTIVE:-0}" == 1 ]] || return 0
    _dayoa_spool_require_owner || return
    [[ "${DAYOA_SPOOL_CLEANING:-0}" == 0 ]] || return 0
    DAYOA_SPOOL_CLEANING=1
    _dayoa_spool_remove_partials || rc=$?
    if [[ -n "${DAYOA_SPOOL_DIR:-}" ]]; then
        if [[ "$DAYOA_SPOOL_DIR" != "${DAYOA_SPOOL_CLAIMED_DIR:-}" ]]; then
            _dayoa_spool_error "refusing to remove mutated local spool path: $DAYOA_SPOOL_DIR"
            (( rc == 0 )) && rc=2
        else
            rm -rf -- "$DAYOA_SPOOL_DIR" || {
                _dayoa_spool_error "cannot remove local spool directory: $DAYOA_SPOOL_DIR"
                (( rc == 0 )) && rc=1
            }
        fi
    fi
    DAYOA_SPOOL_ACTIVE=0
    DAYOA_SPOOL_FINISHED=1
    DAYOA_SPOOL_CLEANING=0
    unset TMPDIR TMP TEMP SENTIEON_TMPDIR
    return "$rc"
}

_dayoa_spool_on_exit() {
    local original_rc="${1:-1}"
    local cleanup_rc=0

    if ! _dayoa_spool_is_owner; then
        trap - EXIT INT TERM HUP
        exit "$original_rc"
    fi
    trap - EXIT INT TERM HUP
    set +e
    dayoa_io_abort "$original_rc"
    _dayoa_spool_finalize
    cleanup_rc=$?
    if (( original_rc == 0 && cleanup_rc != 0 )); then
        original_rc=$cleanup_rc
    fi
    exit "$original_rc"
}

dayoa_spool_init() {
    local label job_id

    trap '_dayoa_spool_on_exit "$?"' EXIT
    trap '_dayoa_spool_signal 130' INT
    trap '_dayoa_spool_signal 143' TERM
    trap '_dayoa_spool_signal 129' HUP
    if [[ "${DAYOA_SPOOL_ACTIVE:-0}" == 1 && "${DAYOA_SPOOL_FINISHED:-0}" != 1 ]]; then
        _dayoa_spool_error "dayoa_spool_init cannot replace an active lifecycle"
        return 2
    fi
    if (( $# != 1 )); then
        _dayoa_spool_error "usage: dayoa_spool_init LABEL"
        return 2
    fi
    if [[ -n "$DAYOA_SPOOL_FORBIDDEN_OVERRIDE" ]]; then
        _dayoa_spool_error \
            "backend override is forbidden: $DAYOA_SPOOL_FORBIDDEN_OVERRIDE"
        return 2
    fi
    label="$1"
    if [[ ! "$label" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]]; then
        _dayoa_spool_error "LABEL contains unsafe characters: $label"
        return 2
    fi
    for required in mountpoint findmnt lsblk stat df awk mktemp sync; do
        command -v "$required" >/dev/null 2>&1 || {
            _dayoa_spool_error "required command is missing: $required"
            return 2
        }
    done

    DAYOA_SPOOL_ACTIVE=0
    DAYOA_SPOOL_FINISHED=0
    DAYOA_SPOOL_CLEANING=0
    DAYOA_SPOOL_OWNER_BASHPID="${BASHPID:-$$}"
    DAYOA_SPOOL_OWNER_SUBSHELL="${BASH_SUBSHELL:-0}"
    DAYOA_SPOOL_DIR=""
    DAYOA_SPOOL_CLAIMED_DIR=""
    DAYOA_SPOOL_PARTIALS_FILE=""
    _dayoa_spool_select_root || return

    job_id="${SLURM_JOB_ID:-nojob}"
    [[ "$job_id" =~ ^[A-Za-z0-9._-]+$ ]] || {
        _dayoa_spool_error "unsafe Slurm job id: $job_id"
        return 2
    }
    # TMPDIR also hosts multiprocessing AF_UNIX sockets. Full sample/job labels
    # can exceed the kernel's socket-path limit; keep identity in the native log
    # and use mktemp's private unique directory as the ownership boundary.
    DAYOA_SPOOL_DIR="$(mktemp -d \
        "${DAYOA_SPOOL_ROOT%/}/dayoa.XXXXXXXX")" || {
        _dayoa_spool_error "cannot create local spool directory"
        return 1
    }
    DAYOA_SPOOL_CLAIMED_DIR="$DAYOA_SPOOL_DIR"
    chmod 700 "$DAYOA_SPOOL_DIR" || return
    DAYOA_SPOOL_PARTIALS_FILE="${DAYOA_SPOOL_DIR}/publish_partials.tsv"
    : > "$DAYOA_SPOOL_PARTIALS_FILE" || return
    chmod 600 "$DAYOA_SPOOL_PARTIALS_FILE" || return
    DAYOA_SPOOL_ACTIVE=1
    export DAYOA_SPOOL_ROOT DAYOA_SPOOL_BACKEND DAYOA_SPOOL_DIR
    export TMPDIR="$DAYOA_SPOOL_DIR" TMP="$DAYOA_SPOOL_DIR" TEMP="$DAYOA_SPOOL_DIR"
    # Sentieon uses this explicit override before TMPDIR. Do not inherit the
    # activation-time /dev/shm path after selecting a job-private local spool.
    export SENTIEON_TMPDIR="$DAYOA_SPOOL_DIR"
    printf 'DAYOA spool selected: backend=%s root=%s dir=%s label=%s job=%s pid=%s\n' \
        "$DAYOA_SPOOL_BACKEND" "$DAYOA_SPOOL_ROOT" "$DAYOA_SPOOL_DIR" \
        "$label" "$job_id" "${BASHPID:-$$}" >&2
}

dayoa_publish_stage() {
    local local_file destination parent base partial measure_bytes=NA measure_rc=0

    if (( $# != 2 )); then
        _dayoa_spool_error "usage: dayoa_publish_stage LOCAL_FILE DESTINATION"
        return 2
    fi
    _dayoa_spool_require_active || return
    _dayoa_spool_require_owner || return
    local_file="$1"
    destination="$2"
    _dayoa_spool_require_local_file "$local_file" || return
    _dayoa_spool_resolve_destination "$destination" || return
    destination="$DAYOA_SPOOL_RESOLVED_DESTINATION"
    _dayoa_spool_prepare_destination "$destination" || return
    parent="$(dirname -- "$destination")" || return
    base="$(basename -- "$destination")" || return
    partial="$(mktemp "${parent}/.${base}.dayoa-partial.XXXXXXXX")" || {
        _dayoa_spool_error "cannot create hidden sibling partial for $destination"
        return 1
    }
    printf '%s\t%s\n' "$partial" "$destination" >> "$DAYOA_SPOOL_PARTIALS_FILE" || {
        rm -f -- "$partial"
        return 1
    }
    measure_bytes="$(stat -c '%s' -- "$local_file" 2>/dev/null)" || measure_bytes=NA
    dayoa_io_begin publish_copy
    cp -- "$local_file" "$partial" || measure_rc=$?
    dayoa_io_end "$measure_rc" "$measure_bytes"
    if (( measure_rc != 0 )); then
        _dayoa_spool_error "copy to publication partial failed: $partial"
        return 1
    fi
    dayoa_io_begin publish_sync
    sync -f -- "$partial" || measure_rc=$?
    dayoa_io_end "$measure_rc" NA
    if (( measure_rc != 0 )); then
        _dayoa_spool_error "sync failed for publication partial: $partial"
        return 1
    fi
    DAYOA_PUBLISH_PARTIAL_PATH="$partial"
    export DAYOA_PUBLISH_PARTIAL_PATH
    printf '%s\n' "$partial"
}

dayoa_publish_commit() {
    local partial destination measure_rc=0

    if (( $# != 2 )); then
        _dayoa_spool_error "usage: dayoa_publish_commit PARTIAL_PATH DESTINATION"
        return 2
    fi
    _dayoa_spool_require_active || return
    _dayoa_spool_require_owner || return
    partial="$1"
    destination="$2"
    _dayoa_spool_path_is_safe_absolute "$partial" "publication partial" || return
    _dayoa_spool_resolve_destination "$destination" || return
    destination="$DAYOA_SPOOL_RESOLVED_DESTINATION"
    _dayoa_spool_prepare_destination "$destination" || return
    if [[ ! -f "$partial" || -L "$partial" ]]; then
        _dayoa_spool_error "publication partial is not a regular non-symlink file: $partial"
        return 2
    fi
    if ! _dayoa_spool_partial_matches_destination "$partial" "$destination"; then
        _dayoa_spool_error "partial is not a hidden sibling of its destination: $partial"
        return 2
    fi
    if ! _dayoa_spool_partial_is_tracked "$partial" "$destination"; then
        _dayoa_spool_error "publication partial is not tracked: $partial"
        return 2
    fi
    dayoa_io_begin publish_commit
    mv -f -- "$partial" "$destination" || measure_rc=$?
    dayoa_io_end "$measure_rc" NA
    if (( measure_rc != 0 )); then
        _dayoa_spool_error "atomic publication rename failed: $partial -> $destination"
        return 1
    fi
    _dayoa_spool_untrack_partial "$partial" "$destination" || {
        _dayoa_spool_error "published output but could not update partial tracking: $destination"
        return 1
    }
}

dayoa_publish_commit_marker() {
    local partial="$1"
    local destination="$2"
    local tracked_partial tracked_destination

    if (( $# != 2 )); then
        _dayoa_spool_error \
            "usage: dayoa_publish_commit_marker PARTIAL_PATH DESTINATION"
        return 2
    fi
    while IFS=$'\t' read -r tracked_partial tracked_destination; do
        [[ -n "$tracked_partial" ]] || continue
        if [[ "$tracked_partial" != "$partial" || "$tracked_destination" != "$destination" ]]; then
            _dayoa_spool_error "completion marker cannot commit before all data outputs"
            return 2
        fi
    done < "$DAYOA_SPOOL_PARTIALS_FILE"
    dayoa_publish_commit "$partial" "$destination"
}

dayoa_spool_finish() {
    # In an EXIT trap, $? is the status that caused the shell to exit. Keep
    # that status through cleanup so an interrupted or failed rule cannot be
    # recorded as successful merely because spool cleanup completed.
    local original_rc=$?
    local cleanup_rc=0

    if (( $# != 0 )); then
        _dayoa_spool_error "usage: dayoa_spool_finish"
        cleanup_rc=2
    elif ! _dayoa_spool_require_active; then
        cleanup_rc=2
    elif ! _dayoa_spool_require_owner; then
        cleanup_rc=2
    else
        _dayoa_spool_finalize || cleanup_rc=$?
    fi
    trap - EXIT INT TERM HUP
    if (( original_rc != 0 )); then
        return "$original_rc"
    fi
    return "$cleanup_rc"
}
