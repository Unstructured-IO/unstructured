#!/usr/bin/env bash
# Verifies that the product and CI system dependency images are pinned by digest, and that
# CI tests and fixture regeneration use the same image.
set -euo pipefail

repository="quay.io/unstructured-io/unstructured"

is_digest_pin() {
  local image="$1" digest
  [[ "$image" == "$repository@sha256:"* ]] || return 1
  digest="${image#"$repository@sha256:"}"
  [[ ${#digest} -eq 64 && "$digest" =~ ^[0-9a-f]+$ ]]
}

runtime=$(sed -n 's/^ARG SYSTEM_DEPS_IMAGE=//p' Dockerfile)
ci_image=$(sed -n 's/^ *image: &ci-system-deps-image //p' .github/workflows/ci.yml)
fixture_image=$(sed -n "s|^ *image: \($repository@.*\)|\1|p" .github/workflows/ingest-test-fixtures-update-pr.yml)

status=0
if ! is_digest_pin "$runtime"; then
  echo "Dockerfile SYSTEM_DEPS_IMAGE must be $repository@sha256:<digest>, found '$runtime'." >&2
  status=1
fi
if ! is_digest_pin "$ci_image"; then
  echo "ci.yml must define one &ci-system-deps-image pinned as $repository@sha256:<digest>." >&2
  status=1
fi
if [[ "$fixture_image" != "$ci_image" ]]; then
  echo "ingest-test-fixtures-update-pr.yml must use the same image as ci.yml." >&2
  status=1
fi
exit "$status"
