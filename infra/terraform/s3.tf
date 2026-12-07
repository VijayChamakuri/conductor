# Trajectory exports (`conductor rl export --dest s3://BUCKET/trajectories`).
# Private, encrypted, versioned; old versions expire.

resource "aws_s3_bucket" "trajectories" {
  bucket_prefix = "${var.name}-trajectories-"
  force_destroy = var.force_destroy_bucket
}

resource "aws_s3_bucket_public_access_block" "trajectories" {
  bucket                  = aws_s3_bucket.trajectories.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "trajectories" {
  bucket = aws_s3_bucket.trajectories.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "trajectories" {
  bucket = aws_s3_bucket.trajectories.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "trajectories" {
  bucket = aws_s3_bucket.trajectories.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "trajectories" {
  bucket     = aws_s3_bucket.trajectories.id
  depends_on = [aws_s3_bucket_versioning.trajectories]

  rule {
    id     = "expire-noncurrent-versions"
    status = "Enabled"

    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 30
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

data "aws_iam_policy_document" "trajectories_tls_only" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.trajectories.arn, "${aws_s3_bucket.trajectories.arn}/*"]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "trajectories" {
  bucket     = aws_s3_bucket.trajectories.id
  policy     = data.aws_iam_policy_document.trajectories_tls_only.json
  depends_on = [aws_s3_bucket_public_access_block.trajectories]
}
