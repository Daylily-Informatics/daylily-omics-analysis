"""Materialize a requested portable copy of a native-reference package."""

import argparse
import json

from daylily_omics_analysis.packaging_io import materialize_delivery


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--destination", required=True)
    parser.add_argument("--work-root", required=True)
    args = parser.parse_args(argv)
    result = materialize_delivery(args.manifest, args.destination, work_root=args.work_root)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
