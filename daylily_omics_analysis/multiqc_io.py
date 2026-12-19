"""Local report workspace and existing atomic publication for MultiQC rules."""


def multiqc_local_report_shell(command, label, html_field="output"):
    native_html = "{" + html_field + ":q}"
    command = command.replace("--filename " + native_html, '--filename "$local_html"')
    command = command.replace("{params.data_json:q}", '"$local_data/multiqc_data.json"')
    setup = r"""
        set -euo pipefail
        mkdir -p "$(dirname {log:q})"
        exec >> {log:q} 2>&1
        source workflow/scripts/dayoa_nvme_io.bash
        dayoa_nvme_init LABEL
        fsx_html="$(realpath -m -- NATIVE_HTML)"
        local_report="$DAYOA_SPOOL_DIR/report"
        mkdir -p "$local_report"
        local_html="$local_report/$(basename "$fsx_html")"
        local_data="${{local_html%.html}}_data"
    """.replace("LABEL", label).replace("NATIVE_HTML", native_html)
    finish = r"""
        for member in "$local_report"/*; do
          destination="$(dirname "$fsx_html")/$(basename "$member")"
          if [[ -d "$member" ]]; then
            python workflow/scripts/publish_scratch_directory.py \
              --source "$member" --destination "$destination" --scratch-root "$DAYOA_SPOOL_DIR"
          else
            dayoa_publish_stage "$member" "$destination"
            dayoa_publish_commit "$DAYOA_PUBLISH_PARTIAL_PATH" "$destination"
          fi
        done
        dayoa_spool_finish
    """
    return setup + command + finish
