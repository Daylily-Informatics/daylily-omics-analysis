"""Archive explicitly declared solo caller and benchmark result directories."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import tarfile


def archive_results(root, output, inputs):
    root = root.resolve(strict=True)
    files = {}
    for value in inputs:
        path = value if value.is_absolute() else root / value
        if path.is_symlink():
            raise ValueError(f"Declared result cannot be a symlink: {path}")
        path = path.resolve(strict=True)
        path.relative_to(root)
        selected = sorted(path.rglob("*")) if path.is_dir() else [path]
        for item in selected:
            if item.is_symlink():
                raise ValueError(f"Result archive cannot contain a symlink: {item}")
            if item.is_file():
                files[str(item.relative_to(root))] = item
            elif not item.is_dir():
                raise ValueError(f"Result archive cannot contain special files: {item}")
    if not files:
        raise ValueError("No declared solo result files to archive")
    output = output if output.is_absolute() else root / output
    output.resolve().relative_to(root)
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = output.with_name(output.name + ".partial")
    with tarfile.open(partial, "w") as archive:
        for name, path in sorted(files.items()):
            archive.add(path, arcname=name, recursive=False)
    os.replace(partial, output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--inputs", type=Path, nargs="+", required=True)
    args = parser.parse_args()
    archive_results(args.root, args.archive, args.inputs)
