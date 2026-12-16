#!/usr/bin/env bash
set -euo pipefail

# One-command builder for the custom MiSTer AO486 QEMU i386 binary.
# Requirements (macOS): brew install ninja meson pkg-config glib pixman qemu (for qemu-img) mtools
# Requirements (Linux): apt install ninja-build meson pkg-config libglib2.0-dev libpixman-1-dev mtools qemu-utils

QEMU_VER="${QEMU_VER:-11.1.4}"
ROOT="$(cd "$(dirname "$0")" && pwd)"
SRC_DIR="$ROOT/qemu-$QEMU_VER"
BUILD_DIR="$ROOT/build"
TARBALL="$ROOT/qemu-$QEMU_VER.tar.xz"

if [ ! -d "$SRC_DIR" ]; then
  if [ ! -f "$TARBALL" ]; then
    echo "Downloading QEMU $QEMU_VER..."
    curl -fL "https://download.qemu.org/qemu-$QEMU_VER.tar.xz" -o "$TARBALL"
  fi
  echo "Extracting $TARBALL..."
  tar -xf "$TARBALL" -C "$ROOT"
fi

echo "Applying MiSTer AO486 hardware emulation patches..."
python3 "$ROOT/scripts/apply_qemu_patches.py" "$SRC_DIR"

mkdir -p "$BUILD_DIR"
cd "$BUILD_DIR"

EXTRA_FLAGS=()
if [[ "$(uname -s)" == "Darwin" ]]; then
  EXTRA_FLAGS+=(--enable-cocoa --enable-coreaudio)
fi

if [ ! -f "$BUILD_DIR/build.ninja" ]; then
  echo "Configuring QEMU ($QEMU_VER, target=i386-softmmu)..."
  "$SRC_DIR/configure" \
    --target-list=i386-softmmu \
    --disable-docs \
    --disable-guest-agent \
    --disable-user \
    --disable-slirp \
    --disable-capstone \
    --disable-werror \
    "${EXTRA_FLAGS[@]}"
fi

echo "Building qemu-system-i386..."
ninja -C "$BUILD_DIR" qemu-system-i386
echo "Done: $BUILD_DIR/qemu-system-i386"
