from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
DISABLE_DEFAULT_WORKFLOW_ARTIFACTS = [
    "--produce-filegraph", "false",
    "--produce-rulegraph", "false",
    "--produce-dag", "false",
]


def _read(path: str) -> str:
    return (REPO_ROOT / path).read_text(encoding="utf-8")


def test_gather_rules_do_not_use_sigpipe_prone_find_head_pipelines() -> None:
    bad_find_to_head = re.compile(r"find\b[^\n;]*\|[^\n;]*\bhead\b")

    for path in (
        "workflow/rules/seqfu.smk",
        "workflow/rules/calc_coverage_eveness.smk",
        "workflow/rules/calc_coverage_evenness_two.smk",
        "bin/util/benchmarks/collect_day_benchmark_data.sh",
    ):
        assert not bad_find_to_head.search(_read(path)), path


def test_benchmark_collector_avoids_full_results_tree_scan() -> None:
    collector = _read("bin/util/benchmarks/collect_day_benchmark_data.sh")

    assert "fd -p -L" not in collector
    assert "parallel -j" not in collector
    assert "ls -1" not in collector
    assert 'head -n 1 "${bench_files[0]}"' in collector
    assert (
        'find "$bench_dir" -maxdepth 1 -type f -name "*.bench.tsv" -print0' in collector
    )


def test_coverage_gathers_are_declared_input_driven() -> None:
    coverage_one = _read("workflow/rules/calc_coverage_eveness.smk")
    coverage_two = _read("workflow/rules/calc_coverage_evenness_two.smk")

    assert "mqc=expand(" in coverage_one
    assert "coverage_files=({input.mqc:q});" in coverage_one
    assert "find results" not in coverage_one
    assert "parallel -j" not in coverage_one

    assert "metrics=expand(" in coverage_two
    assert "metrics_files=({input.metrics:q});" in coverage_two
    assert "find results" not in coverage_two
    assert "parallel -j" not in coverage_two


def test_report_gather_shell_arrays_escape_snakemake_braces() -> None:
    seqfu = _read("workflow/rules/seqfu.smk")
    coverage_one = _read("workflow/rules/calc_coverage_eveness.smk")
    coverage_two = _read("workflow/rules/calc_coverage_evenness_two.smk")

    for expected in (
        "${{#r1_files[@]}}",
        "${{r1_files[0]}}",
        "${{r1_files[@]}}",
        "${{#r2_files[@]}}",
        "${{r2_files[0]}}",
        "${{r2_files[@]}}",
    ):
        assert expected in seqfu

    for expected in (
        "${{#coverage_files[@]}}",
        "${{coverage_files[0]}}",
        "${{coverage_files[@]}}",
    ):
        assert expected in coverage_one

    for expected in (
        "${{#metrics_files[@]}}",
        "${{metrics_files[0]}}",
        "${{metrics_files[@]}}",
    ):
        assert expected in coverage_two


def test_day_run_preserves_nonzero_workflow_exit_after_failure_marker() -> None:
    day_run = _read("bin/dy_run")
    non_dry_run_block = day_run.split('if [[ "$_is_dry_run" == "true" ]]; then', 1)[1]
    failure_marker_index = non_dry_run_block.index("daylily.failed_run")
    ret_capture_index = non_dry_run_block.index("ret_code=$?")

    assert ret_capture_index < failure_marker_index
    assert 'if [[ "$ret_code" -ne 0 ]]; then' in non_dry_run_block
    assert ") || echo" not in non_dry_run_block
    assert 'ret_code="$report_ret_code"' not in non_dry_run_block
    assert "preserving workflow rc=0" in non_dry_run_block
    assert "exit $ret_code" in day_run


def test_day_run_exports_active_conda_executable_for_snakemake_child_shells() -> None:
    day_run = _read("bin/dy_run")

    assert 'if [[ -n "${CONDA_EXE:-}" ]]; then' in day_run
    assert 'if [[ ! -x "$CONDA_EXE" ]]; then' in day_run
    assert 'export PATH="$PATH:$(dirname -- "$CONDA_EXE")"' in day_run


def test_day_run_failed_snakemake_writes_marker_and_exits_nonzero(
    tmp_path: Path,
) -> None:
    from analysis_fixture import write_inputs
    fakebin = tmp_path / "fakebin"
    fake_tmp = tmp_path / "daytmp"
    day_root = tmp_path / "daylily-omics-analysis"
    profile = day_root / "config/day_profiles/test"
    fakebin.mkdir()
    profile.mkdir(parents=True)
    inputs = write_inputs(day_root / "config/controller_analysis_units_inputs.json", ["HG002"])
    document = json.loads(inputs.read_text(encoding="utf-8"))
    document["settings"]["recipe_generation"] = "prodv3"
    inputs.write_text(json.dumps(document), encoding="utf-8")
    (day_root / "config/analysis_input_migration_provenance.json").write_text(
        json.dumps({"fields": []}), encoding="utf-8",
    )
    for layer in (
        "global.yaml", "global_AWSPC.yaml", "supporting_files/hg38_supporting_files.yaml",
        "day_profiles/prodv3_defaults.yaml", "day_profiles/prodv3_alignment.yaml",
        "prodv3_sentieon.yaml", "prodv3_cpu_tools.yaml",
    ):
        layer_path = day_root / "config" / layer
        layer_path.parent.mkdir(parents=True, exist_ok=True)
        layer_path.write_text("{}\n", encoding="utf-8")
    for git_args in (
        ["init", "-q", "-b", "fixture"],
        ["-c", "user.email=test@example.invalid", "-c", "user.name=Test", "commit", "-qm", "Fixture", "--allow-empty"],
        ["-c", "user.email=test@example.invalid", "-c", "user.name=Test", "tag", "-a", "1.0.0", "-m", "Fixture"],
    ):
        subprocess.run(["git", *git_args], cwd=day_root, check=True)
    (day_root / "bin").symlink_to(REPO_ROOT / "bin", target_is_directory=True)
    (day_root / "workflow").symlink_to(REPO_ROOT / "workflow", target_is_directory=True)

    (fakebin / "yq").write_text(
        '#!/usr/bin/env bash\nprintf "%s\\n" "$DAY_TEST_TMPDIR"\n',
        encoding="utf-8",
    )
    (fakebin / "mmdc").write_text(
        """#!/usr/bin/env bash
out=""
while [[ "$#" -gt 0 ]]; do
    case "$1" in
        -o) out="$2"; shift 2 ;;
        *) shift ;;
    esac
done
printf '%s\\n' '%PDF-1.4 test' > "$out"
""",
        encoding="utf-8",
    )
    (fakebin / "snakemake").write_text(
        """#!/usr/bin/env bash
for arg in "$@"; do
    if [[ "$arg" == "--unlock" ]]; then
        exit 0
    fi
done
exit 17
""",
        encoding="utf-8",
    )
    (fakebin / "yq").chmod(0o755)
    (fakebin / "mmdc").chmod(0o755)
    (fakebin / "snakemake").chmod(0o755)

    (profile / "profile_env.bash").write_text(
        """colr() { printf '%s\\n' "$1" >&2; }
DY_WT0=
DY_WB0=
DY_WS1=
DY_IT0=
DY_IB0=
DY_IS1=
DY_IB0=
DY_IS0=
""",
        encoding="utf-8",
    )
    (profile / "rule_config.yaml").write_text("{}\n", encoding="utf-8")
    (profile / "config.yaml").write_text("{}\n", encoding="utf-8")

    env = {
        **os.environ,
        "PATH": f"{fakebin}:{os.environ['PATH']}",
        "DAY_ROOT": str(day_root),
        "DAY_PROFILE": "test",
        "DAY_BIOME": "AWSPC",
        "DAY_PROFILE_DIR": str(profile),
        "DAY_GENOME_BUILD": "hg38",
        "DAY_TEST_TMPDIR": str(fake_tmp),
        "DAYOA_PIPELINE_REPORT_INTERVAL_SECONDS": "1",
        "PYTHONPATH": f"{REPO_ROOT}:{os.environ.get('PYTHONPATH', '')}",
    }

    result = subprocess.run(
        [
            "bash",
            str(REPO_ROOT / "bin/dy_run"),
            "--inputs-json", str(inputs), "produce_failure",
            *DISABLE_DEFAULT_WORKFLOW_ARTIFACTS,
        ],
        cwd=day_root,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 17, result.stderr
    assert (day_root / "daylily.failed_run").read_text(encoding="utf-8").strip()
    assert not (day_root / "daylily.successful_run").exists()
    assert (day_root / "pipeline_details.md").is_file()
    assert (day_root / "pipeline_workflow_planned.mmd").is_file()
    assert (day_root / "pipeline_workflow_planned.pdf").is_file()


def test_dyoainit_budget_and_optional_variable_contracts() -> None:
    dyoainit = _read("dyoainit")

    assert 'if [[ "$SKIP_CLUSTER_BUDGET_CHECK" == true' in dyoainit
    assert 'export DYEC_CLUSTER_BUDGET_LIMIT="NA"' in dyoainit
    assert 'export DYEC_CLUSTER_BUDGET_USED="NA"' in dyoainit
    assert 'export DYEC_CLUSTER_BUDGET_PERCENT_USED="NA"' in dyoainit
    assert 'export AWS_ACCOUNT_ID="NA"' in dyoainit
    assert "--cluster-budget-name" in dyoainit
    assert "--cost-center" in dyoainit
    assert "--skip-cluster-budget-check" in dyoainit
    assert "--strict-cluster-budget-check" in dyoainit
    assert "DYEC_COST_CONTEXT_SHA256" in dyoainit
    assert 'if [[ -n "$cluster_budget_arg" && -n "$canonical_budget_env"' in dyoainit
    assert "--skip-project-check" not in dyoainit
    assert "SKIP_PROJECT_CHECK" not in dyoainit
    assert "export DAY_PROJECT" not in dyoainit
    assert "export TOTAL_BUDGET" not in dyoainit
    assert "export USED_BUDGET" not in dyoainit
    assert "export PERCENT_USED" not in dyoainit
    assert "unset PROJECT DAY_PROJECT DAYLILY_COST_CENTER" in dyoainit
    assert "unset TOTAL_BUDGET USED_BUDGET PERCENT_USED" in dyoainit
    assert '"${DAY_PASS_ON_BUDGET_EXCEEDED:-}" == "true"' in dyoainit
    assert "explicit warning-only override is active" in dyoainit
    assert "bc -l" not in dyoainit
    assert "DEFAULTING TO PROJECT=daylily-global" not in dyoainit
    assert "Using cluster identity" not in dyoainit
    assert (
        "--cluster-budget-name or DYEC_CLUSTER_BUDGET_NAME is required on a remote headnode"
        in dyoainit
    )

    assert "cluster_config_tag_value()" in dyoainit
    assert "aws-parallelcluster-enforce-budget" in dyoainit
    assert "skipping cluster-budget validation" in dyoainit
    assert dyoainit.index(
        'if [[ "$SKIP_CLUSTER_BUDGET_CHECK" == false || "$STRICT_CLUSTER_BUDGET_CHECK" == true ]]; then'
    ) < dyoainit.index("aws sts get-caller-identity")

    assert "day_current_user()" in dyoainit
    assert "id -un" in dyoainit
    assert 'DAY_USER="$(day_current_user)"' in dyoainit
    assert 'export USER="${USER:-$DAY_USER}"' in dyoainit
    assert "${BASH_SOURCE[0]:-}" in dyoainit
    assert "${2:-}" in dyoainit
    assert "${USER:-}" in dyoainit
    assert "${PS1:-}" in dyoainit
    assert "${SHELL:-}" in dyoainit
    assert "${1:-}" in dyoainit
    assert 'alias dy-h="bin/dy_run --help"' in dyoainit
    assert 'alias dy-h="echo hello"' not in dyoainit


def test_shell_wrappers_do_not_reference_deprecated_network_overlay() -> None:
    forbidden = (
        "tail" + "scale",
        "headnode-" + "authkey",
        "dayec-headnode-" + "tail",
        "pkgs." + "tail" + "scale" + ".com",
    )

    for path in (
        "dyoainit",
        "bin/day_activate",
        "bin/dy_run",
        "bin/augment_setup_and_run_dayoa.bash",
    ):
        text = _read(path).lower()
        for token in forbidden:
            assert token not in text, path


def test_dayoa_environment_declares_install_without_runtime_repair() -> None:
    day_yaml = _read("config/day/day.yaml")
    contract = _read("config/day/day_env_contract.sh")
    installer = _read("config/day/day_env_installer.sh")
    dyoainit = _read("dyoainit")

    assert "  - nodejs=22.23.1\n" in day_yaml
    assert "  - nodejs\n" not in day_yaml
    assert 'DAYOA_NODEJS_VERSION="22.23.1"' in contract
    assert 'DAYOA_MERMAID_CLI_VERSION="11.15.0"' in contract
    assert (
        'DAYOA_MERMAID_CLI_PACKAGE="@mermaid-js/mermaid-cli@$DAYOA_MERMAID_CLI_VERSION"'
        in contract
    )
    assert 'DAYOA_PUPPETEER_VERSION="24.43.1"' in contract
    assert 'DAYOA_MERMAID_HEADLESS_SHELL_VERSION="148.0.7778.97"' in contract
    assert "chrome-headless-shell-linux64/chrome-headless-shell" in contract
    assert "dayoa_mermaid_readiness_marker_path" not in contract
    assert "dayoa_mermaid_runtime_ready" not in contract
    assert "dayoa_export_mermaid_browser()" in contract
    assert 'source "$DAYOA_ENV_CONTRACT"' in installer
    assert 'nodejs=$DAYOA_NODEJS_VERSION' not in installer
    assert 'mermaid_npm_source_dir="$SCRIPT_DIR/npm/mermaid-cli"' in installer
    assert '"$mermaid_npm_source_dir/package-lock.json"' in installer
    assert 'PUPPETEER_SKIP_DOWNLOAD=true "$CONDA_PREFIX/bin/npm" ci --prefix "$mermaid_install_root"' in installer
    assert "npm install --global" not in installer
    assert 'mermaid_cli="$mermaid_install_root/node_modules/.bin/mmdc"' in installer
    assert 'ln -s "$mermaid_cli" "$CONDA_PREFIX/bin/mmdc"' in installer
    assert '"$CONDA_PREFIX/bin/mmdc" --version' not in installer
    assert (
        'mermaid_browsers_cli="$mermaid_install_root/node_modules/.bin/browsers"'
        in installer
    )
    assert (
        'install "chrome-headless-shell@$DAYOA_MERMAID_HEADLESS_SHELL_VERSION"'
        in installer
    )
    assert "mmdc PDF smoke" not in installer
    assert "pdf_smoke=passed" not in installer
    assert "DAYOA environment already exists; no runtime rebuild will be performed." in installer
    assert 'source "$DAYOA_ENV_CONTRACT"' in dyoainit
    assert "dayoa_mermaid_runtime_ready" not in dyoainit
    assert "DAYOA Mermaid readiness" not in dyoainit
    assert "DAYOA environment already exists; activating without rebuilding its runtime." in dyoainit
    assert "dayoa_export_mermaid_browser || {" in dyoainit


def test_dayoa_mermaid_npm_lock_pins_the_complete_runtime() -> None:
    package = json.loads(_read("config/day/npm/mermaid-cli/package.json"))
    lock = json.loads(_read("config/day/npm/mermaid-cli/package-lock.json"))

    expected = {
        "@mermaid-js/mermaid-cli": "11.15.0",
        "@puppeteer/browsers": "2.13.2",
        "puppeteer": "24.43.1",
    }
    assert package["private"] is True
    assert package["engines"] == {"node": "22.23.1"}
    assert package["dependencies"] == expected
    assert lock["lockfileVersion"] == 3
    assert lock["packages"][""]["dependencies"] == expected
    assert lock["packages"]["node_modules/@mermaid-js/mermaid-cli"]["version"] == "11.15.0"
    assert lock["packages"]["node_modules/@puppeteer/browsers"]["version"] == "2.13.2"
    assert lock["packages"]["node_modules/puppeteer"]["version"] == "24.43.1"
    assert lock["packages"]["node_modules/puppeteer-core"]["version"] == "24.43.1"


def test_dayoa_mermaid_runtime_contract_exports_declared_browser_path_without_probe(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    contract = REPO_ROOT / "config" / "day" / "day_env_contract.sh"
    expected_browser = (
        home
        / ".cache"
        / "puppeteer"
        / "chrome-headless-shell"
        / "linux-148.0.7778.97"
        / "chrome-headless-shell-linux64"
        / "chrome-headless-shell"
    )
    env = os.environ.copy()
    env.update({"HOME": str(home)})
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; dayoa_export_mermaid_browser; printf "%s" "$PUPPETEER_EXECUTABLE_PATH"',
            "bash",
            str(contract),
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.stdout == str(expected_browser)
    assert not home.exists()

def test_dayoa_environment_pins_retry_aware_snakemake_release() -> None:
    day_yaml = _read("config/day/day.yaml")

    assert (
        "git+https://github.com/Daylily-Informatics/snakemake.git@7.25.115"
        in day_yaml
    )
    assert "snakemake.git@7.25.0a113" not in day_yaml


def test_mmdc_is_not_called_inside_snakemake_rules() -> None:
    rule_hits = []
    for path in (REPO_ROOT / "workflow" / "rules").rglob("*.smk"):
        if "mmdc" in path.read_text(encoding="utf-8"):
            rule_hits.append(path.relative_to(REPO_ROOT).as_posix())

    assert rule_hits == []
    assert "python -m daylily_omics_analysis.pipeline_reports" in _read("bin/dy_run")
    assert 'pdf_path = output_dir / f"pipeline_workflow_{suffix}.pdf"' in _read(
        "daylily_omics_analysis/pipeline_reports.py"
    )


def test_mac_local_activation_contracts() -> None:
    dyoainit = _read("dyoainit")
    day_activate = _read("bin/day_activate")
    local_profile_info = _read("config/day_profiles/local/templates/profile.info")
    local_profile_env = _read("config/day_profiles/local/templates/profile_env.bash")
    profile_warn = _read("bin/util/profile_freshness_warn.bash")

    assert "DAYOA_MAC_LOCAL=false" in dyoainit
    assert 'region="local-mac"' in dyoainit
    assert "macOS local mode requires the DAY-EC or DAYOA conda environment" in dyoainit
    assert "macOS local mode requires the DAYOA conda environment" in dyoainit
    assert "macOS local mode: using conda environment DAYOA." in dyoainit
    assert "source config/day/day_env_installer.sh DAYOA" in dyoainit

    assert (
        'if [[ "${DAY_BIOME:-}" == "MAC" && "$dayp" != "local" ]]; then' in day_activate
    )
    assert 'target_conda_env="DAYOA"' in day_activate
    assert 'target_conda_env="DAY-EC"' not in day_activate
    assert "macOS local mode: using DAYOA while reinitializing DayOA." in day_activate

    assert (
        "env_script:config/day_profiles/local/templates/profile_env.bash"
        in local_profile_info
    )
    assert 'if [[ "${DAY_BIOME:-}" == "MAC" ]]; then' in local_profile_env
    assert "DAYOA_MAC_STATE_DIR" in local_profile_env
    assert "dayoa_sed_inplace()" in profile_warn
    assert 'sed -i.bak "$sed_expr" "$target_file"' in profile_warn
    assert 'find "$profile_dir" -mindepth 1 -maxdepth 1' in profile_warn
    assert "rm $profile_dir/*" not in profile_warn
    assert "touch $profile_dir/*" not in profile_warn


def test_sentieon_license_contracts_fail_hard_without_explicit_config() -> None:
    dyoainit = _read("dyoainit")
    day_activate = _read("bin/day_activate")
    global_config = _read("config/daylily_cli_global.yaml")
    endpoint_helper = _read("bin/util/sentieon_license_endpoint.bash")

    for shell_source in (dyoainit, day_activate):
        assert 'find "$sentieon_license_dir"' not in shell_source
        assert "auto assigning a detected Sentieon license" not in shell_source
        assert "ls /fsx/references/runtime_assets/cached_envs/*lic" not in shell_source
        assert "sentieon_license_endpoint.bash" in shell_source
        assert "dayoa_resolve_sentieon_license_endpoint" in shell_source
        assert "return 3" in shell_source

    assert "sentieon_lic_path" not in global_config
    assert "sentieon_license:" in global_config
    assert "mode: server" in global_config
    assert 'endpoint: ""' in global_config
    assert "SENTIEON_LICENSE file paths are no longer supported" in endpoint_helper
    assert "legacy daylily.sentieon_lic_path is not supported" in endpoint_helper
    assert 'dayoa_validate_sentieon_license_endpoint "$endpoint"' in endpoint_helper
    assert "inherited SENTIEON_LICENSE does not match" in endpoint_helper


def test_shell_wrappers_have_valid_bash_syntax() -> None:
    for path in (
        "bin/dy_run",
        "bin/day_activate",
        "bin/util/profile_freshness_warn.bash",
        "bin/util/sentieon_license_endpoint.bash",
        "dyoainit",
    ):
        subprocess.run(["bash", "-n", path], cwd=REPO_ROOT, check=True)
