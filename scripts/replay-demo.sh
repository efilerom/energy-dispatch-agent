#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
export UV_PYTHON_INSTALL_DIR="$PWD/data/emhass/runtime/python"
export UV_CACHE_DIR="$PWD/data/emhass/runtime/cache"
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
runtime=data/emhass/runtime/venv
if [[ ! -x "$runtime/bin/python" ]]; then
    uv python install 3.12
    uv venv --python 3.12 "$runtime"
fi
uv pip install --python "$runtime/bin/python" 'emhass==0.18.11'
python3 -m energy_dispatch import --download
python3 -m experiments.site_sources_replay "$@"
