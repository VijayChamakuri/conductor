"""Ship trajectory exports to S3 (ADR 0018). Needs the optional `deploy` extra.

`conductor rl export --dest s3://BUCKET/PREFIX` writes the Parquet snapshot
locally, then uploads it under a content-hash key:

    PREFIX/episodes-SHA256.parquet

The same episodes give the same bytes (the export is a sorted snapshot), so
the same key. An object that already exists is skipped, which makes the
upload idempotent: rerunning an export uploads nothing new. Credentials come
from the usual AWS chain (the EC2 instance role in production), never from
Conductor's configuration.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class DestError(ValueError):
    pass


@dataclass(frozen=True)
class S3Dest:
    bucket: str
    prefix: str

    def key(self, digest: str) -> str:
        name = f"episodes-{digest}.parquet"
        return f"{self.prefix}/{name}" if self.prefix else name


def parse_s3(dest: str) -> S3Dest | None:
    """S3Dest for `s3://BUCKET[/PREFIX]`, None for a local path."""

    if not dest.startswith("s3://"):
        return None
    bucket, _, prefix = dest[len("s3://") :].partition("/")
    if not bucket:
        raise DestError(f"no bucket in {dest!r}; use s3://BUCKET/PREFIX")
    return S3Dest(bucket=bucket, prefix=prefix.strip("/"))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def upload(path: Path, dest: S3Dest, client: Any = None) -> tuple[str, bool]:
    """Upload `path` under its content hash. Returns (key, uploaded)."""

    if client is None:
        import boto3

        client = boto3.client("s3")
    from botocore.exceptions import ClientError

    key = dest.key(sha256_file(path))
    try:
        client.head_object(Bucket=dest.bucket, Key=key)
        return key, False
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in {"404", "NoSuchKey", "NotFound"}:
            raise
    with path.open("rb") as body:
        client.put_object(
            Bucket=dest.bucket,
            Key=key,
            Body=body,
            ContentType="application/vnd.apache.parquet",
            ServerSideEncryption="AES256",
        )
    return key, True
