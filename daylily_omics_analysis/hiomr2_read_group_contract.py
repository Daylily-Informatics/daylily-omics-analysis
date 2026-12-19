"""Final HIOMR2 read-group identity contract.

HIOMR2 consumes one short-read CRAM and one long-read CRAM for a resolved
analysis unit.  Both must identify the same analysis unit through ``SM`` while
using modality-specific ``ID`` values.  This module owns that small, explicit
contract so source alignment, aligned-input normalization, and Sentieon caller
validation cannot drift apart.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Literal, Sequence


class Hiomr2ReadGroupContractError(ValueError):
    """Raised when a HIOMR2 read-group identity contract is not exact."""


Modality = Literal["sr", "lr"]

_SAFE_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_MISSING_LIBRARY_EUIDS = frozenset({"", "na", "<na>", "none", "null", "nan"})


@dataclass(frozen=True)
class Hiomr2ReadGroup:
    """A parsed SAM ``@RG`` record, retaining only contract-relevant tags."""

    identifier: str
    sample: str | None
    library: str | None
    platform: str | None
    long_read: str | None
    raw: str


def _require_safe_identifier(value: object, label: str) -> str:
    rendered = str(value or "").strip()
    if not rendered:
        raise Hiomr2ReadGroupContractError(f"{label} is required")
    if _SAFE_IDENTIFIER.fullmatch(rendered) is None:
        raise Hiomr2ReadGroupContractError(
            f"{label} must be a safe identifier, not {rendered!r}"
        )
    return rendered


def normalise_analysis_unit_id(value: object) -> str:
    """Return the supplied runtime AU unchanged after exact safety validation."""

    return _require_safe_identifier(value, "analysis-unit identifier")


def normalise_library_euid(value: object) -> str:
    """Return a role-specific library EUID or the explicit SAM value ``na``."""

    rendered = str(value or "").strip()
    if rendered.lower() in _MISSING_LIBRARY_EUIDS:
        return "na"
    return _require_safe_identifier(rendered, "library EUID")


def _require_modality(value: object) -> Modality:
    rendered = str(value).strip().lower()
    if rendered not in {"sr", "lr"}:
        raise Hiomr2ReadGroupContractError(
            f"unsupported HIOMR2 read-group modality {value!r}; expected sr or lr"
        )
    return rendered  # type: ignore[return-value]


def expected_read_group(
    *, analysis_unit_id: object, modality: Modality, library_euid: object
) -> Hiomr2ReadGroup:
    """Build one exact, modality-specific HIOMR2 final read group."""

    analysis_unit = normalise_analysis_unit_id(analysis_unit_id)
    normalized_modality = _require_modality(modality)
    library = normalise_library_euid(library_euid)
    if normalized_modality == "sr":
        identifier = f"{analysis_unit}-sr"
        platform = "ILLUMINA"
        long_read = None
    else:
        identifier = f"{analysis_unit}-lr"
        platform = "ONT"
        long_read = "1"
    raw = render_read_group(
        analysis_unit_id=analysis_unit,
        modality=normalized_modality,
        library_euid=library,
    )
    return Hiomr2ReadGroup(
        identifier=identifier,
        sample=analysis_unit,
        library=library,
        platform=platform,
        long_read=long_read,
        raw=raw,
    )


def render_read_group(
    *, analysis_unit_id: object, modality: Modality, library_euid: object
) -> str:
    """Render the exact SAM ``@RG`` line for one HIOMR2 final alignment."""

    analysis_unit = normalise_analysis_unit_id(analysis_unit_id)
    normalized_modality = _require_modality(modality)
    library = normalise_library_euid(library_euid)
    if normalized_modality == "sr":
        fields = (
            "@RG",
            f"ID:{analysis_unit}-sr",
            f"SM:{analysis_unit}",
            f"LB:{library}",
            "PL:ILLUMINA",
        )
    else:
        fields = (
            "@RG",
            f"ID:{analysis_unit}-lr",
            f"SM:{analysis_unit}",
            f"LB:{library}",
            "PL:ONT",
            "LR:1",
        )
    return "\t".join(fields)


def render_cli_read_group(
    *, analysis_unit_id: object, modality: Modality, library_euid: object
) -> str:
    """Render the HIOMR-style escaped-tab payload required by aligner -R."""

    return render_read_group(
        analysis_unit_id=analysis_unit_id,
        modality=modality,
        library_euid=library_euid,
    ).replace("\t", r"\t")


def parse_read_groups(header_lines: Iterable[str]) -> tuple[Hiomr2ReadGroup, ...]:
    """Parse source or final ``@RG`` records without guessing missing values."""

    groups: list[Hiomr2ReadGroup] = []
    seen_ids: set[str] = set()
    for raw_line in header_lines:
        raw = str(raw_line).rstrip("\r\n")
        if not raw.startswith("@RG"):
            continue
        fields = raw.split("\t")
        if fields[0] != "@RG" or len(fields) < 2:
            raise Hiomr2ReadGroupContractError(f"malformed @RG record: {raw!r}")
        tags: dict[str, str] = {}
        for field in fields[1:]:
            if ":" not in field:
                raise Hiomr2ReadGroupContractError(f"malformed @RG tag: {field!r}")
            key, tag_value = field.split(":", 1)
            if not key or not tag_value or key in tags:
                raise Hiomr2ReadGroupContractError(f"malformed @RG tag: {field!r}")
            if any(character in tag_value for character in ("\t", "\n", "\r", "\x00")):
                raise Hiomr2ReadGroupContractError(f"unsafe @RG tag: {field!r}")
            tags[key] = tag_value
        identifier = tags.get("ID")
        if identifier is None:
            raise Hiomr2ReadGroupContractError("@RG ID is required")
        if identifier in seen_ids:
            raise Hiomr2ReadGroupContractError(f"duplicate @RG ID: {identifier!r}")
        seen_ids.add(identifier)
        groups.append(
            Hiomr2ReadGroup(
                identifier=identifier,
                sample=tags.get("SM"),
                library=tags.get("LB"),
                platform=tags.get("PL"),
                long_read=tags.get("LR"),
                raw=raw,
            )
        )
    if not groups:
        raise Hiomr2ReadGroupContractError("alignment contains no @RG records")
    return tuple(groups)


def validate_final_read_groups(
    groups: Iterable[Hiomr2ReadGroup],
    *,
    analysis_unit_id: object,
    modality: Modality,
    library_euid: object,
) -> Hiomr2ReadGroup:
    """Require exactly one final read group and every HIOMR2 contract field."""

    observed = tuple(groups)
    normalized_modality = _require_modality(modality)
    expected = expected_read_group(
        analysis_unit_id=analysis_unit_id,
        modality=normalized_modality,
        library_euid=library_euid,
    )
    if len(observed) != 1:
        raise Hiomr2ReadGroupContractError(
            f"HIOMR2 {normalized_modality} alignment must contain exactly one @RG "
            f"record; observed {len(observed)}"
        )
    group = observed[0]
    mismatches: list[str] = []
    for field, actual, required in (
        ("ID", group.identifier, expected.identifier),
        ("SM", group.sample, expected.sample),
        ("LB", group.library, expected.library),
        ("PL", group.platform, expected.platform),
        ("LR", group.long_read, expected.long_read),
    ):
        if actual != required:
            mismatches.append(f"{field}={actual!r} (expected {required!r})")
    if mismatches:
        raise Hiomr2ReadGroupContractError(
            f"HIOMR2 {normalized_modality} @RG contract mismatch: "
            + "; ".join(mismatches)
        )
    return group


def validate_final_read_group_header(
    header_lines: Iterable[str],
    *,
    analysis_unit_id: object,
    modality: Modality,
    library_euid: object,
) -> Hiomr2ReadGroup:
    """Parse and validate a final CRAM/BAM header's sole HIOMR2 read group."""

    return validate_final_read_groups(
        parse_read_groups(header_lines),
        analysis_unit_id=analysis_unit_id,
        modality=modality,
        library_euid=library_euid,
    )


def replacement_payload(
    *, analysis_unit_id: object, modality: Modality, library_euid: object
) -> str:
    """Return a literal Sentieon ``--replace_rg`` payload for the final group."""

    expected = expected_read_group(
        analysis_unit_id=analysis_unit_id,
        modality=modality,
        library_euid=library_euid,
    )
    return f"{expected.identifier}=" + expected.raw.removeprefix("@RG\t")


def _header_lines(path: Path) -> list[str]:
    if not path.is_file():
        raise Hiomr2ReadGroupContractError(f"header file does not exist: {path}")
    return path.read_text(encoding="utf-8").splitlines()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    validate = subparsers.add_parser(
        "validate-header", help="require the exact final HIOMR2 @RG header contract"
    )
    validate.add_argument("--header", type=Path, required=True)
    validate.add_argument("--analysis-unit", required=True)
    validate.add_argument("--modality", choices=("sr", "lr"), required=True)
    validate.add_argument("--library-euid", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "validate-header":
        validate_final_read_group_header(
            _header_lines(args.header),
            analysis_unit_id=args.analysis_unit,
            modality=args.modality,
            library_euid=args.library_euid,
        )
        return 0
    raise AssertionError(f"unhandled command: {args.command}")


if __name__ == "__main__":  # pragma: no cover - command-line entry point
    raise SystemExit(main())
