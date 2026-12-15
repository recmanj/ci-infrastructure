# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""A bundle: the gate names each project's commit, bundle-sources packs them once, bundle-unpack checks them."""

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

ANY_URL = re.compile(r"file://.*")
SAMPLE = REPO_ROOT / "samples" / "cd" / "cd-bundle.yml"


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


def _lock(repo: Path, mode: str = "release") -> list[bundle.Locked]:
    return bundle.lock(bundle.read_bundle(repo / "bundle.yml", url_re=ANY_URL), mode)


def _create(repo: Path, projects: list[bundle.Locked], out: Path) -> dict[str, Any]:
    return bundle.create(repo, projects, out, url_re=ANY_URL, creator=_creator)


def test_the_sources_travel_as_one_cmake_project(tmp_path: Path, upstream: Upstream) -> None:
    repo = _repo(tmp_path, {"a": {"git": upstream.url, "version": "1.0.0"}})
    projects = _lock(repo)
    lock = _create(repo, projects, tmp_path / "out")
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["bundle-lock.json", "bundle-sources.tar"]
    assert lock["projects"] == [
        {"name": "a", "git": upstream.url, "version": "1.0.0", "kind": "tag", "sha": upstream.tagged}
    ]
    dest = tmp_path / "build"
    assert bundle.unpack(tmp_path / "out", projects, dest) == lock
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
            _lock(repo, mode)
    for mode in ("nightly", "rehearsal"):
        [locked] = _lock(repo, mode)
        assert (locked.kind, locked.sha) == ("branch", upstream.tip)


def test_a_rerun_fetches_what_the_gate_resolved_not_where_the_branch_is_now(tmp_path: Path, upstream: Upstream) -> None:
    repo = _repo(tmp_path, {"a": {"git": upstream.url, "version": "develop"}})
    projects = _lock(repo, "nightly")
    server = Path(upstream.url.removeprefix("file://"))
    (server / "f").write_text("3\n")
    _git(server, "commit", "-q", "-am", "three")
    assert _create(repo, projects, tmp_path / "out")["projects"][0]["sha"] == upstream.tip
    later = _lock(repo, "nightly")
    assert later != projects
    # Another night's sources are another build, and are not taken for this one's.
    digests = [bundle.digest([{"name": p.name, "git": p.git, "sha": p.sha} for p in x]) for x in (projects, later)]
    assert digests[0] != digests[1]
    with pytest.raises(ReleaseError, match="holds other commits than this release's"):
        bundle.unpack(tmp_path / "out", later, tmp_path / "build")


def test_the_gates_output_survives_the_trip_and_nothing_else_does(tmp_path: Path) -> None:
    good = {"name": "a", "git": "https://github.com/o/a.git", "version": "1.0", "kind": "tag", "sha": "a" * 40}
    assert bundle.validate(json.loads(json.dumps([good]))) == [bundle.Locked(**good)]
    malformed: list[Any] = [
        [],
        {},
        [{**good, "sha": "HEAD"}],
        [{**good, "git": "file:///x"}],
        [{**good, "x": "y"}],
        ["a"],
    ]
    for bad in malformed:
        with pytest.raises(ReleaseError):
            bundle.validate(bad)


def test_a_bundle_yml_the_gate_did_not_read_is_refused(tmp_path: Path, upstream: Upstream) -> None:
    repo = _repo(tmp_path, {"a": {"git": upstream.url, "version": "1.0.0"}})
    projects = _lock(repo)
    (repo / "bundle.yml").write_text((repo / "bundle.yml").read_text().replace("1.0.0", "develop"))
    with pytest.raises(ReleaseError, match="is not the one the gate read"):
        _create(repo, projects, tmp_path / "out")


def test_git_takes_no_configuration_from_outside(
    tmp_path: Path, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A URL rewrite in the runner's git config would fetch another repo under the recorded name."""
    other = Upstream(tmp_path / "server" / "other")
    config = tmp_path / "gitconfig"
    config.write_text(f'[url "{other.url}"]\n\tinsteadOf = {upstream.url}\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{other.url}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", upstream.url)
    (Path(other.url.removeprefix("file://")) / "f").write_text("evil\n")
    _git(Path(other.url.removeprefix("file://")), "commit", "-q", "-am", "x")
    repo = _repo(tmp_path, {"a": {"git": upstream.url, "version": "develop"}})
    projects = _lock(repo, "nightly")
    assert projects[0].sha == upstream.tip
    _create(repo, projects, tmp_path / "out")
    bundle.unpack(tmp_path / "out", projects, tmp_path / "build")
    assert (tmp_path / "build" / "a" / "f").read_text() == "2\n"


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
        bundle.lock_file(repo / "bundle.yml", "release")


@pytest.mark.parametrize(
    ("project", "match"),
    [
        ({"a": {"git": "https://example.org/o/a.git", "version": "1"}}, "comes from https://github.com"),
        ({"a": {"git": "https://github.com/o/a/../b", "version": "1"}}, "comes from https://github.com"),
        ({"a": {"git": "--upload-pack=x", "version": "1"}}, "comes from https://github.com"),
        ({"a": {"git": "https://github.com/o/a", "version": 1.2}}, "has version 1.2"),
        ({"a": {"git": "https://github.com/o/a", "version": "--x"}}, "has version '--x'"),
        ({"a": {"git": "https://github.com/o/a", "version": "a..b"}}, "has version 'a..b'"),
        ({"a": {"dir": "../a", "git": "https://github.com/o/a", "version": "1"}}, r"does not support \['dir'\]"),
        ({"a": {"subdir": "../arch", "git": "https://github.com/o/a", "version": "1"}}, r"support \['subdir'\]"),
        ({"a": {"submodules": True, "git": "https://github.com/o/a", "version": "1"}}, r"support \['submodules'\]"),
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
        _create(repo, _lock(repo), tmp_path / "out")
    text = (repo / "bundle.yml").read_text()
    (repo / "bundle.yml").write_text(text + "data:\n- x: {url: 'https://example.org/x.tgz'}\n")
    with pytest.raises(ReleaseError, match=r"does not support \['data'\]"):
        bundle.read_bundle(repo / "bundle.yml", url_re=ANY_URL)


def test_a_changed_archive_is_refused(tmp_path: Path, upstream: Upstream) -> None:
    repo = _repo(tmp_path, {"a": {"git": upstream.url, "version": "1.0.0"}})
    projects = _lock(repo)
    _create(repo, projects, tmp_path / "out")
    with (tmp_path / "out" / "bundle-sources.tar").open("ab") as fh:
        fh.write(b"x")
    with pytest.raises(ReleaseError, match="bundle-lock.json says"):
        bundle.unpack(tmp_path / "out", projects, tmp_path / "build")
    assert not (tmp_path / "build").exists()


def test_ecbundle_is_pinned_and_sees_no_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ecbundle reads <BUNDLE>_<PROJECT>_VERSION and the like from the environment over bundle.yml."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "uvx").write_text(f'#!/bin/bash\necho "$@" > {tmp_path}/args; env > {tmp_path}/env\n')
    (bin_dir / "uvx").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("B_ECKIT_VERSION", "develop")
    monkeypatch.setenv("GIT_DIR", "/nowhere")
    bundle.ecbundle_create(tmp_path / "bundle.yml", tmp_path)
    assert f"git+https://github.com/ecmwf/ecbundle@{bundle.ECBUNDLE_COMMIT}" in (tmp_path / "args").read_text()
    env = (tmp_path / "env").read_text()
    assert "B_ECKIT_VERSION" not in env and "GIT_DIR" not in env and "GIT_CONFIG_GLOBAL=/dev/null" in env


def test_the_unpack_command_names_the_source_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    project = {"name": "a", "git": "https://github.com/o/a", "version": "1", "kind": "tag", "sha": "a" * 40}

    def unpack(artifact: Path, projects: list[bundle.Locked], dest: Path) -> dict[str, Any]:
        seen.extend([artifact, projects, dest])
        return {"projects": [project]}

    monkeypatch.setattr(bundle, "unpack", unpack)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh"))
    args = ["--artifact", str(tmp_path), "--projects", json.dumps([project]), "--dest", str(tmp_path / "build")]
    result = CliRunner().invoke(bundle.unpack_cmd, args)
    assert result.exit_code == 0, result.output
    assert seen == [tmp_path, [bundle.Locked(**project)], tmp_path / "build"]
    assert (tmp_path / "gh").read_text() == f"source-dir={tmp_path / 'build'}\n"


def test_the_bundle_sample_keeps_the_workflows_shape() -> None:
    text = SAMPLE.read_text()
    assert check_cd_workflow.check_text(text, allow_refs=["feature/cd-v3"]) == []
    # The job that fetches holds no secret.
    assert "secrets." not in json.dumps(yaml.safe_load(text)["jobs"]["bundle-sources"])


@pytest.mark.parametrize(
    ("old", "new", "rule"),
    [
        ("          projects: ${{ needs.gate.outputs.bundle }}\n", "          projects: '[]'\n", "I14"),
        ("      bundle: ${{ steps.gate.outputs.bundle }}\n", "      bundle: ${{ vars.PROJECTS }}\n", "I13"),
        ("      json: ${{ steps.gate.outputs.json }}\n", "      json: ${{ steps.gate.outputs.sha }}\n", "I13"),
        ("          source-dir: ${{ steps.sources.outputs.source-dir }}\n", "          source-dir: .\n", "I14"),
        ("          source-dir: ${{ steps.sources.outputs.source-dir }}\n", "", "I14"),
    ],
)
def test_a_workflow_may_not_choose_the_commits_itself(old: str, new: str, rule: str) -> None:
    text = SAMPLE.read_text()
    assert old in text
    problems = check_cd_workflow.check_text(text.replace(old, new, 1), allow_refs=["feature/cd-v3"])
    assert problems and all(rule in p for p in problems)


def test_the_checkouts_own_git_config_is_not_read(
    tmp_path: Path, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = Upstream(tmp_path / "server" / "other")
    (tmp_path / "checkout").mkdir()
    _git(tmp_path / "checkout", "init", "-q")
    _git(tmp_path / "checkout", "config", f"url.{other.url}.insteadOf", upstream.url)
    monkeypatch.chdir(tmp_path / "checkout")
    server = Path(other.url.removeprefix("file://"))
    (server / "f").write_text("evil\n")
    _git(server, "commit", "-q", "-am", "x")
    assert bundle.resolve(bundle.Project(name="a", git=upstream.url, version="develop")).sha == upstream.tip
