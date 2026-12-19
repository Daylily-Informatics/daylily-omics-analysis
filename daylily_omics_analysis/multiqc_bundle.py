"""Materialize native MultiQC .18 offline bundles without losing relative links."""

import base64
import gzip
import json
import re
from pathlib import Path


PAGE_DATA = re.compile(
    r'(window\.MQCPageData=JSON\.parse\(pako\.inflate\(Uint8Array\.from\(atob\(")'
    r'([A-Za-z0-9+/=]+)'
    r'("\),c=>c\.charCodeAt\(0\)\),\{to:\x27string\x27\}\)\);\s*)'
)


def load_bundle(html: Path):
    manifest_path = html.with_suffix(".bundle.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest["schema_version"] != "multiqc-paginated-v1" or manifest["entry"] != html.name:
        raise ValueError(f"Not the declared MultiQC paginated bundle: {manifest_path}")
    for relative in [manifest["manifest_path"], *(item["path"] for item in manifest["files"])]:
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise ValueError(f"Unsafe report bundle member: {relative}")
        (html.parent / path).resolve(strict=True).relative_to(html.parent.resolve())
    return manifest_path, manifest


def refresh_bundle(html: Path):
    """Update owning manifest after rebasing its report-relative links."""
    manifest_path, manifest = load_bundle(html)
    for item in manifest["files"]:
        source = html.parent / item["path"]
        item["bytes"] = source.stat().st_size
        item["sha256"] = None
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def report_text_members(html: Path):
    """Presentation files in the native report bundle."""
    manifest_path, manifest = load_bundle(html)
    yield manifest_path
    for item in manifest["files"]:
        relative = Path(item["path"])
        if (relative.suffix == ".html" or relative.name == "presentation.js"
                or (relative.suffix == ".js" and relative.parent.name == "data")):
            yield html.parent / relative


def read_report_text(path: Path):
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".js" and path.parent.name == "data":
        match = PAGE_DATA.fullmatch(text)
        if match is None:
            raise ValueError(f"Unrecognized MultiQC .18 page payload: {path}")
        return gzip.decompress(base64.b64decode(match[2])).decode("utf-8")
    return text


def write_report_text(path: Path, text: str):
    if path.suffix == ".js" and path.parent.name == "data":
        match = PAGE_DATA.fullmatch(path.read_text(encoding="utf-8"))
        if match is None:
            raise ValueError(f"Unrecognized MultiQC .18 page payload: {path}")
        packed = base64.b64encode(gzip.compress(text.encode("utf-8"), mtime=0)).decode("ascii")
        text = match[1] + packed + match[3]
    path.write_text(text, encoding="utf-8")


def copy_bundle(source_html: Path, destination_html: Path, *, copy_file,
                reference_unchanged=False):
    """Copy all native members, rebasing only filename-dependent report links.

    Packaging renames an AU report to the external sample ID. Update its HTML
    links and manifest paths, not sample labels, measurements or compressed data.
    Return source/destination pairs for the existing package artifact inventory.
    With reference_unchanged, only rebased members and the updated bundle
    manifest are written. Logical assets become portable at materialization;
    source_html remains the usable native report entry point.
    """
    manifest_path, manifest = load_bundle(source_html)
    replacements = {
        source_html.name: destination_html.name,
        source_html.stem + ".bundle.json": destination_html.stem + ".bundle.json",
        source_html.stem + "_files": destination_html.stem + "_files",
        source_html.stem + "_data": destination_html.stem + "_data",
        source_html.stem + "_plots": destination_html.stem + "_plots",
    }

    def renamed(text):
        for original, replacement in replacements.items():
            text = text.replace(original, replacement)
        return text

    def remap(value):
        if isinstance(value, str):
            return renamed(value)
        if isinstance(value, list):
            return [remap(item) for item in value]
        if isinstance(value, dict):
            return {key: remap(item) for key, item in value.items()}
        return value

    def runtime_links(value):
        # Preserve canonical configuration and command strings verbatim. Only
        # report-relative links and the typed runtime explorer binding move.
        if isinstance(value, dict):
            mapped = {key: runtime_links(item) for key, item in value.items()}
            if value.get("schema_version") == "dayoa.runtime_benchmark_cost.v1":
                mapped["explorer"] = remap(value["explorer"])
            return mapped
        if isinstance(value, list):
            return [runtime_links(item) for item in value]
        if isinstance(value, str):
            return re.sub(
                r'((?:href|data-mqc-report-relative)=")([^"<>]+)(")',
                lambda match: match[1] + renamed(match[2]) + match[3], value,
            )
        return value

    copied = []
    for item in manifest["files"]:
        source = source_html.parent / item["path"]
        destination = destination_html.parent / renamed(item["path"])
        destination.parent.mkdir(parents=True, exist_ok=True)
        changed = False
        replacement_text = None
        report_payload = False
        if (source.suffix == ".html" or source.name == "presentation.js") and source_html.name != destination_html.name:
            text = source.read_text(encoding="utf-8")
            replacement = renamed(text)
            changed = replacement != text
            if changed:
                replacement_text = replacement
        elif source_html.name != destination_html.name and (
                source.suffix == ".json" or (source.suffix == ".js" and source.parent.name == "data")):
            text = read_report_text(source)
            original = json.loads(text)
            replacement = runtime_links(original)
            changed = replacement != original
            if changed:
                replacement_text = json.dumps(replacement, ensure_ascii=False)
                report_payload = True
        if changed or not reference_unchanged:
            copy_file(source, destination)
        if changed:
            if report_payload:
                write_report_text(destination, replacement_text)
            else:
                destination.write_text(replacement_text, encoding="utf-8")
        copied.append((source, destination, changed))
    destination_manifest = destination_html.with_suffix(".bundle.json")
    mapped = remap(manifest)
    if reference_unchanged:
        # The owning source manifest supplies unchanged member sizes. Rebased
        # members are new local files; no missing logical asset is probed.
        for item, (_, destination, changed) in zip(mapped["files"], copied):
            if changed:
                item["bytes"] = destination.stat().st_size
            item["sha256"] = None
    destination_manifest.write_text(json.dumps(mapped, indent=2) + "\n", encoding="utf-8")
    if not reference_unchanged:
        refresh_bundle(destination_html)
    copied.append((manifest_path, destination_manifest,
                   reference_unchanged or source_html.name != destination_html.name))
    return copied
