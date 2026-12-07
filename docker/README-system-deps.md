# Shared system dependency image

`Dockerfile` defines `SYSTEM_DEPS_IMAGE`. CI and the fixture workflow read that
same reference before starting their job containers. The product image extends
it. The reference must be a public Quay multi-platform image pinned by digest;
tags are rejected by the workflows. PR runs never publish images or need registry
credentials. Test jobs keep separate Python environments and install their matrix
Python with `uv python install`.

`system-deps.Dockerfile` defines the Wolfi environment. Its base, OCR data and
configs, uv, and key document-processing packages are pinned. The published
image digest freezes **all** installed packages, including transitive dependencies.
Wolfi [removes old package versions](https://github.com/wolfi-dev#what-packages-are-included-in-wolfi),
so old APK pins alone cannot guarantee future builds. Retain the published system
image manifests and layers in Quay; do not apply expiration to `system-deps-*`
tags. Rebuilding the definition is an intentional environment upgrade, and may
require updating APK pins when upstream packages expire.

## Bootstrap

A maintainer with Quay robot credentials must publish the first image before the
CI jobs can run. No workflow is dispatched automatically. Until publication,
`system-deps-bootstrap` is an explicit invalid placeholder and the image-resolution
job fails with instructions; this branch must not merge in that state.

From this checkout, authenticate to Quay using the same robot account as the
existing product publisher, then run:

```bash
docker login quay.io
image="quay.io/unstructured-io/unstructured:system-deps-$(git rev-parse HEAD)"
docker buildx build --platform linux/amd64,linux/arm64 \
  -f docker/system-deps.Dockerfile --push -t "$image" .
docker buildx imagetools inspect "$image"
```

Replace the `ARG SYSTEM_DEPS_IMAGE` value in `Dockerfile` with
`quay.io/unstructured-io/unstructured@sha256:<multi-platform digest>` from that
inspection, commit, and push. Both architectures must exist because the product
publisher builds amd64 and arm64. The local Docker builder needs QEMU or native
nodes for both platforms.

## Environment upgrades

Once the publishing workflow exists on the default branch, it publishes a new
multi-platform image when its definition changes on main, or when a maintainer
manually dispatches it. It uses the existing `QUAY_IO_ROBOT_USERNAME` and
`QUAY_IO_ROBOT_TOKEN` secrets and prints the digest in its job summary. Publication
does not change the active environment: upgrade `SYSTEM_DEPS_IMAGE` in a reviewed
commit and rerun CI. Build caching applies only to publication, never as a
substitute for a pinned runtime image.

Before merging an upgrade, dispatch `ingest-test-fixtures-update-pr.yml` on the
upgrade branch and review its fixture changes. OCR, PDF rendering, fonts, and
LibreOffice changes can affect expected outputs. The fixture job and ingest test
job use the same image and Python version.

## CI timing

Use the Actions jobs API to compare each job's `started_at` and `completed_at`
with the green reference run `47494738021`. Sum job durations in minutes for
runner-minutes; do not use workflow wall time. Include publication separately
because normal PR runs only pull the public image. The `Initialize containers`
step measures container setup, including the image pull, for each job. The
`Build and publish system image` step measures publication build/upload time.
Compare cold and warm runs before drawing conclusions about savings.

`test_dockerfile` and `test_unit (3.12)` both execute the full unit suite, but the
former also validates product packaging and its patched OpenCV wheel. They keep
separate required checks; reducing their overlapping test coverage is follow-up
work.

`test_unit_no_extras` keeps its runner environment: those text/email/HTML/XML
suites exercise optional dependency fallbacks without requiring document system
packages. HTML and Markdown fixture checks use the pinned image for `diffstat`.
