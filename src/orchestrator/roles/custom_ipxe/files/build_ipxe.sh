#!/bin/bash
# Copyright 2026 Dell Inc. or its subsidiaries. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License").
#
# build_ipxe.sh — build iPXE with the single cluster root CA embedded as the TLS
# trust anchor, producing the full OpenCHAMI ipxe-binaries target matrix.
#
# Runs INSIDE a debian:bookworm container (so all cross-compilers are present
# regardless of the OIM OS). The caller bind-mounts a work dir at /work that
# contains ca.crt (the cluster root). Output lands in /work/out/tftpboot.
#
# Required env:
#   IPXE_VERSION        upstream iPXE tag to build (match the coresmd image)
#   IPXE_BINARIES_REF   OpenCHAMI/ipxe-binaries ref (for init.ipxe/config.ipxe)
set -euo pipefail

WORK=/work
CA="${WORK}/ca.crt"
OUT="${WORK}/out/tftpboot"
IPXE_VERSION="${IPXE_VERSION:-v2.0.0}"
IPXE_BINARIES_REF="${IPXE_BINARIES_REF:-main}"

log() { echo "[build_ipxe] $*"; }

if [ ! -s "${CA}" ]; then
  echo "[build_ipxe] FATAL: cluster root CA not found at ${CA}" >&2
  exit 2
fi

log "building iPXE ${IPXE_VERSION} with embedded cluster CA (trust anchor)"

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
  git make build-essential liblzma-dev xz-utils ca-certificates \
  gcc-arm-linux-gnueabi gcc-aarch64-linux-gnu mtools

git config --global --add safe.directory '*'

cd "${WORK}"
rm -rf ipxe ipxe-binaries
git clone --depth 1 --branch "${IPXE_BINARIES_REF}" "${IPXE_BINARIES_REPO:-https://github.com/OpenCHAMI/ipxe-binaries.git}" ipxe-binaries
git clone "${IPXE_UPSTREAM_REPO:-https://github.com/ipxe/ipxe.git}" ipxe
cd ipxe
git checkout "${IPXE_VERSION}"
cd src

# Enable the HTTPS download protocol.
sed -i -e 's/#undef\tDOWNLOAD_PROTO_HTTPS/#define\tDOWNLOAD_PROTO_HTTPS/g' config/general.h

# Air-gap / determinism: never try to fetch a cross-signed cert from
# ca.ipxe.org. We embed our own root and ship full chains, so the chain always
# validates directly and the CROSSCERT fetch must never fire.
sed -i -e 's|^#define\s\+CROSSCERT.*|/* CROSSCERT disabled: cluster root embedded */|g' config/general.h || true

# Embedded boot script (DHCPv4 root-path + DHCPv6 bootfile), taken verbatim from
# the OpenCHAMI ipxe-binaries repo so behaviour matches the stock build.
cp ../../ipxe-binaries/config/init.ipxe .

# EMBED the script and, crucially, CERT + TRUST the cluster root so iPXE trusts
# only certificates chaining to our single cluster CA.
emake() {
  make -j"$(nproc)" EMBED="init.ipxe" CERT="${CA}" TRUST="${CA}" "$@"
}

log "building x86_64 / i386 targets"
emake bin-i386-pcbios/ipxe.kpxe
emake bin-i386-efi/ipxe.efi
emake bin-x86_64-efi/ipxe.efi
emake bin-x86_64-efi/snponly.efi
emake bin-x86_64-pcbios/undionly.kpxe

log "building arm32 / arm64 targets"
emake CROSS_COMPILE="arm-linux-gnueabi-"  ARCH=arm32 bin-arm32-efi/snp.efi
emake CROSS_COMPILE="aarch64-linux-gnu-" ARCH=arm64 bin-arm64-efi/snp.efi
emake CROSS_COMPILE="aarch64-linux-gnu-" ARCH=arm64 bin-arm64-efi/snponly.efi

log "staging binaries into ${OUT}"
rm -rf "${WORK}/out"
mkdir -p "${OUT}"
cp bin-i386-pcbios/ipxe.kpxe        "${OUT}/ipxe-i386.kpxe"
cp bin-i386-efi/ipxe.efi            "${OUT}/ipxe-i386.efi"
cp bin-x86_64-efi/ipxe.efi          "${OUT}/ipxe-x86_64.efi"
cp bin-x86_64-efi/snponly.efi       "${OUT}/snponly-x86_64.efi"
cp bin-x86_64-pcbios/undionly.kpxe  "${OUT}/undionly.kpxe"
cp bin-arm32-efi/snp.efi            "${OUT}/ipxe-arm32.efi"
cp bin-arm64-efi/snp.efi            "${OUT}/ipxe-arm64.efi"
cp bin-arm64-efi/snponly.efi        "${OUT}/snponly-arm64.efi"
cp ../../ipxe-binaries/config/config.ipxe "${OUT}/config.ipxe"

( cd "${OUT}" && sha256sum ./* > "${WORK}/out/SHA256SUMS" )
log "done: $(wc -l < "${WORK}/out/SHA256SUMS") artifacts"
