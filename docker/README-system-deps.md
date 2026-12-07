# Shared system dependency image

`Dockerfile` defines `SYSTEM_DEPS_IMAGE` for the product's runtime base and
`CI_SYSTEM_DEPS_IMAGE` for test containers. CI and the fixture workflow read the
CI reference before starting their job containers. Both must be public Quay
multi-platform images pinned by digest; tags are rejected by the workflows. PR
runs never publish images or need registry credentials. Test jobs keep separate
Python environments and install matrix Python with `uv python install`.

`system-deps.Dockerfile` defines two Wolfi targets. `runtime` contains the product's existing
system-package selection plus tessdata/configs and pinned uv. `ci` extends that
exact runtime layer with test tooling (including make, diffstat, curl, jq and
Docker Compose). CI installation cannot upgrade existing runtime packages, and a
package-manifest check rejects removal or replacement of any runtime package.
The product never inherits the CI target. Its base, OCR data and
configs, uv, and key document-processing packages are pinned. The published
image digest freezes **all** installed packages, including transitive dependencies.
Wolfi [removes old package versions](https://github.com/wolfi-dev#what-packages-are-included-in-wolfi),
so old APK pins alone cannot guarantee future builds. Retain the published system
image manifests and layers in Quay; do not apply expiration to `system-deps-*`
tags. Rebuilding the definition is an intentional environment upgrade, and may
require updating APK pins when upstream packages expire.

## Bootstrap

Merge the [base publisher PR](https://github.com/Unstructured-IO/unstructured/pull/4908)
first. Its first main publish uses the existing Quay robot secrets. Bump both
image arguments in `Dockerfile` to the corresponding `runtime` and `ci`
multi-platform digests from the publish workflow's summary, then rerun CI.
No local registry credentials are needed. Until publication, the bootstrap tags
are explicit invalid placeholders; the image-resolution job rejects them. Do not
merge the consumer change until both digests are pinned and tests pass.

## Environment upgrades

Once the publishing workflow exists on the default branch, it publishes a new
multi-platform image when its definition changes on main, or when a maintainer
manually dispatches it. It uses the existing `QUAY_IO_ROBOT_USERNAME` and
`QUAY_IO_ROBOT_TOKEN` secrets and prints both digests in its job summary. Publication
does not change the active environment: upgrade both image arguments together in a reviewed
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
`Build and publish runtime image` and `Build and publish CI image` steps
measure publication build/upload time.
Compare cold and warm runs before drawing conclusions about savings.

`test_dockerfile` and `test_unit (3.12)` both execute the full unit suite, but the
former also validates product packaging and its patched OpenCV wheel. They keep
separate required checks; reducing their overlapping test coverage is follow-up
work.

`test_unit_no_extras` keeps its runner environment: those text/email/HTML/XML
suites exercise optional dependency fallbacks without requiring document system
packages. HTML and Markdown fixture checks use the pinned image for `diffstat`.
