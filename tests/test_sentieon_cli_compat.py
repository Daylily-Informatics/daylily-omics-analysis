from __future__ import annotations

import sys
from types import ModuleType

import pytest

from daylily_omics_analysis import sentieon_cli_compat as compat


def test_hybrid_read_group_ids_are_namespaced_by_modality() -> None:
    source_id = "shared-source-rg"
    lr = compat._namespace_replacements(
        [[f"{source_id}=ID:{source_id}\\tSM:ANALYSIS-UNIT\\tLR:1"]], "LR"
    )
    sr = compat._namespace_replacements(
        [[f"{source_id}=ID:{source_id}\\tSM:ANALYSIS-UNIT"]], "SR"
    )

    assert lr == [
        [f"{source_id}=ID:LR-{source_id}\\tSM:ANALYSIS-UNIT\\tLR:1"]
    ]
    assert sr == [[f"{source_id}=ID:SR-{source_id}\\tSM:ANALYSIS-UNIT"]]
    assert "SM:ANALYSIS-UNIT" in lr[0][0]
    assert "SM:ANALYSIS-UNIT" in sr[0][0]
    assert lr[0][0] != sr[0][0]


@pytest.mark.parametrize(
    "specification",
    ["", "missing-equals", "source=ID:other\\tSM:SAMPLE"],
)
def test_hybrid_read_group_namespacing_rejects_malformed_mappings(
    specification: str,
) -> None:
    with pytest.raises(RuntimeError, match="read-group replacement"):
        compat._namespace_replacement(specification, "LR")


def test_hybrid_read_group_namespacing_rejects_unknown_modality() -> None:
    with pytest.raises(RuntimeError, match="unsupported.*modality"):
        compat._namespace_replacement("rg=ID:rg\\tSM:SAMPLE", "HYBRID")


@pytest.mark.parametrize(("result", "expected"), [(None, 0), (0, 0), (7, 7)])
def test_main_normalizes_sentieon_return_code_and_restores_argv(
    monkeypatch: pytest.MonkeyPatch,
    result: int | None,
    expected: int,
) -> None:
    fake_sentieon_cli = ModuleType("sentieon_cli")
    fake_sentieon_cli.main = lambda: result  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentieon_cli", fake_sentieon_cli)
    original_argv = sys.argv

    assert compat.main(["other-command", "--flag"]) == expected
    assert sys.argv is original_argv


def test_main_without_explicit_argv_treats_none_as_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_sentieon_cli = ModuleType("sentieon_cli")
    fake_sentieon_cli.main = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentieon_cli", fake_sentieon_cli)
    monkeypatch.setattr(sys, "argv", ["dayoa_hiomrs_sentieon_cli", "other-command"])

    assert compat.main() == 0
