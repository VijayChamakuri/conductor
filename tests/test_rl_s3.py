"""Trajectory upload to S3 (`conductor rl export --dest s3://...`), against moto."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from conductor.rl.s3 import DestError, S3Dest, parse_s3, sha256_file, upload

boto3 = pytest.importorskip("boto3")
moto = pytest.importorskip("moto")

BUCKET = "conductor-trajectories-test"


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    # Fake credentials for moto only: no request leaves the process.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    with moto.mock_aws():
        client = boto3.client("s3", region_name="us-east-2")
        client.create_bucket(
            Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "us-east-2"}
        )
        yield client


def test_parse_dest() -> None:
    assert parse_s3("trajectories/x.parquet") is None
    assert parse_s3("s3://b/a/b/") == S3Dest("b", "a/b")
    assert parse_s3("s3://b") == S3Dest("b", "")
    with pytest.raises(DestError):
        parse_s3("s3:///prefix")


def test_upload_is_content_addressed_and_idempotent(s3: Any, tmp_path: Path) -> None:
    first = tmp_path / "a.parquet"
    first.write_bytes(b"episodes v1")
    dest = S3Dest(BUCKET, "trajectories")
    key, uploaded = upload(first, dest, s3)
    assert uploaded
    assert key == f"trajectories/episodes-{sha256_file(first)}.parquet"
    # Same bytes, any local name: same key, nothing uploaded.
    copy = tmp_path / "b.parquet"
    copy.write_bytes(b"episodes v1")
    assert upload(copy, dest, s3) == (key, False)
    # New bytes: a new object beside the old one.
    first.write_bytes(b"episodes v2")
    newer, uploaded = upload(first, dest, s3)
    assert uploaded and newer != key
    listed = s3.list_objects_v2(Bucket=BUCKET, Prefix="trajectories/")
    assert sorted(item["Key"] for item in listed["Contents"]) == sorted([key, newer])
    head = s3.head_object(Bucket=BUCKET, Key=key)
    assert head["ServerSideEncryption"] == "AES256"
    assert s3.get_object(Bucket=BUCKET, Key=key)["Body"].read() == b"episodes v1"


def test_cli_export_to_s3(
    s3: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store: Any
) -> None:
    pytest.importorskip("pyarrow")
    from typer.testing import CliRunner

    from conductor import cli

    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    args = ["rl", "export", "--output", "staging.parquet", "--dest", f"s3://{BUCKET}/runs"]
    once = runner.invoke(cli.app, args)
    assert once.exit_code == 0, once.output
    assert "uploaded" in once.output
    twice = runner.invoke(cli.app, args)
    assert twice.exit_code == 0, twice.output
    assert "already present, skipped" in twice.output
    assert len(s3.list_objects_v2(Bucket=BUCKET, Prefix="runs/")["Contents"]) == 1
    bad = runner.invoke(cli.app, ["rl", "export", "--dest", "s3://"])
    assert bad.exit_code == 1
