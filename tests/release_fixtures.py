# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""A consumer repo with a release kind, shaped like eckit-cd-test, for the CD v3 tests."""

from __future__ import annotations

import shutil
import textwrap
from pathlib import Path
from typing import Final

REPO_ROOT: Final = Path(__file__).resolve().parents[1]
SAMPLE_WORKFLOW: Final = REPO_ROOT / "samples" / "cd" / "cd.yml"

RECIPE: Final = textwrap.dedent(
    """\
    {% extends "ci-infrastructure/cmake-all-lanes.sh.j2" %}
    {% block cmake_args %}
    -DCMAKE_C_FLAGS={{ c_flags | quote }} \\
    -DCMAKE_CXX_FLAGS={{ cxx_flags | quote }} \\
    {% endblock %}
    """
)

RPM_LEG: Final = """
[[matrix.release-rpm.include]]
job-script = "./.ci/build.sh.j2"
channel = "rpm"
platform = "rocky-9"
cxx-compiler = "g++-11"
c-compiler = "gcc-11"
container = "eccr.ecmwf.int/public-ci-images/rocky9-gcc11-gfortran11:latest"
runs-on = "arc-runner-very-large"
build-type = "Release"
options = "release"
install-prefix = "/opt/ecmwf"
arch = "x86_64"
nexus-target = "rocky-9"
install-test-image = "eccr.ecmwf.int/docker-hub-proxy/rockylinux/rockylinux:9"
install-test-command = "/opt/ecmwf/bin/pkg-version"
install-test-packages = ["epel-release"]
c-flags = "-fno-fast-math"
cxx-flags = "-fno-fast-math"
"""

#: A deb leg of the kind named by {kind}; DEB_LEG puts it in its own, [matrix.release-deb].
DEB_INCLUDE: Final = """
[[matrix.{kind}.include]]
job-script = "./.ci/build.sh.j2"
channel = "deb"
platform = "ubuntu-24.04"
cxx-compiler = "g++-13"
c-compiler = "gcc-13"
container = "eccr.ecmwf.int/public-ci-images/ubuntu24.04-gcc13-gfortran13:latest"
runs-on = "arc-runner-very-large"
build-type = "Release"
options = "release"
install-prefix = "/opt/ecmwf"
arch = "amd64"
nexus-target = "ubuntu-24.04"
install-test-image = "eccr.ecmwf.int/docker-hub-proxy/library/ubuntu:24.04"
install-test-command = "/opt/ecmwf/bin/pkg-version"
c-flags = "-fno-fast-math"
cxx-flags = "-fno-fast-math"
"""

#: The [matrix.release-deb] kind with one leg; append it to RPM_LEG, with DEB_RELEASE_EXTRA.
DEB_LEG: Final = '\n[matrix.release-deb]\npackages = ["pkg-release"]\npublishes = false\n' + DEB_INCLUDE.format(
    kind="release-deb"
)
#: A deb needs a maintainer.
DEB_RELEASE_EXTRA: Final = 'maintainer = "software@ecmwf.int"\n'

#: The [matrix.release-tarball] kind with one leg; append it to RPM_LEG.
TARBALL_LEG: Final = """
[matrix.release-tarball]
packages = ["pkg-release"]
publishes = false

[[matrix.release-tarball.include]]
job-script = "./.ci/build.sh.j2"
channel = "tarball"
platform = "rocky-9"
cxx-compiler = "g++-11"
c-compiler = "gcc-11"
container = "eccr.ecmwf.int/public-ci-images/rocky9-gcc11-gfortran11:latest"
runs-on = "arc-runner-very-large"
build-type = "Release"
options = "release"
c-flags = "-fno-fast-math"
cxx-flags = "-fno-fast-math"
"""

#: The [matrix.release-conda] kind with one leg; append it to RPM_LEG.
CONDA_LEG: Final = """
[matrix.release-conda]
packages = ["pkg-release"]
publishes = false

[[matrix.release-conda.include]]
channel = "conda"
platform = "linux-64"
container = "eccr.ecmwf.int/docker-hub-proxy/condaforge/miniforge3:26.9.4-2"
runs-on = "arc-runner-very-large"
install-test-image = "eccr.ecmwf.int/docker-hub-proxy/condaforge/miniforge3:26.9.4-2"
install-test-command = "pkg-version"
"""

#: The [matrix.release-hpc] kind with one leg, shaped like eckit-cd-test's; append it to RPM_LEG.
HPC_LEG: Final = """
[matrix.release-hpc]
packages = ["pkg-release"]
publishes = false
execution = "hpc-atos"

[[matrix.release-hpc.include]]
job-script = "./.ci/build.sh.j2"
channel = "hpc-module"
platform = "hpc-atos-gnu"
cxx-compiler = "g++-8"
c-compiler-binary = "gcc"
cxx-compiler-binary = "g++"
runs-on = "hpc"
container = "eccr.ecmwf.int/private-ci-images-atos-citester/ubuntu24.04-hpc-runner:latest"
site = "ac-batch"
modules = ["load prgenv/gnu", "unload gcc", "load gcc/old", "load cmake"]
time = "01:00:00"
build-type = "Release"
options = "release"
install-prefix = "{root}/{package}/{version}/GNU/8.5"
install-test-command = "bin/pkg-version"
c-flags = "-fno-fast-math"
cxx-flags = "-fno-fast-math"
"""

MANIFEST: Final = """
[package]
name = "pkg"
repo = "o/pkg"
visibility = "{visibility}"
compiler-inputs = ["cxx-compiler"]

[release]
summary = "A package"
license = "Apache-2.0"
vendor = "ECMWF"
{release_extra}
[[deps]]
repo = "o/ecbuild"
package = "ecbuild"
ref = "develop"
compiler-inputs = []
release-ref = "{ecbuild_ref}"

[[deps]]
repo = "o/stack"
package = ["libaec"]
ref = "master"
compiler-inputs = ["cxx-compiler"]
release-ref = false

[packages.pkg-release]
compiler-inputs = ["cxx-compiler"]

[[matrix.build.include]]
job-script = "./.ci/build.sh.j2"
platform = "rocky-9"
cxx-compiler = "g++-11"
c-compiler = "gcc-11"
build-type = "RelWithDebInfo"
c-flags = ""
cxx-flags = ""

[matrix.release-rpm]
packages = ["pkg-release"]
publishes = false
"""


def write_release_repo(
    root: Path,
    *,
    version: str = "2.5.0",
    ecbuild_ref: str = "3.16.0",
    leg: str = RPM_LEG,
    visibility: str = "private",
    workflow: str | None = None,
    release_extra: str = "",
) -> Path:
    """The repo at `root`: manifest, recipe, VERSION (no newline) and .github/workflows/cd-v3.yml."""
    ci = root / ".ci"
    ci.mkdir(parents=True, exist_ok=True)
    manifest = ci / "manifest.toml"
    manifest.write_text(
        MANIFEST.format(ecbuild_ref=ecbuild_ref, visibility=visibility, release_extra=release_extra) + leg
    )
    (ci / "build.sh.j2").write_text(RECIPE)
    (root / "VERSION").write_text(version)
    wf = root / ".github" / "workflows" / "cd-v3.yml"
    wf.parent.mkdir(parents=True, exist_ok=True)
    if workflow is None:
        shutil.copyfile(SAMPLE_WORKFLOW, wf)
    else:
        wf.write_text(workflow)
    return manifest
