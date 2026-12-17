# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Release legs and their `_release` context."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Final

import pytest
from release_fixtures import (
    CONDA_LEG,
    DEB_INCLUDE,
    DEB_LEG,
    DEB_RELEASE_EXTRA,
    HPC_LEG,
    RPM_LEG,
    TARBALL_LEG,
    write_release_repo,
)

from ci_infrastructure import ci_yml
from ci_infrastructure.hpc.sites import production_roots
from ci_infrastructure.release import ReleaseError, legs
from ci_infrastructure.release.detect import ReleaseEvent
from ci_infrastructure.release.version import parse_tag, rehearsal_version

SHA = "0123456789abcdef0123456789abcdef01234567"


def _event(tag: str | None = "2.5.0-rc1") -> ReleaseEvent:
    v = parse_tag(tag) if tag else rehearsal_version("2.5.0")
    return ReleaseEvent(version=v, sha=SHA, head_sha=SHA)


def test_expand_gives_each_leg_its_release_context(tmp_path: Path) -> None:
    rm = legs.load(write_release_repo(tmp_path))
    [leg] = legs.expand(rm, ["release-rpm"], _event())["release-rpm"]
    ctx = leg["_release"]
    assert "_resolved" not in leg
    assert {k: ctx[k] for k in ("mode", "tag", "version", "pkg_version", "package_name", "prefix", "state")} == {
        "mode": "prerelease",
        "tag": "2.5.0-rc1",
        "version": "2.5.0",
        "pkg_version": "2.5.0~rc1",
        "package_name": "pkg",
        "prefix": "/opt/ecmwf",
        "state": "build",
    }
    assert ctx["filename"] == "pkg-2.5.0~rc1-1.x86_64.rpm"
    assert ctx["leg_id"] == "rpm-rocky-9-gxx-11"
    # Package, tag, leg and commit: an rc2 never meets an rc1 build's names.
    assert ctx["job_key"] == "pkg-2.5.0-rc1-rpm-rocky-9-gxx-11-01234567"
    assert 'set(CPACK_PACKAGE_VERSION "2.5.0~rc1"' in ctx["cpack_overrides"]
    assert json.loads(ctx["build_meta"])["sha"] == SHA


def test_rehearsal_job_key_and_version(tmp_path: Path) -> None:
    rm = legs.load(write_release_repo(tmp_path))
    ctx = legs.expand(rm, ["release-rpm"], _event(None))["release-rpm"][0]["_release"]
    assert (ctx["mode"], ctx["tag"], ctx["filename"]) == ("rehearsal", "", "pkg-2.5.0-1.x86_64.rpm")
    assert ctx["job_key"] == "pkg-rehearsal-rpm-rocky-9-gxx-11-01234567"


def test_package_name_comes_from_release_table(tmp_path: Path) -> None:
    manifest = write_release_repo(tmp_path)
    manifest.write_text(manifest.read_text().replace("[release]\n", '[release]\npackage-name = "pkg-test"\n'))
    ctx = legs.expand(legs.load(manifest), ["release-rpm"], _event())["release-rpm"][0]["_release"]
    assert ctx["filename"] == "pkg-test-2.5.0~rc1-1.x86_64.rpm"


@pytest.mark.parametrize("name", ["-pkg", ".pkg", "pkg name", ""])
def test_a_release_package_name_that_reads_as_an_option_is_refused(tmp_path: Path, name: str) -> None:
    """`-pkg` would name the rpm `-pkg-2.5.0...rpm`, which sha256sum takes for an option."""
    manifest = write_release_repo(tmp_path)
    manifest.write_text(manifest.read_text().replace("[release]\n", f'[release]\npackage-name = "{name}"\n'))
    with pytest.raises(Exception, match="package-name"):
        legs.load(manifest)


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (('options = "release"\n', ""), "needs 'options'"),
        (('options = "release"\n', 'options = "release"\ntests = false\n'), "runs its tests"),
        (('channel = "rpm"', 'channel = "pypi"'), "builds \\['conda', 'deb', 'hpc-module', 'rpm', 'tarball'\\] only"),
        (('channel = "rpm"', 'channel = "hpc-module"'), "builds on 'hpc-atos'"),
        (("eccr.ecmwf.int/public-ci-images/rocky9", "docker.io/rocky9"), "is not from eccr.ecmwf.int/"),
        (("eccr.ecmwf.int/docker-hub-proxy", "docker.io"), "install-test-image"),
        (('install-prefix = "/opt/ecmwf"', 'install-prefix = "/usr/local/apps/pkg"'), "allow-production"),
        (('install-prefix = "/opt/ecmwf"', 'install-prefix = "opt/ecmwf"'), "absolute"),
        (('install-prefix = "/opt/ecmwf"', 'install-prefix = "/opt/../etc"'), "normalised"),
        (('install-prefix = "/opt/ecmwf"', 'install-prefix = "/opt/$HOME"'), "outside"),
        (('install-prefix = "/opt/ecmwf"', 'install-prefix = "/"'), "normalised"),
        (('install-prefix = "/opt/ecmwf"', 'install-prefix = "//usr/local/apps/pkg"'), "normalised"),
        (('install-prefix = "/opt/ecmwf"', 'install-prefix = "//opt/ecmwf"'), "normalised"),
        (('arch = "x86_64"', 'arch = "x86 64"'), "arch"),
        (('arch = "x86_64"', 'arch = "amd64"'), "the rpm name of this arch is 'x86_64'"),
        (('arch = "x86_64"', 'arch = "i386"'), "'i386' is not a rpm architecture"),
        (('job-script = "./.ci/build.sh.j2"', 'job-script = "./.ci/build.sh"'), ".j2 recipe"),
    ],
)
def test_release_leg_validation(tmp_path: Path, change: tuple[str, str], match: str) -> None:
    rm = legs.load(write_release_repo(tmp_path, leg=RPM_LEG.replace(*change)))
    with pytest.raises(ReleaseError, match=match):
        legs.expand(rm, ["release-rpm"], _event())


def test_an_rpm_leg_builds_on_a_runner(tmp_path: Path) -> None:
    manifest = write_release_repo(tmp_path)
    manifest.write_text(
        manifest.read_text().replace("publishes = false\n", 'publishes = false\nexecution = "hpc-atos"\n')
    )
    with pytest.raises(ReleaseError, match="builds on 'runner'"):
        legs.expand(legs.load(manifest), ["release-rpm"], _event())


def test_a_legs_exclude_replaces_the_release_tables(tmp_path: Path) -> None:
    extra = 'exclude = ["bin/tool.py"]\n'
    rm = legs.load(write_release_repo(tmp_path, release_extra=extra))
    [leg] = legs.expand(rm, ["release-rpm"], _event())["release-rpm"]
    assert leg["_release"]["exclude"] == ["bin/tool.py"] and "bin/tool.py" in leg["_release"]["exclude_script"]
    own = RPM_LEG.replace('channel = "rpm"\n', 'channel = "rpm"\nexclude = []\n')
    rm = legs.load(write_release_repo(tmp_path, leg=own, release_extra=extra))
    [leg] = legs.expand(rm, ["release-rpm"], _event())["release-rpm"]
    assert leg["_release"]["exclude"] == [] and leg["_release"]["exclude_script"] == ""


@pytest.mark.parametrize("value", ['"bin/x"', '["/abs"]', '["a/../b"]'])
def test_a_malformed_leg_exclude_is_refused(tmp_path: Path, value: str) -> None:
    own = RPM_LEG.replace('channel = "rpm"\n', f'channel = "rpm"\nexclude = {value}\n')
    with pytest.raises(ReleaseError, match="exclude"):
        legs.expand(legs.load(write_release_repo(tmp_path, leg=own)), ["release-rpm"], _event())


def test_a_package_leg_may_name_its_own_package(tmp_path: Path) -> None:
    named = RPM_LEG.replace('channel = "rpm"\n', 'channel = "rpm"\npackage-name = "pkg-ui"\n')
    assert named != RPM_LEG
    rm = legs.load(write_release_repo(tmp_path, leg=named))
    [leg] = legs.expand(rm, ["release-rpm"], _event())["release-rpm"]
    ctx = leg["_release"]
    assert ctx["package_name"] == "pkg-ui"
    assert ctx["filename"] == "pkg-ui-2.5.0~rc1-1.x86_64.rpm"
    assert ctx["job_key"].startswith("pkg-ui-2.5.0-rc1-")
    assert ctx["leg_id"] == "rpm-pkg-ui-rocky-9-gxx-11"
    assert 'set(CPACK_PACKAGE_NAME "pkg-ui"' in ctx["cpack_overrides"]


def test_a_server_and_a_ui_share_a_platform_and_compiler(tmp_path: Path) -> None:
    ui = RPM_LEG.replace('channel = "rpm"\n', 'channel = "rpm"\npackage-name = "pkg-ui"\n')
    rm = legs.load(write_release_repo(tmp_path, leg=RPM_LEG + ui))
    server, client = (leg["_release"] for leg in legs.expand(rm, ["release-rpm"], _event())["release-rpm"])
    assert (server["leg_id"], client["leg_id"]) == ("rpm-rocky-9-gxx-11", "rpm-pkg-ui-rocky-9-gxx-11")
    assert server["filename"] != client["filename"] and server["job_key"] != client["job_key"]


@pytest.mark.parametrize("name", ['"pkg ui"', '"pkg/ui"', '""', '"-pkg"', '".pkg"', "false", "1"])
def test_a_malformed_leg_package_name_is_refused(tmp_path: Path, name: str) -> None:
    named = RPM_LEG.replace('channel = "rpm"\n', f'channel = "rpm"\npackage-name = {name}\n')
    with pytest.raises(ReleaseError, match="package-name"):
        legs.expand(legs.load(write_release_repo(tmp_path, leg=named)), ["release-rpm"], _event())


@pytest.mark.parametrize("name", ["-pkg", ".pkg", "lib foo"])
def test_a_package_name_that_cannot_name_a_release_is_no_default(tmp_path: Path, name: str) -> None:
    manifest = write_release_repo(tmp_path)
    text = manifest.read_text()
    assert text.count('name = "pkg"\n') == 1
    manifest.write_text(text.replace('name = "pkg"\n', f'name = "{name}"\n'))
    with pytest.raises(ReleaseError, match=r"cannot name a release package .*set \[release\] package-name"):
        legs.load(manifest)


def test_an_hpc_leg_may_not_name_its_package(tmp_path: Path) -> None:
    named = HPC_LEG.replace('channel = "hpc-module"\n', 'channel = "hpc-module"\npackage-name = "other"\n')
    assert named != HPC_LEG
    with pytest.raises(ReleaseError, match="an HPC module is named by"):
        legs.expand(
            legs.load(write_release_repo(tmp_path, leg=RPM_LEG + named)), ["release-rpm", "release-hpc"], _event()
        )


def test_install_test_packages_reach_the_release_context(tmp_path: Path) -> None:
    rm = legs.load(write_release_repo(tmp_path))
    [leg] = legs.expand(rm, ["release-rpm"], _event())["release-rpm"]
    assert leg["_release"]["install_test_packages"] == ["epel-release"]
    rm = legs.load(write_release_repo(tmp_path, leg=RPM_LEG.replace('install-test-packages = ["epel-release"]\n', "")))
    [leg] = legs.expand(rm, ["release-rpm"], _event())["release-rpm"]
    assert leg["_release"]["install_test_packages"] == []


@pytest.mark.parametrize(
    "value", ['"epel-release"', '["-y"]', '["x.rpm"]', '["a b"]', '["../x"]', '["pkg-"]', '["epel-release", 1]']
)
def test_install_test_packages_are_package_names_only(tmp_path: Path, value: str) -> None:
    leg = RPM_LEG.replace('install-test-packages = ["epel-release"]', f"install-test-packages = {value}")
    rm = legs.load(write_release_repo(tmp_path, leg=leg))
    with pytest.raises(ReleaseError, match="a list of distribution package names"):
        legs.expand(rm, ["release-rpm"], _event())


def test_an_hpc_leg_takes_no_install_test_packages(tmp_path: Path) -> None:
    with pytest.raises(ReleaseError, match="an HPC install test loads modules, installs nothing"):
        _hpc(tmp_path, leg=HPC_LEG + 'install-test-packages = ["epel-release"]\n')


def test_an_rpm_legs_repos_reach_the_release_context(tmp_path: Path) -> None:
    for n, (line, repos) in enumerate([("", []), ('install-test-repos = ["powertools"]\n', ["powertools"])]):
        rm = legs.load(write_release_repo(tmp_path / str(n), leg=RPM_LEG + line))
        [leg] = legs.expand(rm, ["release-rpm"], _event())["release-rpm"]
        assert leg["_release"]["install_test_repos"] == repos


@pytest.mark.parametrize("value", ['"powertools"', '["*"]', '["-x"]', '["a b"]', '["https://example.org/x"]', "[1]"])
def test_install_test_repos_are_repository_ids(tmp_path: Path, value: str) -> None:
    rm = legs.load(write_release_repo(tmp_path, leg=RPM_LEG + f"install-test-repos = {value}\n"))
    with pytest.raises(ReleaseError, match="a list of dnf repository ids"):
        legs.expand(rm, ["release-rpm"], _event())


def test_only_an_rpm_leg_takes_repos(tmp_path: Path) -> None:
    repos = 'install-test-repos = ["powertools"]\n'
    with pytest.raises(ReleaseError, match="only an rpm leg installs with dnf"):
        _deb(tmp_path, leg=DEB_LEG + repos)
    with pytest.raises(ReleaseError, match="install-test-repos: an HPC install test loads modules"):
        _hpc(tmp_path / "hpc", leg=HPC_LEG + repos)


APT_SOURCE: Final = (
    "deb [check-valid-until=no] http://snapshot.debian.org/archive/debian-security/20260815T000000Z"
    " bullseye-security main"
)


def test_a_deb_legs_apt_sources_reach_the_release_context(tmp_path: Path) -> None:
    [leg] = _deb(tmp_path)
    assert leg["_release"]["install_test_apt_sources"] == []
    main = "deb https://deb.debian.org/debian bullseye main contrib"
    [leg] = _deb(tmp_path, leg=DEB_LEG + f'install-test-apt-sources = ["{APT_SOURCE}", "{main}"]\n')
    assert leg["_release"]["install_test_apt_sources"] == [APT_SOURCE, main]


@pytest.mark.parametrize(
    "value",
    [
        '"deb http://deb.debian.org/debian bullseye main"',
        '["deb [trusted=yes] http://deb.debian.org/debian bullseye main"]',
        '["deb http://example.org/debian bullseye main"]',
        '["deb http://deb.debian.org.example.org/debian bullseye main"]',
        '["deb http://deb.debian.org/../debian bullseye main"]',
        '["deb-src http://deb.debian.org/debian bullseye main"]',
        '["deb http://deb.debian.org/debian bullseye"]',
        '["deb http://deb.debian.org/debian bullseye main, deb http://deb.debian.org/debian x main"]',
        '["deb http://deb.debian.org/debian bullseye main\\ndeb http://example.org/ x main"]',
        "[1]",
    ],
)
def test_install_test_apt_sources_are_signed_sources_on_debians_hosts(tmp_path: Path, value: str) -> None:
    with pytest.raises(ReleaseError, match="a list of one-line apt sources"):
        _deb(tmp_path, leg=DEB_LEG + f"install-test-apt-sources = {value}\n")


def test_only_a_deb_leg_takes_apt_sources(tmp_path: Path) -> None:
    sources = f'install-test-apt-sources = ["{APT_SOURCE}"]\n'
    with pytest.raises(ReleaseError, match="only a deb leg installs with apt"):
        legs.expand(legs.load(write_release_repo(tmp_path, leg=RPM_LEG + sources)), ["release-rpm"], _event())
    with pytest.raises(ReleaseError, match="install-test-apt-sources: an HPC install test loads modules"):
        _hpc(tmp_path / "hpc", leg=HPC_LEG + sources)


def test_an_rpm_leg_has_no_runpath_roots(tmp_path: Path) -> None:
    rm = legs.load(write_release_repo(tmp_path))
    [leg] = legs.expand(rm, ["release-rpm"], _event())["release-rpm"]
    assert leg["_release"]["runpath_roots"] == []


# --- deb legs --------------------------------------------------------------------------------------------


def _deb(tmp_path: Path, tag: str | None = "2.5.0-rc1", leg: str = DEB_LEG, extra: str = DEB_RELEASE_EXTRA) -> Any:
    rm = legs.load(write_release_repo(tmp_path, leg=RPM_LEG + leg, release_extra=extra))
    return legs.expand(rm, ["release-deb"], _event(tag))["release-deb"]


def test_a_deb_leg_gets_debians_file_name_and_version(tmp_path: Path) -> None:
    [leg] = _deb(tmp_path)
    ctx = leg["_release"]
    assert (ctx["channel"], ctx["cpack_generator"]) == ("deb", "DEB")
    assert (ctx["pkg_version"], ctx["pkg_release"]) == ("2.5.0~rc1", "1")
    assert ctx["filename"] == "pkg_2.5.0~rc1-1_amd64.deb"
    assert ctx["leg_id"] == "deb-ubuntu-24.04-gxx-13"
    assert ctx["nexus_target"] == "ubuntu-24.04"
    assert ctx["runpath_roots"] == []
    assert 'set(CPACK_DEBIAN_FILE_NAME "DEB-DEFAULT" CACHE STRING "" FORCE)' in ctx["cpack_overrides"]
    assert 'set(CPACK_DEBIAN_PACKAGE_MAINTAINER "software@ecmwf.int" CACHE STRING "" FORCE)' in ctx["cpack_overrides"]
    assert "CPACK_RPM" not in ctx["cpack_overrides"]
    assert json.loads(ctx["build_meta"])["filename"] == "pkg_2.5.0~rc1-1_amd64.deb"


def test_a_deb_rehearsal_has_the_plain_version(tmp_path: Path) -> None:
    [leg] = _deb(tmp_path, tag=None)
    assert leg["_release"]["filename"] == "pkg_2.5.0-1_amd64.deb"


def test_one_kind_may_hold_rpm_and_deb_legs(tmp_path: Path) -> None:
    rm = legs.load(
        write_release_repo(
            tmp_path, leg=RPM_LEG + DEB_INCLUDE.format(kind="release-rpm"), release_extra=DEB_RELEASE_EXTRA
        )
    )
    out = legs.expand(rm, ["release-rpm"], _event())["release-rpm"]
    assert [leg["_release"]["filename"] for leg in out] == ["pkg-2.5.0~rc1-1.x86_64.rpm", "pkg_2.5.0~rc1-1_amd64.deb"]


@pytest.mark.parametrize(
    ("change", "extra", "match"),
    [
        (('arch = "amd64"', 'arch = "x86_64"'), DEB_RELEASE_EXTRA, "the deb name of this arch is 'amd64'"),
        (('arch = "amd64"', 'arch = "aarch64"'), DEB_RELEASE_EXTRA, "the deb name of this arch is 'arm64'"),
        (('arch = "amd64"', 'arch = "i686"'), DEB_RELEASE_EXTRA, "'i686' is not a deb architecture"),
        (('nexus-target = "ubuntu-24.04"\n', ""), DEB_RELEASE_EXTRA, "needs 'nexus-target'"),
        (("eccr.ecmwf.int/docker-hub-proxy", "docker.io"), DEB_RELEASE_EXTRA, "install-test-image"),
        (
            ('install-prefix = "/opt/ecmwf"', 'install-prefix = "/usr/local/apps/pkg"'),
            DEB_RELEASE_EXTRA,
            "allow-production",
        ),
        (("", ""), "", "a deb needs \\[release\\] maintainer"),
        (("", ""), DEB_RELEASE_EXTRA + 'package-name = "Pkg"\n', "a deb's package name must match"),
        (("", ""), DEB_RELEASE_EXTRA + 'package-name = "pkg_x"\n', "a deb's package name must match"),
    ],
)
def test_deb_leg_validation(tmp_path: Path, change: tuple[str, str], extra: str, match: str) -> None:
    with pytest.raises(ReleaseError, match=match):
        _deb(tmp_path, leg=DEB_LEG.replace(*change), extra=extra)


def test_a_deb_leg_builds_on_a_runner(tmp_path: Path) -> None:
    leg = DEB_LEG.replace("publishes = false\n", 'publishes = false\nexecution = "hpc-atos"\n')
    with pytest.raises(ReleaseError, match="the deb channel builds on 'runner'"):
        _deb(tmp_path, leg=leg)


@pytest.mark.parametrize("root", production_roots())
def test_each_production_root_is_a_plain_prefix_refused_without_allow_production(root: str) -> None:
    assert legs.check_install_prefix(root, allow_production=True) == root
    with pytest.raises(ReleaseError, match="allow-production"):
        legs.check_install_prefix(f"{root}/pkg")


# --- hpc-module legs ------------------------------------------------------------------------------------


def _hpc(tmp_path: Path, tag: str | None = "2.5.0-rc1", leg: str = HPC_LEG, **kw: Any) -> dict[str, Any]:
    rm = legs.load(write_release_repo(tmp_path, leg=RPM_LEG + leg))
    [out] = legs.expand(rm, ["release-rpm", "release-hpc"], _event(tag), **kw)["release-hpc"]
    return out


def test_an_hpc_leg_installs_under_the_dry_run_root(tmp_path: Path) -> None:
    leg = _hpc(tmp_path)
    ctx = leg["_release"]
    assert ctx["channel"] == "hpc-module" and ctx["cpack_generator"] == ""
    assert ctx["prefix"] == "$SCRATCH/cd-v3-dry-run/pkg/2.5.0-rc1/GNU/8.5"
    # One shell word that expands $SCRATCH and nothing else.
    assert ctx["prefix_sh"] == '"$SCRATCH"/cd-v3-dry-run/pkg/2.5.0-rc1/GNU/8.5'
    assert ctx["leg_id"] == "hpc-hpc-atos-gnu-gxx-8"
    # Package, tag, leg and commit: also the SLURM job name (ci-<job_key>), so rc2 never reattaches to rc1.
    assert ctx["job_key"] == "pkg-2.5.0-rc1-hpc-hpc-atos-gnu-gxx-8-01234567"
    assert ctx["filename"] == "pkg-2.5.0-rc1-hpc-hpc-atos-gnu-gxx-8.tar.zst"
    assert ctx["module"] == {"name": "pkg", "version": "2.5.0-rc1", "tag": ""}
    # What the install test lets a RUNPATH name besides the prefix: the module tree.
    assert ctx["runpath_roots"] == ["/usr/local/apps"]
    meta = json.loads(ctx["build_meta"])
    assert meta["site"] == "ac-batch" and meta["modules"][2] == "load gcc/old"
    assert "_resolved" not in leg


def test_the_hpc_version_dir_is_the_tag_as_pushed(tmp_path: Path) -> None:
    ctx = _hpc(tmp_path, "2.5.0-RC1")["_release"]
    assert ctx["prefix"].endswith("/pkg/2.5.0-RC1/GNU/8.5")
    assert ctx["job_key"] == "pkg-2.5.0-rc1-hpc-hpc-atos-gnu-gxx-8-01234567"


def test_a_release_is_tagged_new_and_a_rehearsal_has_the_project_version(tmp_path: Path) -> None:
    assert _hpc(tmp_path, "2.5.0", allow_production=True)["_release"]["module"]["tag"] == "new"
    ctx = _hpc(tmp_path, None)["_release"]
    assert ctx["prefix"] == "$SCRATCH/cd-v3-dry-run/pkg/2.5.0/GNU/8.5"
    assert ctx["job_key"] == "pkg-rehearsal-hpc-hpc-atos-gnu-gxx-8-01234567"


def _tarball(tmp_path: Path, leg: str = TARBALL_LEG, tag: str | None = "2.5.0-rc1") -> dict[str, Any]:
    rm = legs.load(write_release_repo(tmp_path, leg=RPM_LEG + leg, release_extra='exclude = ["lib/x"]\n'))
    [out] = legs.expand(rm, ["release-tarball"], _event(tag))["release-tarball"]
    ctx: dict[str, Any] = out["_release"]
    return ctx


def test_a_tarball_leg_has_the_projects_file_name(tmp_path: Path) -> None:
    ctx = _tarball(tmp_path)
    assert (ctx["filename"], ctx["cpack_generator"]) == ("pkg-2.5.0-Source.tar.gz", "TGZ")
    assert (ctx["nexus_target"], ctx["exclude"]) == ("", [])
    # The rc is in the artifact's name only.
    assert ctx["job_key"] == "pkg-2.5.0-rc1-tarball-rocky-9-gxx-11-01234567"
    named = TARBALL_LEG.replace('channel = "tarball"', 'channel = "tarball"\npackage-name = "Pkg"')
    assert _tarball(tmp_path, named, tag=None)["filename"] == "Pkg-2.5.0-Source.tar.gz"


@pytest.mark.parametrize(
    "line",
    [
        'arch = "x86_64"',
        'nexus-target = "rocky-9"',
        'install-prefix = "/opt/ecmwf"',
        'install-test-image = "eccr.ecmwf.int/docker-hub-proxy/rockylinux/rockylinux:9"',
        'install-test-command = "true"',
        'install-test-packages = ["epel-release"]',
        'install-test-repos = ["crb"]',
        "install-test-apt-sources = []",
        'exclude = ["lib/x"]',
    ],
)
def test_a_tarball_leg_takes_no_package_field(tmp_path: Path, line: str) -> None:
    leg = TARBALL_LEG.replace('channel = "tarball"', f'channel = "tarball"\n{line}')
    with pytest.raises(ReleaseError, match="neither installed nor published"):
        _tarball(tmp_path, leg)


def test_a_repo_has_one_tarball(tmp_path: Path) -> None:
    include = TARBALL_LEG[TARBALL_LEG.index("[[matrix") :].replace("rocky-9", "rocky-8")
    with pytest.raises(ReleaseError, match=r"both make pkg-2\.5\.0-Source\.tar\.gz"):
        _tarball(tmp_path, TARBALL_LEG + include)


def test_a_tarball_leg_shares_no_kind_with_a_package(tmp_path: Path) -> None:
    include = TARBALL_LEG[TARBALL_LEG.index("[[matrix") :].replace("release-tarball", "release-rpm")
    rm = legs.load(write_release_repo(tmp_path, leg=RPM_LEG + include.replace("rocky-9", "rocky-8")))
    with pytest.raises(ReleaseError, match="a tarball leg needs a kind of its own"):
        legs.expand(rm, ["release-rpm"], _event())


def _conda(tmp_path: Path, leg: str = CONDA_LEG, tag: str | None = "2.5.0-rc1") -> list[dict[str, Any]]:
    rm = legs.load(write_release_repo(tmp_path, leg=RPM_LEG + leg, release_extra='exclude = ["lib/x"]\n'))
    return [x["_release"] for x in legs.expand(rm, ["release-conda"], _event(tag))["release-conda"]]


def test_a_conda_leg_has_the_recipes_version(tmp_path: Path) -> None:
    [ctx] = _conda(tmp_path)
    assert (ctx["pkg_version"], ctx["filename"], ctx["exclude"]) == ("2.5.0rc1", "pkg-2.5.0rc1-*", [])
    assert (ctx["conda_dir"], ctx["variant_configs"], ctx["channels"]) == (".cd/conda", [], ["conda-forge"])
    assert ctx["job_key"] == "pkg-2.5.0-rc1-conda-linux-64-01234567"
    assert _conda(tmp_path, tag=None)[0]["pkg_version"] == "2.5.0"


def test_a_conda_leg_may_add_ecmwfs_channel(tmp_path: Path) -> None:
    url = "https://nexus-test.ecmwf.int/repository/conda-ecmwf-public"
    [ctx] = _conda(tmp_path, CONDA_LEG + f'channels = ["{url}"]\n')
    assert ctx["channels"] == ["conda-forge", url]


def test_a_conda_leg_per_python(tmp_path: Path) -> None:
    include = CONDA_LEG[CONDA_LEG.index("[[matrix") :]
    py = [f'python-version = "3.{n}"\nvariant-configs = ["common.yaml", "py3{n}.yaml"]\n' for n in (12, 13)]
    ctxs = _conda(tmp_path, CONDA_LEG + py[0] + include + py[1])
    assert [c["leg_id"] for c in ctxs] == ["conda-linux-64-py3.12", "conda-linux-64-py3.13"]
    assert ctxs[1]["variant_configs"] == ["common.yaml", "py313.yaml"]


@pytest.mark.parametrize(
    ("old", "new", "match"),
    [
        ('platform = "linux-64"', 'platform = "osx-arm64"', "a conda leg builds"),
        ('channel = "conda"', 'channel = "conda"\nnexus-target = "x"', "a conda leg takes only"),
        ('channel = "conda"', 'channel = "conda"\njob-script = "./.ci/build.sh.j2"', "a conda leg takes only"),
        ('channel = "conda"', 'channel = "conda"\nconda-dir = "../x"', "conda-dir"),
        ('channel = "conda"', 'channel = "conda"\nconda-dir = "/x"', "conda-dir"),
        ('channel = "conda"', 'channel = "conda"\nvariant-configs = ["a b.yaml"]', "variant-configs"),
        ('channel = "conda"', 'channel = "conda"\nvariant-configs = ["../a.yaml"]', "variant-configs"),
        ('channel = "conda"', 'channel = "conda"\npackage-name = "Pkg"', "conda package's name"),
        ('channel = "conda"', 'channel = "conda"\nchannels = ["https://example.org/c"]', "besides conda-forge only"),
        ('channel = "conda"', 'channel = "conda"\nchannels = "conda-forge"', "besides conda-forge only"),
        ('install-test-command = "pkg-version"', "", "needs 'install-test-command'"),
        ('\ncontainer = "eccr.ecmwf.int/', '\ncontainer = "docker.io/', "is not from"),
        ('install-test-image = "eccr.ecmwf.int/', 'install-test-image = "docker.io/', "is not from"),
    ],
)
def test_conda_leg_validation(tmp_path: Path, old: str, new: str, match: str) -> None:
    assert old in CONDA_LEG
    with pytest.raises(ReleaseError, match=match):
        _conda(tmp_path, CONDA_LEG.replace(old, new))


def test_release_kinds_are_no_jobs_of_the_generated_ci_yml(tmp_path: Path) -> None:
    rm = legs.load(write_release_repo(tmp_path, leg=RPM_LEG + HPC_LEG))
    assert {"release-rpm", "release-hpc"} <= set(rm.m.matrices)
    assert not [k for k in ci_yml.ci_kinds(rm.m) if k.startswith("release-")]


def test_an_install_test_in_the_deployers_image_is_refused(tmp_path: Path) -> None:
    image = 'install-test-image = "eccr.ecmwf.int/private-ci-images-atos-deployer/ubuntu24.04-hpc-runner:latest"'
    leg = re.sub(r'install-test-image = "[^"]+"', image, RPM_LEG)
    assert leg != RPM_LEG
    with pytest.raises(ReleaseError, match="an install test never runs as the deployer"):
        legs.expand(legs.load(write_release_repo(tmp_path, leg=leg)), ["release-rpm"], _event())
    # On an HPC leg too, which has no install-test image of its own.
    with pytest.raises(ReleaseError, match="an install test never runs as the deployer"):
        _hpc(tmp_path / "hpc", leg=HPC_LEG + image + "\n")


def test_a_leg_in_the_deployers_image_is_refused(tmp_path: Path) -> None:
    leg = HPC_LEG.replace("private-ci-images-atos-citester/", "private-ci-images-atos-deployer/")
    assert leg != HPC_LEG
    with pytest.raises(ReleaseError, match="a build never runs as the deployer"):
        _hpc(tmp_path, leg=leg)


_LUMI_LEG = HPC_LEG.replace('site = "ac-batch"', 'site = "lumi"')


def test_a_site_without_a_production_root_takes_only_a_variable_root(tmp_path: Path) -> None:
    ctx = _hpc(tmp_path, leg=_LUMI_LEG)["_release"]
    assert ctx["prefix"] == "$SCRATCH/cd-v3-dry-run-lumi/pkg/2.5.0-rc1/GNU/8.5"
    assert ctx["runpath_roots"] == []
    with pytest.raises(ReleaseError, match="site 'lumi' has no production-root"):
        _hpc(tmp_path, leg=_LUMI_LEG, hpc_root="/appl/local/x", allow_production=True)


def test_ag_shares_no_scratch_prefix_with_the_other_clusters(tmp_path: Path) -> None:
    """$SCRATCH may be one file system for both: v2 too gave its ag dry runs a directory of their own."""
    ag = HPC_LEG.replace('site = "ac-batch"', 'site = "ag-batch"')
    assert _hpc(tmp_path / "a", leg=ag)["_release"]["prefix"] == "$SCRATCH/cd-v3-dry-run-ag-batch/pkg/2.5.0-rc1/GNU/8.5"
    production = _hpc(tmp_path / "b", leg=ag, hpc_root="/usr/local/apps", allow_production=True)["_release"]
    assert production["prefix"] == "/usr/local/apps/pkg/2.5.0-rc1/GNU/8.5"


def test_a_site_sites_yml_does_not_list_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ReleaseError, match="site 'elsewhere' is not in sites.yml"):
        _hpc(tmp_path, leg=HPC_LEG.replace('site = "ac-batch"', 'site = "elsewhere"'))


@pytest.mark.parametrize("root", ["/ec/res4/scratch/me/cd", "$HOME/cd-v3", "$HPCPERM/x/y"])
def test_another_hpc_root(tmp_path: Path, root: str) -> None:
    assert _hpc(tmp_path, hpc_root=root)["_release"]["prefix"] == f"{root}/pkg/2.5.0-rc1/GNU/8.5"


@pytest.mark.parametrize(
    ("root", "match"),
    [
        ("/usr/local/apps", "allow-production"),
        ("$SCRATCH/github-ci/x", "CI work tree"),
        ("$SCRATCH", "must be"),
        ("$FOO/x", "must be"),
        ("cd-v3", "must be"),
        ("$SCRATCH/../x", "normalised"),
        ("$SCRATCH/a b", "must be"),
        ('$SCRATCH/x";rm', "must be"),
    ],
)
def test_a_bad_hpc_root_is_refused(tmp_path: Path, root: str, match: str) -> None:
    with pytest.raises(ReleaseError, match=match):
        _hpc(tmp_path, hpc_root=root)


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (('install-prefix = "{root}/{package}/{version}/GNU/8.5"', 'install-prefix = "/opt/x"'), "starts with"),
        (('/{version}/GNU/8.5"', '/{version}/../8.5"'), "only /<component>"),
        (('/{version}/GNU/8.5"', '/{version}GNU"'), "only /<component>"),
        (('install-test-command = "bin/pkg-version"', 'install-test-command = "/opt/bin/x"'), "relative"),
        (('"load cmake"]', '"load cmake; rm -rf /"]'), "modules"),
        (('site = "ac-batch"\n', ""), "needs 'site'"),
        (('options = "release"\n', ""), "needs 'options'"),
        (('container = "eccr.ecmwf.int/', 'container = "docker.io/'), "not from eccr"),
        (('channel = "hpc-module"', 'channel = "rpm"'), "builds on 'runner'"),
    ],
)
def test_hpc_leg_validation(tmp_path: Path, change: tuple[str, str], match: str) -> None:
    with pytest.raises(ReleaseError, match=match):
        _hpc(tmp_path, leg=HPC_LEG.replace(*change))


def test_two_hpc_legs_installing_one_prefix_are_refused(tmp_path: Path) -> None:
    twin = HPC_LEG.split("\n\n", 1)[1].replace('cxx-compiler = "g++-8"', 'cxx-compiler = "g++-9"')
    rm = legs.load(write_release_repo(tmp_path, leg=RPM_LEG + HPC_LEG + twin))
    with pytest.raises(ReleaseError, match="both make the HPC prefix"):
        legs.expand(rm, ["release-hpc"], _event())
    # Another site has a tree of its own.
    elsewhere = twin.replace('site = "ac-batch"', 'site = "ag-batch"')
    rm = legs.load(write_release_repo(tmp_path / "ag", leg=RPM_LEG + HPC_LEG + elsewhere))
    assert len(legs.expand(rm, ["release-hpc"], _event())["release-hpc"]) == 2


@pytest.mark.parametrize(
    ("prefix", "word"),
    [
        ("$SCRATCH/a/b", '"$SCRATCH"/a/b'),
        ("/opt/ecmwf", "/opt/ecmwf"),
        ("/opt/a+b", "/opt/a+b"),
    ],
)
def test_prefix_shell_word(prefix: str, word: str) -> None:
    assert legs.prefix_shell_word(prefix) == word


def test_only_release_kinds_expand(tmp_path: Path) -> None:
    rm = legs.load(write_release_repo(tmp_path))
    with pytest.raises(ReleaseError, match="not a release kind"):
        legs.expand(rm, ["build"], _event())
    with pytest.raises(ReleaseError, match="no \\[matrix.release-deb\\]"):
        legs.expand(rm, ["release-deb"], _event())


def test_duplicate_leg_ids_are_refused(tmp_path: Path) -> None:
    rm = legs.load(
        write_release_repo(tmp_path, leg=RPM_LEG + RPM_LEG.replace('options = "release"', 'options = "other"'))
    )
    with pytest.raises(ReleaseError, match="share the leg id"):
        legs.expand(rm, ["release-rpm"], _event())


def test_two_legs_publishing_one_file_are_refused(tmp_path: Path) -> None:
    # Different leg ids (compiler), same nexus-target and rpm filename.
    twin = RPM_LEG.replace('cxx-compiler = "g++-11"', 'cxx-compiler = "g++-12"')
    rm = legs.load(write_release_repo(tmp_path, leg=RPM_LEG + twin))
    with pytest.raises(ReleaseError, match=r"both make pkg-2\.5\.0~rc1-1\.x86_64\.rpm to nexus-target 'rocky-9'"):
        legs.expand(rm, ["release-rpm"], _event())
    # Another nexus-target is another file.
    other = twin.replace('nexus-target = "rocky-9"', 'nexus-target = "rocky-9-other"')
    rm = legs.load(write_release_repo(tmp_path, leg=RPM_LEG + other))
    assert len(legs.expand(rm, ["release-rpm"], _event())["release-rpm"]) == 2


def test_source_deps_are_the_string_release_refs(tmp_path: Path) -> None:
    rm = legs.load(write_release_repo(tmp_path))
    assert legs.source_deps(rm) == [{"repo": "o/ecbuild", "package": "ecbuild", "ref": "3.16.0"}]


def test_a_compiled_source_dep_is_refused(tmp_path: Path) -> None:
    manifest = write_release_repo(tmp_path)
    manifest.write_text(manifest.read_text().replace("release-ref = false", 'release-ref = "1.0.0"'))
    with pytest.raises(ReleaseError, match="compiled dep"):
        legs.source_deps(legs.load(manifest))


def test_a_manifest_without_release_is_not_a_release_manifest(tmp_path: Path) -> None:
    manifest = tmp_path / ".ci" / "manifest.toml"
    manifest.parent.mkdir()
    manifest.write_text('[package]\nname = "p"\nrepo = "o/p"\nvisibility = "private"\ncompiler-inputs = []\n')
    with pytest.raises(ReleaseError, match="no \\[release\\] table"):
        legs.load(manifest)


@pytest.mark.parametrize(("raw", "out"), [("g++-11", "gxx-11"), ("a/b c", "a_b_c"), ("x.y-z_1", "x.y-z_1")])
def test_sanitise_id(raw: str, out: str) -> None:
    assert legs.sanitise_id(raw) == out
