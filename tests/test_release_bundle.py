# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""bundle-sources and bundle-unpack: each project at one commit, packed once as one CMake project."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner
from release_fixtures import REPO_ROOT

from ci_infrastructure import check_cd_workflow
from ci_infrastructure.release import ReleaseError, bundle
from ci_infrastructure.release.record import BUNDLE_ARTIFACT

ANY_URL = re.compile(r"file://.*")


def _git(cwd: Path, *args: str) -> str:
    ident = ["-c", "user.name=t", "-c", "user.email=t@t"]
    return subprocess.run(["git", *ident, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Upstream:
    """A project with a tag ``1.0.0`` (annotated), then a later commit on ``develop``."""

    def __init__(self, path: Path) -> None:
        self.url = f"file://{path}"
        path.mkdir(parents=True)
        _git(path, "init", "-q", "-b", "develop")
        _git(path, "config", "uploadpack.allowAnySHA1InWant", "true")
        (path / "f").write_text("1\n")
        (path / "link").symlink_to("f")
        _git(path, "add", "-A")
        _git(path, "commit", "-q", "-m", "one")
        _git(path, "tag", "-a", "1.0.0", "-m", "x")
        self.tagged = _git(path, "rev-parse", "HEAD")
        (path / "f").write_text("2\n")
        _git(path, "commit", "-q", "-am", "two")
        self.tip = _git(path, "rev-parse", "HEAD")


@pytest.fixture
def upstream(tmp_path: Path) -> Upstream:
    return Upstream(tmp_path / "server" / "a")


def _repo(tmp_path: Path, *projects: dict[str, Any]) -> Path:
    repo = tmp_path / "repo"
    (repo / "arch" / "x").mkdir(parents=True)
    (repo / "bundle.yml").write_text(yaml.safe_dump({"name": "b", "version": "1.0.0.0", "projects": list(projects)}))
    (repo / "CMakePresets.json").write_text('{"version": 3}')
    return repo


def _creator(bundle_yml: Path, src_dir: Path) -> None:
    """What ecbundle-create leaves: a CMakeLists.txt and links to the repo it ran in."""
    (src_dir / "CMakeLists.txt").write_text("project(b)\n")
    (src_dir / "bundle.yml").symlink_to(bundle_yml)
    (src_dir / "arch").symlink_to(bundle_yml.parent / "arch")


def _create(repo: Path, mode: str, out: Path) -> dict[str, Any]:
    return bundle.create(repo, mode, out, url_re=ANY_URL, creator=_creator)


def test_the_sources_travel_as_one_cmake_project(tmp_path: Path, upstream: Upstream) -> None:
    repo = _repo(tmp_path, {"a": {"git": upstream.url, "version": "1.0.0"}})
    lock = _create(repo, "release", tmp_path / "out")
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["bundle-lock.json", "bundle-sources.tar"]
    assert lock["projects"] == [
        {"name": "a", "git": upstream.url, "version": "1.0.0", "kind": "tag", "sha": upstream.tagged}
    ]
    dest = tmp_path / "build"
    assert bundle.unpack(tmp_path / "out", dest) == lock
    assert (dest / "a" / "f").read_text() == "1\n" and (dest / "a" / "link").is_symlink()
    assert _git(dest / "a", "describe", "--tags") == "1.0.0"
    # Files of their own: the links ecbundle leaves point into the runner's checkout.
    for name in ("CMakeLists.txt", "CMakePresets.json", "bundle.yml"):
        assert (dest / name).is_file() and not (dest / name).is_symlink(), name
    assert (dest / "arch" / "x").is_dir() and not (dest / "arch").is_symlink()


def test_a_branch_is_followed_only_outside_a_release(tmp_path: Path, upstream: Upstream) -> None:
    repo = _repo(tmp_path, {"a": {"git": upstream.url, "version": "develop"}})
    for mode in ("release", "prerelease"):
        with pytest.raises(ReleaseError, match=rf"a {mode} takes every project at a tag or commit.*a \(develop\)"):
            _create(repo, mode, tmp_path / mode)
        assert not (tmp_path / mode).exists()
    for mode in ("nightly", "rehearsal"):
        [locked] = _create(repo, mode, tmp_path / mode)["projects"]
        assert (locked["kind"], locked["sha"]) == ("branch", upstream.tip)


def test_a_commit_is_taken_as_given_and_a_tag_before_a_branch(tmp_path: Path, upstream: Upstream) -> None:
    _git(Path(upstream.url.removeprefix("file://")), "branch", "1.0.0")
    for version, kind, sha in ((upstream.tip, "commit", upstream.tip), ("1.0.0", "tag", upstream.tagged)):
        got = bundle.resolve(bundle.Project(name="a", git=upstream.url, version=version))
        assert (got.kind, got.sha) == (kind, sha)
    with pytest.raises(ReleaseError, match="has no tag or branch 'nope'"):
        bundle.resolve(bundle.Project(name="a", git=upstream.url, version="nope"))


def test_every_bitbucket_project_is_named_before_anything_is_fetched(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        {"ecbuild": {"git": "${GITHUB}/ecmwf/ecbuild.git", "version": "3.16.0"}},
        {"odc": {"git": "${BITBUCKET}/odb/odc", "version": "1.6.3"}},
        {"odb": {"git": "ssh://git@git.ecmwf.int/odb/odb", "version": "1.1.4"}},
    )
    with pytest.raises(ReleaseError, match="odc, odb are in ECMWF's Bitbucket, which CD v3 has no account"):
        bundle.create(repo, "release", tmp_path / "out", creator=_creator)


@pytest.mark.parametrize(
    ("project", "match"),
    [
        ({"a": {"git": "https://example.org/o/a.git", "version": "1"}}, "comes from https://github.com"),
        ({"a": {"git": "https://github.com/o/a/../b", "version": "1"}}, "comes from https://github.com"),
        ({"a": {"git": "--upload-pack=x", "version": "1"}}, "comes from https://github.com"),
        ({"a": {"git": "https://github.com/o/a", "version": 1.2}}, "has version 1.2"),
        ({"a": {"git": "https://github.com/o/a", "version": "--x"}}, "has version '--x'"),
        ({"a": {"git": "https://github.com/o/a", "version": "a..b"}}, "has version 'a..b'"),
        ({"a": {"dir": "../a", "git": "https://github.com/o/a", "version": "1"}}, "not released from"),
        ({"a": {"version": "1"}}, "has no `git`"),
        ({"../a": {"git": "https://github.com/o/a", "version": "1"}}, "not a plain name"),
    ],
)
def test_a_project_no_release_can_take_is_refused(tmp_path: Path, project: dict[str, Any], match: str) -> None:
    with pytest.raises(ReleaseError, match=match):
        bundle.read_bundle(_repo(tmp_path, project) / "bundle.yml")


def test_a_bundle_without_presets_or_with_data_is_refused(tmp_path: Path, upstream: Upstream) -> None:
    repo = _repo(tmp_path, {"a": {"git": upstream.url, "version": "1.0.0"}})
    (repo / "CMakePresets.json").unlink()
    with pytest.raises(ReleaseError, match="no CMakePresets.json"):
        _create(repo, "release", tmp_path / "out")
    text = (repo / "bundle.yml").read_text()
    (repo / "bundle.yml").write_text(text + "data:\n- x: {url: 'https://example.org/x.tgz'}\n")
    with pytest.raises(ReleaseError, match="`data` downloads"):
        bundle.read_bundle(repo / "bundle.yml", url_re=ANY_URL)


def test_a_changed_archive_is_refused(tmp_path: Path, upstream: Upstream) -> None:
    repo = _repo(tmp_path, {"a": {"git": upstream.url, "version": "1.0.0"}})
    _create(repo, "release", tmp_path / "out")
    with (tmp_path / "out" / "bundle-sources.tar").open("ab") as fh:
        fh.write(b"x")
    with pytest.raises(ReleaseError, match="bundle-lock.json says"):
        bundle.unpack(tmp_path / "out", tmp_path / "build")
    assert not (tmp_path / "build").exists()


def test_ecbundle_is_pinned_and_sees_no_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ecbundle reads ECKIT_VERSION and the like from the environment over bundle.yml."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "uvx").write_text(f'#!/bin/bash\necho "$@" > {tmp_path}/args; env > {tmp_path}/env\n')
    (bin_dir / "uvx").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("ECKIT_VERSION", "develop")
    bundle.ecbundle_create(tmp_path / "bundle.yml", tmp_path)
    assert f"git+https://github.com/ecmwf/ecbundle@{bundle.ECBUNDLE_COMMIT}" in (tmp_path / "args").read_text()
    assert "ECKIT_VERSION" not in (tmp_path / "env").read_text()


def test_the_unpack_command_names_the_source_dir(
    tmp_path: Path, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    _create(_repo(tmp_path, {"a": {"git": upstream.url, "version": "1.0.0"}}), "release", tmp_path / "out")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh"))
    args = ["--artifact", str(tmp_path / "out"), "--dest", str(tmp_path / "build")]
    result = CliRunner().invoke(bundle.unpack_cmd, args)
    assert result.exit_code == 0, result.output
    assert (tmp_path / "gh").read_text() == f"source-dir={tmp_path / 'build'}\n"
    assert upstream.tagged in result.output


def test_the_bundle_sample_keeps_the_workflows_shape() -> None:
    sample = REPO_ROOT / "samples" / "cd" / "cd-bundle.yml"
    assert check_cd_workflow.check(sample, allow_refs=["feature/cd-v3"]) == []
    doc = yaml.safe_load(sample.read_text())
    uploads = [
        s["with"]["name"] for s in doc["jobs"]["bundle-sources"]["steps"] if "upload-artifact" in s.get("uses", "")
    ]
    assert uploads == [BUNDLE_ARTIFACT]
    # The job that fetches and the ones that build hold no secret but the image pull's.
    assert "secrets." not in json.dumps(doc["jobs"]["bundle-sources"])
