"""DayOA's narrow compatibility entry point for pinned ``sentieon-cli``.

Sentieon CLI 1.6.3 preserves source read-group IDs when ``--rgsm`` rewrites
hybrid SR and LR read groups. If both modalities contain the same source ID,
the Sentieon driver sees one ID with conflicting ``LR`` attributes and rejects
otherwise valid inputs. DayOA namespaces only the replacement IDs; the
source-to-replacement mapping and the exact sample ``SM`` remain unchanged.
"""

from __future__ import annotations

import importlib.metadata
import sys
from collections.abc import Sequence
from typing import Any


SUPPORTED_SENTIEON_CLI_VERSION = "1.6.3"


def _normalize_exit_code(result: object) -> int:
    return 0 if result is None else int(result)


def _namespace_replacement(specification: str, modality: str) -> str:
    """Namespace the replacement-side RG ID while preserving its source ID."""

    if modality not in {"LR", "SR"}:
        raise RuntimeError(f"unsupported hybrid read-group modality: {modality!r}")
    try:
        source_id, replacement = specification.split("=", 1)
    except ValueError as exc:
        raise RuntimeError(
            f"malformed sentieon-cli read-group replacement: {specification!r}"
        ) from exc
    fields = replacement.split(r"\t")
    if not source_id or not fields or fields[0] != f"ID:{source_id}":
        raise RuntimeError(
            "sentieon-cli read-group replacement does not preserve its source ID: "
            f"{specification!r}"
        )
    fields[0] = f"ID:{modality}-{source_id}"
    return f"{source_id}=" + r"\t".join(fields)


def _namespace_replacements(
    per_alignment: Sequence[Sequence[str]], modality: str
) -> list[list[str]]:
    return [
        [_namespace_replacement(specification, modality) for specification in group]
        for group in per_alignment
    ]


def _patch_hybrid_read_group_ids() -> None:
    observed_version = importlib.metadata.version("sentieon-cli")
    if observed_version != SUPPORTED_SENTIEON_CLI_VERSION:
        raise RuntimeError(
            "DayOA's hybrid read-group compatibility patch supports only "
            f"sentieon-cli {SUPPORTED_SENTIEON_CLI_VERSION}; observed "
            f"{observed_version}"
        )

    from sentieon_cli import dnascope_hybrid

    rg_info = dnascope_hybrid.RgInfo
    if getattr(rg_info, "_dayoa_modality_namespaced", False):
        return
    original_init = rg_info.__init__

    def patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        lr_replacements, sr_replacements = self.replace_rg_args
        self.replace_rg_args = (
            _namespace_replacements(lr_replacements, "LR"),
            _namespace_replacements(sr_replacements, "SR"),
        )

    rg_info.__init__ = patched_init
    rg_info._dayoa_modality_namespaced = True


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["dnascope-hybrid"]:
        _patch_hybrid_read_group_ids()

    from sentieon_cli import main as sentieon_main

    if argv is None:
        return _normalize_exit_code(sentieon_main())
    previous = sys.argv
    try:
        sys.argv = [previous[0], *arguments]
        return _normalize_exit_code(sentieon_main())
    finally:
        sys.argv = previous


if __name__ == "__main__":
    raise SystemExit(main())
