profile_dir=$DAY_PROFILE_DIR
profile_template_manifest_path="$profile_dir/.template-source.metadata"

dayoa_sed_inplace() {
    local sed_expr="$1"
    shift
    local target_file
    for target_file in "$@"; do
        [[ -f "$target_file" ]] || continue
        sed -i.bak "$sed_expr" "$target_file" || return 1
        rm -f "$target_file.bak"
    done
}

if [[ ! -d "$profile_dir/templates" ]]; then
    return 0
fi

profile_template_manifest() {
    (
        cd "$profile_dir/templates" || return 1
        local template_file
        {
            for template_file in *.yaml *.bash profile.info; do
                [[ -f "$template_file" ]] || continue
                python3 -c 'import os,sys; p=sys.argv[1]; s=os.stat(p); print(p, s.st_size, s.st_mtime_ns, s.st_ctime_ns, sep="\t")' "$template_file" || return
            done
            if grep -q 'CLUSTER_CACHE_NAMESPACE_REGSUB' ./*.yaml 2>/dev/null; then
                printf 'DAYOA_CLUSTER_CACHE_NAMESPACE=%s\n' "${DAYOA_CLUSTER_CACHE_NAMESPACE:-<unset>}"
            fi
        } | LC_ALL=C sort
    )
}

profile_templates_require_refresh() {
    local template_file
    local profile_file
    for template_file in "$profile_dir/templates/"*.yaml "$profile_dir/templates/"*.bash; do
        [[ -f "$template_file" ]] || continue
        profile_file="$profile_dir/$(basename "$template_file")"
        if [[ ! -f "$profile_file" || "$template_file" -nt "$profile_file" ]]; then
            return 0
        fi
    done

    if [[ ! -f "$profile_template_manifest_path" ]]; then
        return 0
    fi
    if ! diff -q <(profile_template_manifest) "$profile_template_manifest_path" >/dev/null; then
        return 0
    fi
    return 1
}

if profile_templates_require_refresh; then
    colr "ACTIVE PROFILE FILES ARE STALE IN $profile_dir ... refreshing" "$DY_IT0" "$DY_IB0" "$DY_IS1" 1>&2


    # Active profile files are generated from templates. Keep templates/ and
    # the tracked profile sentinel intact, and replace every other top-level
    # generated file or symlink in one activation. The sentinel keeps a
    # reusable analysis checkout clean for DYEC continuation validation.
    find "$profile_dir" -mindepth 1 -maxdepth 1 \( -type f -o -type l \) ! -name '.hold' -delete || return 48

    template_files=()
    for template_file in "$profile_dir/templates/"*.yaml "$profile_dir/templates/"*.bash; do
        [[ -f "$template_file" ]] || continue
        template_files+=("$template_file")
    done
    if [[ "${#template_files[@]}" -eq 0 ]]; then
        colr "ERROR: No profile template YAML or bash files found in $profile_dir/templates." "$DY_ET2" "$DY_EB1" "$DY_ES2" 1>&2
        return 48
    fi
    cp "${template_files[@]}" "$profile_dir/" || {
        colr "ERROR: Failed to copy profile template files." "$DY_ET2" "$DY_EB1" "$DY_ES2" 1>&2
        return 48
    }

    # Replace placeholders in regenerated config files.
    re_safe_mgr=$(echo "$DAY_ROOT" | sed "s/\//\\\\\//g")
    dayoa_sed_inplace "s/.DAY_ROOT\/c/$re_safe_mgr\/c/g" "$profile_dir/"*yaml
    bn=$(basename "$profile_dir" | sed 's/-/\\-/g')
    dayoa_sed_inplace "s/BASENAME_REGSUB/$bn/g" "$profile_dir/"*yaml
    u="$USER"
    dayoa_sed_inplace "s/USER_REGSUB/$u/g" "$profile_dir/"*yaml
    if grep -q 'CLUSTER_CACHE_NAMESPACE_REGSUB' "$profile_dir/"*yaml; then
        if [[ -z "${DAYOA_CLUSTER_CACHE_NAMESPACE:-}" ]]; then
            colr "ERROR: DAYOA_CLUSTER_CACHE_NAMESPACE is required for a cluster-scoped DayOA profile." "$DY_ET2" "$DY_EB1" "$DY_ES2" 1>&2
            return 48
        fi
        if [[ ! "$DAYOA_CLUSTER_CACHE_NAMESPACE" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
            colr "ERROR: DAYOA_CLUSTER_CACHE_NAMESPACE contains unsupported characters: $DAYOA_CLUSTER_CACHE_NAMESPACE" "$DY_ET2" "$DY_EB1" "$DY_ES2" 1>&2
            return 48
        fi
        dayoa_sed_inplace "s/CLUSTER_CACHE_NAMESPACE_REGSUB/$DAYOA_CLUSTER_CACHE_NAMESPACE/g" "$profile_dir/"*yaml
    fi
    hn="$HOSTNAME"
    dayoa_sed_inplace "s/HOSTNAME/$hn/g" "$profile_dir/"*yaml

    profile_template_manifest > "$profile_template_manifest_path" || {
        colr "ERROR: Failed to record the profile template manifest." "$DY_ET2" "$DY_EB1" "$DY_ES2" 1>&2
        return 48
    }
fi

return 0
