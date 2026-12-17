<!--
SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)

SPDX-License-Identifier: Apache-2.0
-->

# cd-infrastructure

Releases for the packages that ci-infrastructure tests: rpm, deb, HPC modules, conda and source tarballs.
Experimental; see [docs/releases.rst](docs/releases.rst).

This is a Python package of its own in the ci-infrastructure repository. It depends on ci-infrastructure
at the commit named in [pyproject.toml](pyproject.toml). Nothing outside this directory uses it.

```bash
uv venv && uv pip install -e ".[test]"
.venv/bin/python -m pytest -q
```
