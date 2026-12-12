#!/usr/bin/env bash

SCRIPT_DIR=$(dirname "$(realpath "$0")")

secret_key=minioadmin
access_key=minioadmin
region=us-east-2
endpoint_url=${MINIO_ENDPOINT_URL:-http://localhost:9000}
bucket_name=utic-dev-tech-fixtures

function upload() {
  echo "Uploading test content to new bucket in minio"
  AWS_REGION=$region AWS_SECRET_ACCESS_KEY=$secret_key AWS_ACCESS_KEY_ID=$access_key \
    python3 - "$endpoint_url" "$bucket_name" "$SCRIPT_DIR/wiki_movie_plots_small.csv" <<'PYTHON'
import os
import sys

import boto3

endpoint, bucket, fixture = sys.argv[1:]
client = boto3.client("s3", endpoint_url=endpoint, region_name=os.environ["AWS_REGION"])
client.create_bucket(Bucket=bucket)
client.upload_file(fixture, bucket, os.path.basename(fixture))
PYTHON
}

# Create Minio single server
docker compose version
docker compose -f "$SCRIPT_DIR"/docker-compose.yaml up --wait
docker compose -f "$SCRIPT_DIR"/docker-compose.yaml ps

echo "Cluster is live."
upload
