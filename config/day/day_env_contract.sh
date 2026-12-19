#!/usr/bin/env bash

# Shared DAYOA headnode runtime declaration. The environment installer uses
# these pinned values when it creates DAYOA; dyoainit only activates an
# existing environment and exports the declared browser location.

DAYOA_NODEJS_VERSION="22.23.1"
DAYOA_MERMAID_CLI_VERSION="11.15.0"
DAYOA_MERMAID_CLI_PACKAGE="@mermaid-js/mermaid-cli@$DAYOA_MERMAID_CLI_VERSION"
DAYOA_PUPPETEER_VERSION="24.43.1"
DAYOA_MERMAID_HEADLESS_SHELL_VERSION="148.0.7778.97"

dayoa_mermaid_headless_shell_payload_dir() {
    printf '%s\n' "$HOME/.cache/puppeteer/chrome-headless-shell/linux-$DAYOA_MERMAID_HEADLESS_SHELL_VERSION"
}

dayoa_mermaid_headless_shell_path() {
    printf '%s\n' "$(dayoa_mermaid_headless_shell_payload_dir)/chrome-headless-shell-linux64/chrome-headless-shell"
}

dayoa_export_mermaid_browser() {
    local headless_shell
    headless_shell="$(dayoa_mermaid_headless_shell_path)" || return 1
    export PUPPETEER_EXECUTABLE_PATH="$headless_shell"
}
