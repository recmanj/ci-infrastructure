#!/bin/bash
# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

# Installs cd-infrastructure from this checkout into a venv of its own, with the versions in
# requirements.txt, and exports its Python as $CD_INFRASTRUCTURE_PYTHON. The actions run this file from
# beside them, never through a ref, so an action pinned to a commit runs that commit's code.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"

# A step's credentials are not the installer's, which runs package build code.
while IFS= read -r name; do
  case "$name" in *TOKEN* | *AUTH* | *SECRET* | *PASSWORD* | *_KEY | *_KEY_ID) unset "$name" ;; esac
done < <(compgen -e)
# Nor is the configuration of the job: pip and uv would take an index from its environment, and uv from
# the checkout being released, which is the working directory. Kept: where an image has its Pythons, and
# how to reach the network.
while IFS= read -r name; do
  case "$name" in
    UV_PYTHON_INSTALL_DIR | UV_LINK_MODE | UV_NATIVE_TLS | UV_SYSTEM_CERTS | PIP_CERT | PIP_PROXY) ;;
    UV_* | PIP_* | PYTHON* | VIRTUAL_ENV | CD_INFRASTRUCTURE_*) unset "$name" ;;
  esac
done < <(compgen -e)
# A new directory each time, and no cache but its own: a runner may keep files of an earlier job, and
# nothing in them says who wrote them.
dir="$(mktemp -d "${RUNNER_TEMP:?}/cd-infrastructure.XXXXXXXX")"
venv="$dir/venv"
# A copy, without what an earlier build left: setuptools builds in place and would package a stale build/.
mkdir "$dir/source"
cp -r "$root/pyproject.toml" "$root/requirements.txt" "$root/src" "$dir/source/"
find "$dir/source" -name '*.egg-info' -prune -exec rm -rf {} +
cd "$dir/source"
export UV_NO_CONFIG=1 UV_HTTP_TIMEOUT=60 UV_CACHE_DIR="$dir/cache" PIP_CONFIG_FILE=/dev/null PIP_NO_CACHE_DIR=1

if command -v uv >/dev/null 2>&1; then
  uv venv --python-preference only-managed --python 3.12 "$venv"
  uv pip install --python "$venv/bin/python" -r requirements.txt
  uv pip install --python "$venv/bin/python" --no-deps .
else
  python3 -I -m venv "$venv"
  pip=("$venv/bin/python" -m pip install --no-input --timeout 60 --retries 2 --disable-pip-version-check)
  "${pip[@]}" -r requirements.txt
  "${pip[@]}" --no-deps .
fi
cd /
rm -rf "$dir/cache" "$dir/source"
echo "CD_INFRASTRUCTURE_PYTHON=$venv/bin/python" >> "$GITHUB_ENV"
