#!/usr/bin/env bash
# Build and install the Flatpak for the current user.
#   ./build-flatpak.sh            build + install
#   ./build-flatpak.sh --bundle   also write simple-uvc-viewer.flatpak (to copy to another machine)
#
# One-time setup:
#   flatpak install --user flathub org.flatpak.Builder org.gnome.Sdk//51
set -euo pipefail
cd "$(dirname "$0")"

APP_ID=io.github.sqrg.SimpleUvcViewer

if command -v flatpak-builder >/dev/null; then
  BUILDER=(flatpak-builder)
else
  BUILDER=(flatpak run org.flatpak.Builder)
fi

# OSTree refuses to write when <3% of the disk is free (14 GB on a 464 GB
# disk). The app is tiny, so use an absolute threshold for our local repo.
if [[ ! -f build/repo/config ]]; then
  mkdir -p build
  flatpak run --command=ostree --filesystem="$PWD/build" org.flatpak.Builder \
    init --repo="$PWD/build/repo" --mode=archive-z2
fi
if ! grep -q '^min-free-space-size' build/repo/config; then
  sed -i '/^min-free-space-percent/d; /^\[core\]/a min-free-space-size=500MB' build/repo/config
fi

"${BUILDER[@]}" --user --install --force-clean \
  --state-dir=build/.flatpak-builder --repo=build/repo \
  build/app "$APP_ID.yml"

if [[ "${1:-}" == "--bundle" ]]; then
  # --runtime-repo lets `flatpak install` fetch the GNOME runtime from Flathub.
  flatpak build-bundle --runtime-repo=https://dl.flathub.org/repo/flathub.flatpakrepo \
    build/repo simple-uvc-viewer.flatpak "$APP_ID"
  echo "Wrote simple-uvc-viewer.flatpak"
fi
