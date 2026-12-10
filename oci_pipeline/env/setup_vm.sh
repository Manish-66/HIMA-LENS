#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# HIMA-LENS OCI Ubuntu 24.04 VM Provisioning Script (Stage 0 System Setup)
# Target: OCI VM.Standard.E5.Flex / E4.Flex (x86_64) with /mnt/data block volume
# ==============================================================================

DATA_ROOT="${DATA_ROOT:-/mnt/data/himalens}"
EXPORT_DIR="${EXPORT_DIR:-/mnt/data/export}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

echo "================================================================="
echo "HIMA-LENS OCI Stage 0 System Provisioner"
echo "Timestamp : $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "Host      : $(hostname) ($(uname -m))"
echo "DATA_ROOT : ${DATA_ROOT}"
echo "================================================================="

# 1. Hardware & Block Volume Verification
echo ""
echo "[1/7] Checking CPU, RAM, and /mnt/data disk capacity..."
lscpu | grep -E "Model name|CPU\(s\)|Thread|Core|Socket" || true
free -h
if [[ ! -d "/mnt/data" ]]; then
  echo "WARNING: /mnt/data does not exist! Mount your OCI Block Volume to /mnt/data first."
  echo "Continuing directory check on parent filesystem..."
fi
mkdir -p "${DATA_ROOT}"/{clean,raw,stage1,stage2,stage3,stage4,stage5,stage6,stage7,export,logs,checkpoints}
mkdir -p "${EXPORT_DIR}/integration" "/mnt/data/inputs/ddmp_pdfs"

AVAIL_KB=$(df -Pk /mnt/data 2>/dev/null | awk 'NR==2 {print $4}' || df -Pk . | awk 'NR==2 {print $4}')
AVAIL_GB=$(( AVAIL_KB / 1024 / 1024 ))
echo "Available space on /mnt/data: ${AVAIL_GB} GB"
if (( AVAIL_GB < 200 )); then
  echo "WARNING: Free disk on /mnt/data is ${AVAIL_GB} GB (< 200 GB recommended for full-state Sentinel-2 + DEM + PMTiles)."
fi

# 2. Core System & Geospatial Packages
echo ""
echo "[2/7] Installing system packages via apt..."
export DEBIAN_FRONTEND=noninteractive
sudo apt-get update -y
sudo apt-get install -y \
  build-essential cmake pkg-config git curl wget unzip jq aria2 tmux htop p7zip-full \
  python3 python3-dev python3-venv python3-pip \
  gdal-bin libgdal-dev python3-gdal \
  libgeos-dev libproj-dev libspatialindex-dev \
  osmium-tool sqlite3 libsqlite3-dev zlib1g-dev \
  postgresql postgresql-contrib postgis libpq-dev \
  rclone ca-certificates gnupg

# 3. Build felt/tippecanoe from source (ensures full PMTiles output support)
echo ""
echo "[3/7] Checking / building felt/tippecanoe..."
if command -v tippecanoe >/dev/null 2>&1; then
  echo "tippecanoe already installed: $(tippecanoe --version 2>&1 || true)"
else
  TMP_TIPPE="/tmp/tippecanoe-src"
  rm -rf "${TMP_TIPPE}"
  git clone --depth 1 https://github.com/felt/tippecanoe.git "${TMP_TIPPE}"
  make -C "${TMP_TIPPE}" -j"$(nproc)"
  sudo make -C "${TMP_TIPPE}" install
  rm -rf "${TMP_TIPPE}"
  echo "tippecanoe built and installed: $(tippecanoe --version 2>&1 || true)"
fi

# 4. Install Protomaps pmtiles CLI
echo ""
echo "[4/7] Installing pmtiles CLI..."
if command -v pmtiles >/dev/null 2>&1; then
  echo "pmtiles already installed: $(pmtiles version 2>&1 || true)"
else
  ARCH="$(uname -m)"
  if [[ "${ARCH}" == "x86_64" ]]; then
    PMT_ARCH="Linux_x86_64"
  elif [[ "${ARCH}" == "aarch64" ]]; then
    PMT_ARCH="Linux_arm64"
  else
    PMT_ARCH="Linux_x86_64"
  fi
  PMT_URL=$(curl -fsSL https://api.github.com/repos/protomaps/go-pmtiles/releases/latest \
    | jq -r ".assets[] | select(.name | test(\"${PMT_ARCH}.tar.gz$\")) | .browser_download_url" | head -n1)
  if [[ -n "${PMT_URL}" && "${PMT_URL}" != "null" ]]; then
    curl -fsSL "${PMT_URL}" -o /tmp/go-pmtiles.tar.gz
    tar -xzf /tmp/go-pmtiles.tar.gz -C /tmp pmtiles
    sudo install -m 0755 /tmp/pmtiles /usr/local/bin/pmtiles
    rm -f /tmp/go-pmtiles.tar.gz /tmp/pmtiles
    echo "pmtiles CLI installed: $(pmtiles version 2>&1 || true)"
  else
    echo "WARNING: Could not resolve latest go-pmtiles release URL automatically."
  fi
fi

# 5. Install k6 load testing tool
echo ""
echo "[5/7] Installing k6..."
if command -v k6 >/dev/null 2>&1; then
  echo "k6 already installed: $(k6 version 2>&1 || true)"
else
  sudo gpg -k >/dev/null 2>&1 || true
  sudo mkdir -p /etc/apt/keyrings
  curl -fsSL https://dl.k6.io/key.gpg | sudo gpg --dearmor --yes -o /etc/apt/keyrings/k6-archive-keyring.gpg
  echo "deb [signed-by=/etc/apt/keyrings/k6-archive-keyring.gpg] https://dl.k6.io/deb stable main" \
    | sudo tee /etc/apt/sources.list.d/k6.list >/dev/null
  sudo apt-get update -y
  sudo apt-get install -y k6
fi

# 6. Configure PostgreSQL + PostGIS database for Stage 7
echo ""
echo "[6/7] Configuring local PostgreSQL + PostGIS..."
sudo systemctl enable --now postgresql
sudo -u postgres psql -tc "SELECT 1 FROM pg_roles WHERE rolname='himalens'" | grep -q 1 || \
  sudo -u postgres psql -c "CREATE USER himalens WITH SUPERUSER PASSWORD 'himalens_local';"
sudo -u postgres psql -tc "SELECT 1 FROM pg_database WHERE datname='himalens'" | grep -q 1 || \
  sudo -u postgres psql -c "CREATE DATABASE himalens OWNER himalens;"
sudo -u postgres psql -d himalens -c "CREATE EXTENSION IF NOT EXISTS postgis;"

# 7. Install uv and Python 3.11+ geospatial/ML environment
echo ""
echo "[7/7] Provisioning Python environment with uv..."
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

VENV_DIR="${DATA_ROOT}/venv"
uv venv "${VENV_DIR}" --python 3.11 || uv venv "${VENV_DIR}"
source "${VENV_DIR}/bin/activate"
uv pip install --upgrade pip wheel setuptools
uv pip install -r "${SCRIPT_DIR}/requirements.txt"
uv pip install awscli
sudo ln -sf "${VENV_DIR}/bin/aws" /usr/local/bin/aws || true

echo ""
echo "================================================================="
echo "Provisioning complete!"
echo "Activate venv : source ${VENV_DIR}/bin/activate"
echo "Run Stage 0   : python ${REPO_DIR}/src/stage0_prep/stage0_check_and_clean.py --mode test"
echo "================================================================="
