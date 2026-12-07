#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

# SCCACHE_PATH is <tool cache>/sccache/<version>/<arch>/sccache; drop the other versions.
if [ -n "${SCCACHE_PATH:-}" ]; then
  version_dir="$(dirname "$(dirname "$SCCACHE_PATH")")"
  find "$(dirname "$version_dir")" -mindepth 1 -maxdepth 1 ! -path "$version_dir" -exec rm -rf {} + 2>/dev/null || true
fi
backend="$BACKEND_INPUT"
echo "Using sccache backend: $backend"
{
  echo "RUSTC_WRAPPER=sccache"
  echo "CMAKE_C_COMPILER_LAUNCHER=sccache"
  echo "CMAKE_CXX_COMPILER_LAUNCHER=sccache"
} >> "$GITHUB_ENV"
case "$backend" in
  gha)
    echo "SCCACHE_GHA_ENABLED=on" >> "$GITHUB_ENV"
    echo "SCCACHE_GHA_VERSION=sccache-${SUFFIX}" >> "$GITHUB_ENV"
    ;;
  redis)
    redis_url="${REDIS_URL_INPUT:-$SCCACHE_REDIS}"
    if [ -z "$redis_url" ]; then
      echo "::error::backend=redis but no redis URL provided (set redis-url input or SCCACHE_REDIS env)"
      exit 1
    fi
    echo "SCCACHE_REDIS=$redis_url" >> "$GITHUB_ENV"
    echo "SCCACHE_REDIS_KEY_PREFIX=sccache-${SUFFIX}" >> "$GITHUB_ENV"
    ;;
  s3)
    bucket="${S3_BUCKET_INPUT:-${SCCACHE_BUCKET:-}}"
    endpoint="${S3_ENDPOINT_INPUT:-${SCCACHE_ENDPOINT:-${ARTIFACT_S3_ENDPOINT:-}}}"
    region="${S3_REGION_INPUT:-${SCCACHE_REGION:-${ARTIFACT_S3_REGION:-RegionOne}}}"
    use_ssl="${S3_USE_SSL_INPUT:-${ARTIFACT_S3_USE_SSL:-true}}"
    if [ -z "$bucket" ] || [ -z "$endpoint" ]; then
      echo "::error::backend=s3 needs a bucket and an endpoint: pass s3-bucket/s3-endpoint, or set SCCACHE_BUCKET and SCCACHE_ENDPOINT (or ARTIFACT_S3_ENDPOINT) in the job environment"
      exit 1
    fi
    echo "sccache bucket resolved (endpoint and bucket not echoed: they may be secrets)"
    # --show-stats prints the bucket into the log and summary; mask first.
    echo "::add-mask::$bucket"
    echo "::add-mask::$endpoint"
    {
      echo "SCCACHE_BUCKET=$bucket"
      echo "SCCACHE_ENDPOINT=$endpoint"
      echo "SCCACHE_REGION=$region"
      echo "AWS_REGION=$region"
      echo "SCCACHE_S3_USE_SSL=$use_ssl"
      echo "SCCACHE_S3_KEY_PREFIX=sccache-${SUFFIX}"
    } >> "$GITHUB_ENV"
    ;;
  *)
    echo "::error::Unknown backend '$backend' (expected s3, gha, or redis)"
    exit 1
    ;;
esac
