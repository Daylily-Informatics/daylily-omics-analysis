"""Finish an Illumina TESTING demultiplexing generation from the files DayOA emitted."""

import argparse
import json
from pathlib import PurePosixPath
import re
from urllib.parse import urlsplit


MANIFEST = "Analysis/1/Manifest.tsv"
COMPLETION = "Analysis/1/CopyComplete.txt"
READ_PATH = re.compile(r"Analysis/1/Data/BCLConvert/fastq/[^/\r\n\t]+[.]fastq[.]gz")


def generation_metadata(files):
    """Use the same run-relative Path manifest as OWY's Illumina TESTING fixtures."""
    paths = sorted(row["file"] for row in files)
    if not paths or any(not READ_PATH.fullmatch(path) for path in paths):
        raise ValueError("Expected the emitted FASTQ paths from one TESTING Illumina generation")
    if len(paths) != len(set(paths)):
        raise ValueError("A TESTING Illumina generation contains duplicate FASTQ paths")
    manifest = ("Path\n" + "\n".join(paths) + "\n").encode("utf-8")
    return ((MANIFEST, manifest), (COMPLETION, b"TESTING demultiplexing generation complete\n"))


def publish_new(store, bucket, key, content):
    """Resume a partially published generation without replacing any existing file."""
    from botocore.exceptions import ClientError

    try:
        reply = store.put_object(Bucket=bucket, Key=key, Body=content, IfNoneMatch="*",
                                 ContentType="text/tab-separated-values" if key.endswith(".tsv") else "text/plain")
        outcome = "created"
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
            raise
        reply = store.get_object(Bucket=bucket, Key=key)
        with reply["Body"] as existing:
            if existing.read(len(content) + 1) != content:
                raise ValueError(f"An existing generation file has different contents: s3://{bucket}/{key}") from exc
        outcome = "already_published"
    return {"uri": f"s3://{bucket}/{key}", "outcome": outcome, "etag": reply.get("ETag"),
            "version_id": reply.get("VersionId"), "request_id": reply["ResponseMetadata"]["RequestId"]}


def complete_published_generation(store, provenance_uri):
    """Extend only a prepared TESTING generation with its original producer's two missing records."""
    uri = urlsplit(provenance_uri)
    key = PurePosixPath(uri.path.lstrip("/"))
    suffix = ("results", "commercial_sku_5x", "private-staging", "TESTING-ILMN")
    if (uri.scheme != "s3" or not uri.netloc or uri.query or uri.fragment
            or key.parts[:2] != ("derived", "analysis_results") or key.parts[-6:-2] != suffix
            or key.name != "testing-run-provenance.json"):
        raise ValueError("Select the emitted Illumina TESTING run provenance from an engineering preparation result")
    parent = key.parent
    response = store.get_object(Bucket=uri.netloc, Key=str(key))
    with response["Body"] as source:
        proof = json.load(source)
    if (proof["schema"], proof["instrument"], proof["classification"], proof["run_name"],
            proof["labcode"], proof["result_input_eligible"]) != (
            "owy.testing-instrument-run/1", "TESTING-ILMN", "engineering_exercise", parent.name, "testing", False):
        raise ValueError("The source does not describe this engineering Illumina instrument run")
    published = []
    for name, content in generation_metadata(proof["files"]):
        published.append(publish_new(store, uri.netloc, str(parent / name), content))
    return {"schema": "dayoa.illumina-testing-generation-completion/1", "run": parent.name, "generation": 1,
            "source": {"uri": provenance_uri, "etag": response.get("ETag"), "version_id": response.get("VersionId")},
            "fastq_count": len(proof["files"]), "files": published}


if __name__ == "__main__":
    import boto3

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provenance-s3-uri", required=True)
    parser.add_argument("--aws-profile", required=True)
    parser.add_argument("--aws-region", required=True)
    options = parser.parse_args()
    s3 = boto3.Session(profile_name=options.aws_profile, region_name=options.aws_region).client("s3")
    print(json.dumps(complete_published_generation(s3, options.provenance_s3_uri), indent=2))
