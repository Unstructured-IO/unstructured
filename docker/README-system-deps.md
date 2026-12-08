# Shared system dependency image

`Dockerfile` pins two images by digest:

- `SYSTEM_DEPS_IMAGE`: the runtime base the product image builds from.
- `CI_SYSTEM_DEPS_IMAGE`: the image CI test jobs and the fixture-update workflow run in.

The workflows reject anything other than a `quay.io/unstructured-io/unstructured@sha256:…`
reference. Pull request runs only pull these public images; they never publish or need
registry credentials. Test jobs install their matrix Python with `uv python install`.

## Targets

`system-deps.Dockerfile` defines two Wolfi targets:

- `runtime`: the product's system packages, tessdata/tessconfigs pinned to commits, and
  uv pinned by digest.
- `ci`: `runtime` plus test tooling (make, diffstat, curl, jq, Docker CLI and Compose).
  A build-time package-manifest check fails if installing that tooling removes or
  replaces any runtime package. The product never uses this target.

The published digest freezes every installed package, including transitive dependencies.
Wolfi [removes old package versions](https://github.com/wolfi-dev#what-packages-are-included-in-wolfi),
so APK version pins alone cannot reproduce an environment later. Keep `system-deps-*` tags
in Quay; do not apply tag expiration to them.

## Upgrading

1. Edit `system-deps.Dockerfile` and merge. On `main`, the publish workflow builds amd64
   and arm64 natively and pushes both targets. It can also be dispatched manually from
   `main`. Its job summary prints both digests. Publishing runs in the `system-deps-publish`
   environment, which admits only `main` and holds the `QUAY_SYSTEM_DEPS_ROBOT_USERNAME` and
   `QUAY_SYSTEM_DEPS_ROBOT_TOKEN` secrets; workflows on other branches cannot read them.
2. In a follow-up PR, set `SYSTEM_DEPS_IMAGE` and `CI_SYSTEM_DEPS_IMAGE` in `Dockerfile` to
   the two printed digests together.
3. On that branch, dispatch `ingest-test-fixtures-update-pr.yml` and review its fixture
   changes. Tesseract, tessdata, Poppler, LibreOffice, fonts and libmagic changes can all
   change expected outputs.

Publishing alone never changes the environment CI or the product use; only the digest
bump does.
