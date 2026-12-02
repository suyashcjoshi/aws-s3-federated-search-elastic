#!/bin/bash
###############################################################################
# Upload the generated log archive to S3, keeping the year=/month= folders.
#
# Uses the Parquet files shipped in data/archive. Files land under s3://<BUCKET>/<PREFIX>/,
# and PREFIX must match the prefix granted by the IAM setup script.
###############################################################################
set -euo pipefail

if [ $# -lt 2 ]; then
  echo "Usage: bash scripts/upload-archive.sh <BUCKET> <REGION> [PREFIX] [SOURCE_DIR]"
  echo "Example: bash scripts/upload-archive.sh my-federation-demo eu-north-1"
  exit 1
fi

BUCKET="$1"
REGION="$2"
PREFIX="${3:-web_logs_archive}"
SOURCE="${4:-data/archive}"

if [ ! -d "$SOURCE" ]; then
  echo "Source folder not found: $SOURCE (expected the Parquet files shipped with the repo)" >&2
  exit 1
fi

aws s3 sync "$SOURCE" "s3://$BUCKET/$PREFIX/" --region "$REGION" --exclude "*" --include "*.parquet"
echo ""
echo "Uploaded. Files in s3://$BUCKET/$PREFIX/:"
aws s3 ls "s3://$BUCKET/$PREFIX/" --recursive --region "$REGION" --summarize | tail -16
