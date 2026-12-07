#!/usr/bin/env bash
set -euo pipefail

# Bound network operations separately so a slow mirror cannot hang CI, and a
# timeout never interrupts dpkg while it is changing the installed packages.
apt_options=(
  -o Acquire::http::Timeout=30
  -o Acquire::https::Timeout=30
  -o Acquire::Retries=2
  -o DPkg::Lock::Timeout=60
)

retry_download() {
  local attempt
  for attempt in 1 2 3; do
    echo "APT network attempt ${attempt}/3: $*"
    if sudo timeout --kill-after=30s 5m "$@"; then
      return 0
    fi
    if [[ "$attempt" != 3 ]]; then
      sleep 15
    fi
  done
  echo "APT network operation failed after three bounded attempts: $*" >&2
  return 1
}

install_packages() {
  retry_download apt-get "${apt_options[@]}" --download-only install -y "$@"
  sudo apt-get "${apt_options[@]}" --no-download install -y "$@"
}

# GitHub's Azure mirror can stall large LibreOffice downloads. Use Ubuntu's
# primary HTTPS mirror for legacy and deb822 source files, and for the
# mirrorlist those sources reference through mirror+file:.
for source_file in /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources /etc/apt/apt-mirrors.txt; do
  if [[ -f "$source_file" ]]; then
    sudo sed -i -E 's|https?://azure.archive.ubuntu.com/ubuntu|https://archive.ubuntu.com/ubuntu|g' "$source_file"
  fi
done

retry_download apt-get "${apt_options[@]}" -o APT::Update::Error-Mode=any update
if [[ "${1:-}" == "--packages-only" ]]; then
  shift
  install_packages "$@"
  exit 0
fi
install_packages libmagic-dev poppler-utils libreoffice
# The tesseract PPA publishes only some Ubuntu releases; on the others the distro package is used.
# Any answer other than "published" or "not published" fails rather than silently switching.
codename="$(lsb_release -cs)"
ppa_release_url="https://ppa.launchpadcontent.net/alex-p/tesseract-ocr5/ubuntu/dists/${codename}/Release"
ppa_status="$(curl -sS --max-time 30 --retry 2 -o /dev/null -w '%{http_code}' "$ppa_release_url" || true)"
case "$ppa_status" in
200)
  # Avoid add-apt-repository's implicit, unbounded index download.
  retry_download add-apt-repository --no-update -y ppa:alex-p/tesseract-ocr5
  retry_download apt-get "${apt_options[@]}" -o APT::Update::Error-Mode=any update
  ;;
404)
  echo "The tesseract PPA does not publish ${codename}; using the distro tesseract package."
  ;;
*)
  echo "Could not determine whether the tesseract PPA publishes ${codename} (HTTP ${ppa_status:-none})." >&2
  exit 1
  ;;
esac
install_packages tesseract-ocr tesseract-ocr-kor "$@"
tesseract --version
