"""Independent package inputs: originals are opened only for reading."""

from contextlib import contextmanager
from pathlib import Path
import os
import shutil
import tempfile
import uuid
import json


def artifact_source(package_root, artifact):
    """Resolve a declared artifact without confusing provenance with location.

    Derivative rows retain their original source in provenance. Only the explicit
    native_reference mode makes that source the currently authoritative file.
    """
    package_root = Path(package_root).resolve()
    relative = Path(artifact["relative_path"])
    if relative.is_absolute() or ".." in relative.parts or str(relative) == ".":
        raise ValueError(f"invalid logical package path: {relative}")
    if artifact.get("materialization") == "native_reference":
        source = Path(artifact["source_path"])
        if not source.is_absolute():
            raise ValueError(f"native package source must be absolute: {source}")
        return source
    return package_root / relative


def artifact_index_relationships(rows):
    """Preserve logical data/index pairings, including shared native sources."""
    relationships = []
    for index in rows:
        suffix = next((s for s in (".tbi", ".csi", ".crai", ".bai")
                       if index["relative_path"].endswith(s)), None)
        if suffix is None:
            continue
        for data in rows:
            same_logical_file = data["relative_path"] == index["relative_path"][:-len(suffix)]
            same_native_file = (
                index.get("materialization") == "native_reference"
                and data.get("materialization") == "native_reference"
                and str(index["source_path"]) == str(data["source_path"]) + suffix
            )
            if same_logical_file or same_native_file:
                relationships.append({"index": index["relative_path"],
                                      "indexed_artifact": data["relative_path"],
                                      "format": suffix[1:]})
    return relationships


def package_source_files(manifest_path, payload=None):
    """Physical inputs explicitly owned or referenced by one completed package."""
    manifest_path = Path(manifest_path).resolve()
    if payload is None:
        payload = json.loads(manifest_path.read_text())
    if payload.get("materialization_mode") != "native_reference":
        raise ValueError("delivery materialization requires a native_reference package manifest")
    package_files = payload["package_files"]
    if not isinstance(package_files, list) or any(not isinstance(path, str) for path in package_files):
        raise ValueError("package_files must declare the package-owned physical members")
    owned = {row["relative_path"] for row in payload["artifacts"]
             if row.get("materialization") != "native_reference"}
    if owned - set(package_files):
        raise ValueError("package_files omits a declared derivative")
    if len(package_files) != len(set(package_files)):
        raise ValueError("package_files repeats a logical member")
    root = Path(payload["native_package_root"]).resolve() if "native_package_root" in payload else manifest_path.parent
    sources = {manifest_path}
    sources.update(artifact_source(root, {"relative_path": path}) for path in package_files)
    sources.update(artifact_source(root, row) for row in payload["artifacts"])
    return sorted(sources)


def _portable_manifest(payload):
    """Rebind declared file locations in copied manifests; preserve science and provenance."""
    payload = dict(payload)
    if "native_package_root" in payload:
        payload["source_native_package_root"] = payload.pop("native_package_root")
    if payload.get("materialization_mode") == "native_reference":
        payload["materialization_mode"] = "materialized"
    if isinstance(payload.get("artifacts"), list):
        rows = []
        for original in payload["artifacts"]:
            row = dict(original)
            if row.get("materialization") == "native_reference":
                row["materialization"] = "copy"
            if "view_requires_materialization" in row:
                row["view_requires_materialization"] = False
            rows.append(row)
        payload["artifacts"] = rows
        if "package_files" in payload:
            payload["package_files"] = sorted(set(payload["package_files"])
                                              | {row["relative_path"] for row in rows})
    return payload


def _copy_delivery_member(source, destination):
    # These existing manifest filenames carry current locations. Transform maps
    # and scientific JSON are provenance and remain byte-preserved copies.
    if destination.name in {"package_manifest.json", "batch_manifest.json",
                            "provider_neutral_artifact_manifest.json",
                            "external_registration_bundle.json"}:
        payload = _portable_manifest(json.loads(source.read_text()))
        encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        with destination.open("xb") as handle:
            handle.write(encoded)
        return len(encoded)
    copy_package_file(source, destination)
    return source.stat().st_size


def materialize_delivery(manifest_path, destination, *, work_root):
    """Create a portable delivery from the package's explicit logical inventory.

    Never move, modify or clean up native sources. The caller owns the new
    destination; existing nonempty destinations are rejected by publication.
    """
    manifest_path, destination = Path(manifest_path).resolve(), Path(destination).resolve()
    payload = json.loads(manifest_path.read_text())
    if payload.get("materialization_mode") != "native_reference":
        raise ValueError("delivery materialization requires a native_reference package manifest")
    package_root = Path(payload["native_package_root"]).resolve() if "native_package_root" in payload else manifest_path.parent
    if destination.is_relative_to(package_root) or package_root.is_relative_to(destination):
        raise ValueError("portable delivery must be outside its source package")
    rows = payload["artifacts"]
    declared = {row["relative_path"]: row for row in rows}
    if len(declared) != len(rows):
        raise ValueError("package manifest contains duplicate logical paths")
    sources = package_source_files(manifest_path, payload)
    if any(source.resolve().is_relative_to(destination) for source in sources):
        raise ValueError("portable delivery destination contains a source input")
    work_root = Path(work_root).resolve(strict=True)
    staging = work_root / f".{destination.name}.{uuid.uuid4().hex}.tmp"
    staging.mkdir(parents=True)
    try:
        # The producer's explicit inventory includes provenance and report
        # assets. Scheduler markers and unrelated neighboring files are not
        # delivery artifacts, and no tree walk is needed to discover members.
        inventory = {}
        for relative in payload["package_files"]:
            if relative in (manifest_path.name, "file_inventory.tsv"):
                continue
            source = artifact_source(package_root, {"relative_path": relative})
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            inventory[relative] = _copy_delivery_member(source, target)
        materialized = []
        for row in rows:
            updated = dict(row)
            if row.get("materialization") == "native_reference":
                source = artifact_source(package_root, row)
                target = staging / row["relative_path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                inventory[row["relative_path"]] = _copy_delivery_member(source, target)
                updated["materialization"] = "copy"
            if "view_requires_materialization" in updated:
                updated["view_requires_materialization"] = False
            updated["bytes"] = inventory[row["relative_path"]]
            materialized.append(updated)
        payload = _portable_manifest(payload)
        payload.update(materialization_mode="materialized", artifacts=materialized,
                       source_package_manifest=str(manifest_path),
                       package_files=sorted(set(payload["package_files"]) | set(declared)
                                            | {"file_inventory.tsv"}))
        if "artifact_bytes" in payload:
            payload["artifact_bytes"] = sum(row["bytes"] for row in materialized)
        manifest_text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        (staging / manifest_path.name).write_text(manifest_text)
        inventory[manifest_path.name] = len(manifest_text.encode("utf-8"))
        mirrored_manifest = "global/" + manifest_path.name
        if mirrored_manifest in payload["package_files"]:
            (staging / mirrored_manifest).write_text(manifest_text)
            inventory[mirrored_manifest] = inventory[manifest_path.name]
        (staging / "file_inventory.tsv").write_text(
            "path\tbytes\n" + "".join(f"{name}\t{size}\n" for name, size in sorted(inventory.items()))
        )
        publish_package_directory(staging, destination, scratch_root=work_root)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {"package_root": str(destination), "manifest": str(destination / manifest_path.name)}


def publish_package_directory(staging, destination, *, force_overwrite=False, scratch_root=None):
    """Publish a finished package; replacement is opt-in and never edits sources."""
    staging, destination = Path(staging), Path(destination)
    if scratch_root is not None:
        # Use the established scratch-to-FSx publication boundary. Expensive
        # transformation/copy work has already finished on node-local storage.
        from workflow.scripts.publish_scratch_directory import publish_directory
        destination.parent.mkdir(parents=True, exist_ok=True)
        lock = destination.parent / f".{destination.name}.package-publish.lock"
        lock.mkdir()
        try:
            if destination.is_symlink() or (destination.exists() and not destination.is_dir()):
                raise ValueError(f"package destination must be a materialized directory: {destination}")
            destination_exists = destination.exists()
            if destination_exists and any(destination.iterdir()) and not force_overwrite:
                raise ValueError(f"refusing to replace non-empty package root: {destination}")
            publish_directory(staging, destination, scratch_root=Path(scratch_root),
                              create_only=not destination_exists)
        finally:
            lock.rmdir()
        return
    if destination.is_symlink() or (destination.exists() and not destination.is_dir()):
        raise ValueError(f"package destination must be a materialized directory: {destination}")
    lock = destination.parent / f".{destination.name}.package-publish.lock"
    lock.mkdir()
    backup = None
    try:
        if destination.is_symlink() or (destination.exists() and not destination.is_dir()):
            raise ValueError(f"package destination must be a materialized directory: {destination}")
        if destination.exists():
            if any(destination.iterdir()) and not force_overwrite:
                raise ValueError(f"refusing to replace non-empty package root: {destination}")
            backup = destination.parent / f".{destination.name}.{uuid.uuid4().hex}.replaced"
            os.rename(destination, backup)
        try:
            os.rename(staging, destination)
        except Exception:
            if backup is not None:
                os.rename(backup, destination)
            raise
        if backup is not None:
            shutil.rmtree(backup)
    finally:
        lock.rmdir()


def copy_package_file(source, destination, *, follow_symlinks=False):
    """Create a new independent copy; never follow or overwrite a destination.

    Exclusive creation rejects existing files, hardlinks, and dangling symlinks
    before any bytes can be written to a native output through an alias.
    """
    source, destination = Path(source), Path(destination)
    if follow_symlinks or source.is_symlink() or not source.is_file():
        raise ValueError(f"packaging source must be a regular non-symlink file: {source}")
    with source.open("rb") as original, destination.open("xb") as copied:
        shutil.copyfileobj(original, copied, length=1024 * 1024)
    shutil.copystat(source, destination, follow_symlinks=False)
    return str(destination)


@contextmanager
def copied_package_input(source: Path, destination: Path):
    """Copy before transforming; clean up only this invocation's private copy.

    The private directory is inside the package destination's parent. No links,
    content digests, source renames, or source cleanup are used.
    """
    source = Path(source)
    destination = Path(destination)
    if not source.is_file() or source.is_symlink():
        raise ValueError(f"packaging source must be a regular non-symlink file: {source}")
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"packaging transformation destination already exists: {destination}")
    if source.resolve() == destination.resolve():
        raise ValueError(f"packaging destination aliases source: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".package-input-", dir=destination.parent
    ) as directory:
        copied = Path(directory) / source.name
        copy_package_file(source, copied)
        yield copied
