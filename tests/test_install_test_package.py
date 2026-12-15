# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""actions/install-test-package's script, its package managers stubbed: what it checks, and its receipt."""

from __future__ import annotations

import hashlib
import io
import json
import stat
import subprocess
import tarfile
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
ACTION = REPO_ROOT / "actions" / "install-test-package"
FILENAME = "pkg-2.5.0~rc1-1.x86_64.rpm"
SHA = "0123456789abcdef0123456789abcdef01234567"
JOB_KEY = "pkg-2.5.0-rc1-rpm-rocky-9-gxx-11-01234567"
ROCKY_9 = 'NAME="Rocky Linux"\nID="rocky"\nID_LIKE="rhel centos fedora"\nPRETTY_NAME="Rocky Linux 9.6 (Blue Onyx)"\n'
DEB_FILENAME = "pkg_2.5.0~rc1-1_amd64.deb"
UBUNTU_24 = 'PRETTY_NAME="Ubuntu 24.04.3 LTS"\nNAME="Ubuntu"\nID=ubuntu\nID_LIKE=debian\n'


def _build_meta(**release: Any) -> str:
    """As the release template writes it: _release.build_meta under "release", then more fields."""
    meta = {"head_sha": "f" * 40, "job_key": JOB_KEY, "leg_id": "rpm-rocky-9-gxx-11", "sha": SHA, "tag": "2.5.0-rc1"}
    meta.update(release)
    return '{\n"release": ' + json.dumps(meta, indent=2, sort_keys=True) + ',\n"sha256": "x"\n}\n'


def _script() -> str:
    doc = yaml.safe_load((ACTION / "action.yml").read_text())
    [step] = doc["runs"]["steps"]
    assert isinstance(step["run"], str)
    return step["run"]


def _setup(tmp_path: Path, *, listed: str = "", sums: str | None = None) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stubs = {
        "dnf": 'echo "dnf $*" >> "$STUB_LOG"',
        # STUB_FIELDS: what the package calls itself (name, version, release, arch); STUB_INSTALLED: in the image.
        "rpm": (
            'read -r n v r a <<<"$STUB_FIELDS"; case "$1 $2 $3" in '
            '"-qp --qf %{NAME}") printf %s "$n" ;; "-qp --qf "*) printf %s "$n-$v-$r.$a.rpm" ;; '
            '"-qlp "*) printf "%s\\n" $STUB_RPM_FILES ;; '
            '"-q $n "*) [ "${STUB_INSTALLED:-}" = "$n" ] ;; *) exit 2 ;; esac'
        ),
        # Keeps the sources each `update` read, for the tests of install-test-apt-sources.
        "apt-get": (
            'echo "apt-get $* (DEBIAN_FRONTEND=${DEBIAN_FRONTEND:-})" >> "$STUB_LOG"; '
            'if [ "$1" = update ] && [ -n "${APT_ETC:-}" ]; then '
            'cat "$APT_ETC/sources.list" "$APT_ETC"/sources.list.d/* >> "$STUB_LOG.updates" 2>/dev/null; '
            'echo "--" >> "$STUB_LOG.updates"; fi'
        ),
        # As apt-cache: a stanza per package of that exact name, none for a name no package has.
        "apt-cache": (
            # For a name no package has, the real one prints the packages its pattern matches, and exits 0.
            '[ "$1" = show ] || exit 2; case " ${STUB_APT_MISSING:-} " in *" $2 "*) '
            'printf "Package: bash-completion\\nVersion: 1\\n"; exit 0 ;; esac; '
            'printf "Package: %s\\nVersion: 1\\n" "$2"'
        ),
        "dpkg-deb": (
            '[ "$2" = "./$FILENAME" ] || exit 2; read -r n v a <<<"$STUB_FIELDS"; case "$1 ${3:-}" in '
            '"--fsys-tarfile ") cat "$STUB_DEB_TAR" ;; "-f Package") echo "$n" ;; "-f Version") echo "$v" ;; '
            '"-f Architecture") echo "$a" ;; *) exit 2 ;; esac'
        ),
        # As dpkg-query: the format once per architecture, each with a status of STUB_STATUS.
        "dpkg-query": (
            '[ "$3" = "${STUB_INSTALLED:-}" ] || exit 1; f="${2#-f=}"; '
            'for s in ${STUB_STATUS:-installed}; do printf "${f/\\${db:Status-Status\\}/$s}"; done'
        ),
    }
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(f"#!/bin/bash\n{body}\n")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    package = tmp_path / "package"
    package.mkdir()
    (package / FILENAME).write_bytes(b"rpm-bytes")
    digest = hashlib.sha256(b"rpm-bytes").hexdigest()
    (package / "SHA256SUMS").write_text(sums if sums is not None else f"{digest}  {FILENAME}\n")
    (package / "build-meta.json").write_text(_build_meta())
    os_release = tmp_path / "os-release"
    os_release.write_text(ROCKY_9)
    prefix = tmp_path / "opt" / "ecmwf"
    (prefix / "lib" / "cmake").mkdir(parents=True)
    (prefix / "lib" / "cmake" / "pkg-config.cmake").write_text(listed)
    return {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "GITHUB_ACTION_PATH": str(ACTION),
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "STUB_LOG": str(tmp_path / "dnf.log"),
        "STUB_RPM_FILES": f"{tmp_path}/opt {prefix} {prefix}/lib/cmake/pkg-config.cmake",
        "STUB_FIELDS": "pkg 2.5.0~rc1 1 x86_64",
        "PACKAGE_DIR": str(package),
        "FILENAME": FILENAME,
        "PREFIX": str(prefix),
        "SMOKE_COMMAND": f"test -f {prefix}/lib/cmake/pkg-config.cmake",
        "LEG_ID": "rpm-rocky-9-gxx-11",
        "IMAGE": "eccr.ecmwf.int/docker-hub-proxy/rockylinux/rockylinux:9",
        "OUTPUT_DIR": str(tmp_path / "itest"),
        "OS_RELEASE": str(os_release),
        "INSTALL_TEST_PACKAGES": "epel-release",
        "INSTALL_TEST_REPOS": "",
        "INSTALL_TEST_APT_SOURCES": "",
    }


def _as_deb(env: dict[str, str], tmp_path: Path, *extra: str) -> dict[str, str]:
    """The same package as a deb on Ubuntu: its data archive holds the prefix's tree and `extra`.

    As dpkg-deb builds it: ``./`` first, then every directory down to each file, named ``./a/b/``.
    """
    package = tmp_path / "package"
    (package / FILENAME).rename(package / DEB_FILENAME)
    digest = hashlib.sha256(b"rpm-bytes").hexdigest()
    (package / "SHA256SUMS").write_text(f"{digest}  {DEB_FILENAME}\n")
    (tmp_path / "os-release").write_text(UBUNTU_24)
    files = [Path(env["PREFIX"]) / "lib" / "cmake" / "pkg-config.cmake", *map(Path, extra)]
    dirs = sorted({str(d) for f in files for d in f.parents})
    tar_path = tmp_path / "data.tar"
    with tarfile.open(tar_path, "w") as tar:
        for d in dirs:
            info = tarfile.TarInfo("." + d.rstrip("/"))
            info.type = tarfile.DIRTYPE
            tar.addfile(info)
        for f in files:
            tar.addfile(tarfile.TarInfo(f".{f}"), io.BytesIO(b""))
    return {**env, "FILENAME": DEB_FILENAME, "STUB_DEB_TAR": str(tar_path), "STUB_FIELDS": "pkg 2.5.0~rc1-1 amd64"}


def _run(env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", "-c", _script()], env=env, cwd=cwd, capture_output=True, text=True)


def test_a_clean_package_passes_and_records_its_digest(tmp_path: Path) -> None:
    env = _setup(tmp_path)
    result = _run(env, tmp_path)
    assert result.returncode == 0, result.stderr
    receipt: dict[str, Any] = json.loads((tmp_path / "itest" / "itest-rpm-rocky-9-gxx-11.json").read_text())
    assert receipt["result"] == "passed"
    assert receipt["sha256"] == hashlib.sha256(b"rpm-bytes").hexdigest()
    assert receipt["filename"] == FILENAME
    assert (receipt["sha"], receipt["job_key"]) == (SHA, JOB_KEY)
    # The leg's install-test-packages first, on their own: epel-release adds the repository.
    assert (tmp_path / "dnf.log").read_text().splitlines() == [
        "dnf -y install epel-release",
        f"dnf -y install binutils ./{FILENAME}",
    ]
    assert receipt["install_test_packages"] == ["epel-release"]
    assert (tmp_path / "out").read_text() == f"receipt={tmp_path}/itest/itest-rpm-rocky-9-gxx-11.json\n"


def test_without_install_test_packages_the_image_decides_nothing(tmp_path: Path) -> None:
    """No EPEL unless the leg asks for it, on Rocky as anywhere."""
    env = {**_setup(tmp_path), "INSTALL_TEST_PACKAGES": ""}
    result = _run(env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "dnf.log").read_text().splitlines() == [f"dnf -y install binutils ./{FILENAME}"]
    receipt: dict[str, Any] = json.loads((tmp_path / "itest" / "itest-rpm-rocky-9-gxx-11.json").read_text())
    assert receipt["install_test_packages"] == []
    assert receipt["os"] == "Rocky Linux 9.6 (Blue Onyx)"


@pytest.mark.parametrize("bad", ["-y", "--setopt=x", "x.rpm", "a.deb", "../x", "a/b", "a;b", "pkg-", "pkg+", "@group"])
def test_an_install_test_package_that_is_no_name_is_refused(tmp_path: Path, bad: str) -> None:
    env = {**_setup(tmp_path), "INSTALL_TEST_PACKAGES": f"epel-release {bad}"}
    result = _run(env, tmp_path)
    assert result.returncode != 0
    assert f"install-test-packages: {bad} is not a distribution package name" in result.stderr
    assert not (tmp_path / "dnf.log").exists()


def test_a_digest_mismatch_fails_before_installing(tmp_path: Path) -> None:
    env = _setup(tmp_path, sums=f"{'0' * 64}  {FILENAME}\n")
    result = _run(env, tmp_path)
    assert result.returncode != 0
    assert not (tmp_path / "dnf.log").exists()


def test_a_package_missing_from_sha256sums_fails(tmp_path: Path) -> None:
    env = _setup(tmp_path, sums="")
    assert _run(env, tmp_path).returncode != 0


def test_findings_fail_without_a_receipt(tmp_path: Path) -> None:
    env = _setup(tmp_path, listed='set(X "/__w/pkg/pkg/build")\n')
    env["STUB_RPM_FILES"] += " /usr/bin/stray"
    env["SMOKE_COMMAND"] = "false"
    result = _run(env, tmp_path)
    assert result.returncode != 0
    assert "/usr/bin/stray is outside" in result.stderr
    assert "build paths leaked" in result.stderr
    assert not list((tmp_path / "itest").glob("*.json"))


def test_a_distribution_file_beside_the_package_is_not_judged(tmp_path: Path) -> None:
    """With a prefix of /usr the tree is the distribution's too: only the package's files are checked."""
    env = _setup(tmp_path)
    other = Path(env["PREFIX"]) / "share" / "other" / "run.sh"
    other.parent.mkdir(parents=True)
    other.write_text("BUILD=/tmp/build\n")
    result = _run(env, tmp_path)
    assert result.returncode == 0, result.stderr
    # The same file as one of the package's is a finding.
    env["STUB_RPM_FILES"] += f" {other.parent} {other}"
    result = _run(env, tmp_path)
    assert result.returncode != 0 and "build paths leaked" in result.stderr and str(other) in result.stderr


def test_a_debs_file_with_a_name_tar_would_escape_is_checked(tmp_path: Path) -> None:
    """`tar -t` prints Gräf as Gr\\303\\244f unless told not to: the file would be listed and never found."""
    env = _setup(tmp_path)
    odd = Path(env["PREFIX"]) / "lib" / "cmake" / "Gräf.cmake"
    odd.write_text('set(X "/__w/pkg/build")\n')
    env = {**_as_deb(env, tmp_path, str(odd)), "INSTALL_TEST_PACKAGES": ""}
    result = _run(env, tmp_path)
    assert result.returncode != 0 and "build paths leaked" in result.stderr and "Gräf.cmake" in result.stderr


def test_a_listed_file_that_is_not_installed_is_named(tmp_path: Path) -> None:
    env = _setup(tmp_path)
    env["STUB_RPM_FILES"] += f" {env['PREFIX']}/share/doc/pkg/README"
    result = _run(env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "share/doc/pkg/README is listed by the package but is not installed" in result.stderr


@pytest.mark.parametrize("deb", [False, True], ids=["rpm", "deb"])
def test_a_package_whose_fields_are_not_its_file_name_is_refused(tmp_path: Path, deb: bool) -> None:
    """Nexus files a deb by its fields: a renamed one would be published as something else."""
    env = _as_deb(_setup(tmp_path), tmp_path) if deb else _setup(tmp_path)
    fields = "other 2.5.0~rc1-1 amd64" if deb else "pkg 2.5.0 1 x86_64"
    result = _run({**env, "STUB_FIELDS": fields}, tmp_path)
    assert result.returncode != 0 and "in its own fields" in result.stderr
    assert not (tmp_path / "dnf.log").exists()


@pytest.mark.parametrize("deb", [False, True], ids=["rpm", "deb"])
def test_an_image_that_has_the_package_already_is_refused(tmp_path: Path, deb: bool) -> None:
    """dnf and apt would leave it as it is and exit 0: the test would be of the installed one."""
    env = _as_deb(_setup(tmp_path), tmp_path) if deb else _setup(tmp_path)
    result = _run({**env, "STUB_INSTALLED": "pkg"}, tmp_path)
    assert result.returncode != 0 and "pkg is installed already" in result.stderr
    assert f"./{env['FILENAME']}" not in (tmp_path / "dnf.log").read_text()


@pytest.mark.parametrize(
    ("status", "refused"),
    [
        ("installed installed", True),
        ("config-files installed", True),
        ("config-files", False),
        ("not-installed", False),
    ],
)
def test_a_deb_installed_for_any_architecture_is_installed(tmp_path: Path, status: str, refused: bool) -> None:
    env = {**_as_deb(_setup(tmp_path), tmp_path), "STUB_INSTALLED": "pkg", "STUB_STATUS": status}
    result = _run(env, tmp_path)
    assert ("pkg is installed already" in result.stderr) is refused
    assert (result.returncode != 0) is refused, result.stderr


@pytest.mark.parametrize("files", ["", "/nowhere/opt/x"], ids=["none-listed", "none-installed"])
def test_a_package_without_an_installed_file_is_refused(tmp_path: Path, files: str) -> None:
    result = _run({**_setup(tmp_path), "STUB_RPM_FILES": files}, tmp_path)
    assert result.returncode != 0 and f"{FILENAME} installed no file" in result.stderr


def test_every_line_of_the_smoke_command_must_pass(tmp_path: Path) -> None:
    result = _run({**_setup(tmp_path), "SMOKE_COMMAND": "false\ntrue"}, tmp_path)
    assert result.returncode != 0 and not list((tmp_path / "itest").glob("*.json"))


def test_only_rpms_and_debs(tmp_path: Path) -> None:
    env = _setup(tmp_path)
    env["FILENAME"] = "pkg.tar.gz"
    assert "installs rpms and debs only" in _run(env, tmp_path).stderr


def test_a_clean_deb_passes_installed_with_apt_get(tmp_path: Path) -> None:
    env = {**_as_deb(_setup(tmp_path), tmp_path), "INSTALL_TEST_PACKAGES": ""}
    result = _run(env, tmp_path)
    assert result.returncode == 0, result.stderr
    # No dnf on a Debian image, and nothing asks a question.
    assert (tmp_path / "dnf.log").read_text().splitlines() == [
        "apt-get update (DEBIAN_FRONTEND=noninteractive)",
        f"apt-get -y install binutils ./{DEB_FILENAME} (DEBIAN_FRONTEND=noninteractive)",
    ]
    receipt: dict[str, Any] = json.loads((tmp_path / "itest" / "itest-rpm-rocky-9-gxx-11.json").read_text())
    assert (receipt["result"], receipt["filename"]) == ("passed", DEB_FILENAME)
    assert receipt["sha256"] == hashlib.sha256(b"rpm-bytes").hexdigest()
    assert (receipt["sha"], receipt["job_key"]) == (SHA, JOB_KEY)
    assert receipt["os"] == "Ubuntu 24.04.3 LTS"


def test_a_debs_install_test_packages_come_first_then_their_sources(tmp_path: Path) -> None:
    env = {**_as_deb(_setup(tmp_path), tmp_path), "INSTALL_TEST_PACKAGES": "ca-certificates libaec0"}
    result = _run(env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert [
        line.removesuffix(" (DEBIAN_FRONTEND=noninteractive)")
        for line in (tmp_path / "dnf.log").read_text().splitlines()
    ] == [
        "apt-get update",
        "apt-get -y install ca-certificates libaec0",
        "apt-get update",
        f"apt-get -y install binutils ./{DEB_FILENAME}",
    ]


SNAPSHOT: Final = "http://snapshot.debian.org/archive"
APT_SOURCES: Final = [
    f"deb [check-valid-until=no] {SNAPSHOT}/debian/20260815T000000Z bullseye main",
    f"deb [check-valid-until=no] {SNAPSHOT}/debian-security/20260815T000000Z bullseye-security main",
]


def test_the_legs_repos_are_on_for_the_package_alone(tmp_path: Path) -> None:
    """epel-release may bring a repository of the list, which dnf would not know before."""
    result = _run({**_setup(tmp_path), "INSTALL_TEST_REPOS": "powertools epel-testing"}, tmp_path)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "dnf.log").read_text().splitlines() == [
        "dnf -y install epel-release",
        f"dnf -y --enablerepo=powertools --enablerepo=epel-testing install binutils ./{FILENAME}",
    ]
    receipt: dict[str, Any] = json.loads((tmp_path / "itest" / "itest-rpm-rocky-9-gxx-11.json").read_text())
    assert receipt["install_test_repos"] == ["powertools", "epel-testing"]


@pytest.mark.parametrize("bad", ["*", "-x", "a,b", "https://example.org/x", "powertools\nx"])
def test_an_install_test_repo_that_is_no_id_is_refused(tmp_path: Path, bad: str) -> None:
    result = _run({**_setup(tmp_path), "INSTALL_TEST_REPOS": bad}, tmp_path)
    assert result.returncode != 0 and "install-test-repos" in result.stderr
    assert not (tmp_path / "dnf.log").exists()


def test_a_deb_install_test_takes_no_repos(tmp_path: Path) -> None:
    result = _run({**_as_deb(_setup(tmp_path), tmp_path), "INSTALL_TEST_REPOS": "powertools"}, tmp_path)
    assert result.returncode != 0 and "an rpm install test takes" in result.stderr


def _apt_etc(tmp_path: Path) -> Path:
    """An image's /etc/apt, with sources in both formats."""
    apt_etc = tmp_path / "apt"
    (apt_etc / "sources.list.d").mkdir(parents=True)
    (apt_etc / "sources.list").write_text("deb http://deb.debian.org/debian bullseye main\n")
    (apt_etc / "sources.list.d" / "debian.sources").write_text("Types: deb\n")
    (apt_etc / "sources.list.d" / "extra.list").write_text("deb http://example.org/ x main\n")
    return apt_etc


def test_a_debs_apt_sources_replace_the_images_before_the_first_update(tmp_path: Path) -> None:
    apt_etc = _apt_etc(tmp_path)
    env = {
        **_as_deb(_setup(tmp_path), tmp_path),
        "INSTALL_TEST_PACKAGES": "",
        "INSTALL_TEST_APT_SOURCES": ",".join(APT_SOURCES),
        "APT_ETC": str(apt_etc),
    }
    result = _run(env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert (apt_etc / "sources.list").read_text().splitlines() == APT_SOURCES
    # Before the first update, not after it: every update read the leg's sources and nothing else.
    assert (tmp_path / "dnf.log.updates").read_text().splitlines() == [*APT_SOURCES, "--"]
    assert list((apt_etc / "sources.list.d").iterdir()) == []
    receipt: dict[str, Any] = json.loads((tmp_path / "itest" / "itest-rpm-rocky-9-gxx-11.json").read_text())
    assert receipt["install_test_apt_sources"] == APT_SOURCES


def test_without_apt_sources_the_images_stay(tmp_path: Path) -> None:
    apt_etc = _apt_etc(tmp_path)
    env = {**_as_deb(_setup(tmp_path), tmp_path), "INSTALL_TEST_PACKAGES": "", "APT_ETC": str(apt_etc)}
    assert _run(env, tmp_path).returncode == 0
    assert (apt_etc / "sources.list").read_text() == "deb http://deb.debian.org/debian bullseye main\n"
    assert len(list((apt_etc / "sources.list.d").iterdir())) == 2
    receipt: dict[str, Any] = json.loads((tmp_path / "itest" / "itest-rpm-rocky-9-gxx-11.json").read_text())
    assert receipt["install_test_apt_sources"] == []


@pytest.mark.parametrize(
    "source",
    [
        "deb [trusted=yes] http://deb.debian.org/debian bullseye main",
        "deb http://example.org/debian bullseye main",
        "deb http://deb.debian.org.example.org/debian bullseye main",
        "deb http://deb.debian.org/../debian bullseye main",
        "deb-src http://deb.debian.org/debian bullseye main",
        "deb http://deb.debian.org/debian bullseye",
    ],
)
def test_an_apt_source_off_debians_hosts_or_unsigned_is_refused(tmp_path: Path, source: str) -> None:
    apt_etc = _apt_etc(tmp_path)
    env = {
        **_as_deb(_setup(tmp_path), tmp_path),
        "INSTALL_TEST_APT_SOURCES": source,
        "APT_ETC": str(apt_etc),
    }
    result = _run(env, tmp_path)
    assert result.returncode != 0
    assert f"not an apt source a deb install test takes: {source}" in result.stderr
    assert (apt_etc / "sources.list").read_text() == "deb http://deb.debian.org/debian bullseye main\n"
    assert not (tmp_path / "dnf.log").exists()


def test_apt_installs_only_packages_of_exactly_that_name(tmp_path: Path) -> None:
    """Both validators pass `bash.completion`; apt-get would take it as a pattern and install what matches."""
    env = {
        **_as_deb(_setup(tmp_path), tmp_path),
        "INSTALL_TEST_PACKAGES": "ca-certificates bash.completion",
        "STUB_APT_MISSING": "bash.completion",
    }
    result = _run(env, tmp_path)
    assert result.returncode != 0
    assert "no package named exactly bash.completion" in result.stderr
    assert (tmp_path / "dnf.log").read_text().splitlines() == ["apt-get update (DEBIAN_FRONTEND=noninteractive)"]


@pytest.mark.parametrize(
    ("packages", "sources", "message"),
    [
        ("libaec0\nca-certificates", "", "are one line each"),
        ("", APT_SOURCES[0] + "\n" + APT_SOURCES[1], "are one line each"),
        ("", APT_SOURCES[0] + ",", "has an empty entry"),
        ("", "," + APT_SOURCES[0], "not an apt source"),
    ],
)
def test_an_input_bash_would_read_in_part_is_refused(tmp_path: Path, packages: str, sources: str, message: str) -> None:
    """Python refuses these in a manifest; a workflow that calls the action itself gets the same answer."""
    env = {
        **_as_deb(_setup(tmp_path), tmp_path),
        "INSTALL_TEST_PACKAGES": packages,
        "INSTALL_TEST_APT_SOURCES": sources,
        "APT_ETC": str(_apt_etc(tmp_path)),
    }
    result = _run(env, tmp_path)
    assert result.returncode != 0 and message in result.stderr
    assert not (tmp_path / "dnf.log").exists()


def test_an_rpm_takes_no_apt_sources(tmp_path: Path) -> None:
    env = {**_setup(tmp_path), "INSTALL_TEST_APT_SOURCES": APT_SOURCES[0]}
    result = _run(env, tmp_path)
    assert result.returncode != 0
    assert "not an apt source a deb install test takes" in result.stderr
    assert not (tmp_path / "dnf.log").exists()


@pytest.mark.parametrize("stray", ["/usr/bin/stray", f"/usr/lib/.build-id/0f/{'a' * 38}"], ids=["bin", "build-id"])
def test_a_deb_with_files_outside_the_prefix_fails(tmp_path: Path, stray: str) -> None:
    """rpmbuild's build-id links are allowed in an rpm only: in a deb they are stray files."""
    env = _as_deb(_setup(tmp_path), tmp_path, stray)
    result = _run(env, tmp_path)
    assert result.returncode != 0
    assert f"{stray} is outside" in result.stderr
    assert not list((tmp_path / "itest").glob("*.json"))


def test_a_package_without_its_build_identity_fails(tmp_path: Path) -> None:
    env = _setup(tmp_path)
    meta = tmp_path / "package" / "build-meta.json"
    for broken in ("", _build_meta(sha="not-a-sha"), _build_meta(job_key="a b")):
        meta.write_text(broken)
        result = _run(env, tmp_path)
        assert result.returncode != 0 and "no single valid" in result.stderr, broken
        assert not (tmp_path / "dnf.log").exists()
    meta.unlink()
    assert _run(env, tmp_path).returncode != 0
