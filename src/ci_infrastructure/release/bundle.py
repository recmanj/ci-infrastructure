# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""A bundle's sources, fetched once for every leg of a release.

``bundle-sources`` reads the repo's ``bundle.yml`` (ecbundle), resolves each project's version to a
commit, checks that commit out, and lets ``ecbundle-create`` write the ``CMakeLists.txt`` over them:
from there a bundle is one CMake project. It packs the tree, with the repo's ``CMakePresets.json``,
beside ``bundle-lock.json``, which names every commit. ``bundle-unpack`` is the other end, in a build job.

A release takes each project at a tag or commit; a nightly or rehearsal may follow a branch.
Projects come from https://github.com, anonymously: CD v3 has no account for ECMWF's Bitbucket.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final

import click
import yaml

from .._github_api import write_outputs
from . import ReleaseError
from .nexus import sha256_file
from .source_deps import fetch_commit
from .version import MODE_NIGHTLY, MODE_PRERELEASE, MODE_REHEARSAL, MODE_RELEASE

#: ecbundle 2.6.0; its own dependencies as of the date.
ECBUNDLE_COMMIT: Final = "33f2231ec13ce23a0a3ff095b84a101ff7ba2ac3"
ECBUNDLE_DEPS_BEFORE: Final = "2026-12-01"
GITHUB: Final = "https://github.com"
BRANCH_MODES: Final = frozenset({MODE_NIGHTLY, MODE_REHEARSAL})

LOCK_NAME: Final = "bundle-lock.json"
ARCHIVE_NAME: Final = "bundle-sources.tar"
PRESETS: Final = "CMakePresets.json"

_SHA_RE: Final = re.compile(r"^[0-9a-f]{40}$")
_NAME_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_URL_RE: Final = re.compile(r"^https://github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
#: A git ref name, less what git itself refuses; never an option or a glob.
_REF_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/+-]*$")


@dataclass(frozen=True)
class Project:
    name: str
    git: str
    version: str


@dataclass(frozen=True)
class Locked(Project):
    #: What ``version`` was: ``tag``, ``commit`` or ``branch``.
    kind: str
    sha: str


def read_bundle(path: Path, *, url_re: re.Pattern[str] = _URL_RE) -> list[Project]:
    data = yaml.safe_load(path.read_text())
    entries = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        raise ReleaseError(f"{path} lists no projects")
    if data.get("data"):
        raise ReleaseError(f"{path}: `data` downloads are not supported in a release")
    out: list[Project] = []
    bitbucket, elsewhere = [], []
    for entry in entries:
        if not isinstance(entry, dict) or len(entry) != 1:
            raise ReleaseError(f"{path}: a project is one `name: {{git, version, ...}}` entry, got {entry!r}")
        [(name, body)] = entry.items()
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or any(p.name == name for p in out):
            raise ReleaseError(f"{path}: project name {name!r} is not a plain name, or is there twice")
        body = body if isinstance(body, dict) else {}
        git, version = body.get("git"), body.get("version")
        if body.get("dir") or not isinstance(git, str):
            raise ReleaseError(f"{path}: project {name} has no `git` (a `dir` is not released from)")
        # YAML reads 1.20 as the number 1.2.
        if not isinstance(version, str) or not _REF_RE.fullmatch(version) or ".." in version:
            raise ReleaseError(f"{path}: project {name} has version {version!r}; it is a tag, commit or branch name")
        url = git.replace("${GITHUB}", GITHUB)
        if "${BITBUCKET}" in url or "git.ecmwf.int" in url:
            bitbucket.append(name)
        elif not url_re.fullmatch(url):
            elsewhere.append(f"{name} ({git})")
        out.append(Project(name=name, git=url, version=version))
    if bitbucket:
        raise ReleaseError(
            f"{path}: {', '.join(bitbucket)} are in ECMWF's Bitbucket, which CD v3 has no account to read yet"
        )
    if elsewhere:
        raise ReleaseError(f"{path}: {', '.join(elsewhere)}: a project comes from {GITHUB}/<owner>/<repo>")
    return out


def _ls_remote(url: str, refs: Sequence[str]) -> dict[str, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    done = subprocess.run(["git", "ls-remote", url, *refs], capture_output=True, text=True, env=env, check=False)
    if done.returncode != 0:
        raise ReleaseError(f"cannot read {url}: {done.stderr.strip()}")
    pairs = (line.split("\t", 1) for line in done.stdout.splitlines() if "\t" in line)
    return {ref: sha for sha, ref in pairs}


def resolve(project: Project) -> Locked:
    """The commit ``version`` is now: a commit as given, else the tag, else the branch of that name."""
    version = project.version
    if _SHA_RE.fullmatch(version):
        return Locked(**asdict(project), kind="commit", sha=version)
    tag, branch = f"refs/tags/{version}", f"refs/heads/{version}"
    found = _ls_remote(project.git, [tag, f"{tag}^{{}}", branch])
    if sha := found.get(f"{tag}^{{}}", found.get(tag)):
        return Locked(**asdict(project), kind="tag", sha=sha)
    if sha := found.get(branch):
        return Locked(**asdict(project), kind="branch", sha=sha)
    raise ReleaseError(f"{project.name}: {project.git} has no tag or branch {version!r}")


def lock(projects: Sequence[Project], mode: str) -> list[Locked]:
    locked = [resolve(p) for p in projects]
    branches = [f"{p.name} ({p.version})" for p in locked if p.kind == "branch"]
    if branches and mode not in BRANCH_MODES:
        raise ReleaseError(
            f"a {mode} takes every project at a tag or commit, but these follow a branch: {', '.join(branches)}"
        )
    return locked


def ecbundle_create(bundle: Path, src_dir: Path) -> None:
    """ecbundle's CMakeLists.txt over the projects already in ``src_dir``: it leaves a checkout it finds alone."""
    command = [
        *("uvx", "--no-config", "--exclude-newer", ECBUNDLE_DEPS_BEFORE),
        *("--from", f"git+{GITHUB}/ecmwf/ecbundle@{ECBUNDLE_COMMIT}"),
        *("ecbundle-create", "--no-colour", "--bundle", str(bundle), "--src-dir", str(src_dir)),
    ]
    # ecbundle takes <PROJECT>_VERSION, _GIT and _CMAKE from the environment over bundle.yml.
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "SSL_CERT_FILE") or k.startswith("UV_")}
    if subprocess.run(command, env=env, cwd=src_dir, check=False).returncode != 0:
        raise ReleaseError("ecbundle-create failed; see above")


def _own_file(repo_root: Path, src_dir: Path, name: str) -> None:
    """The repo's ``name`` itself, where ecbundle leaves a link to it: the build runs on another machine."""
    there, here = repo_root / name, src_dir / name
    if here.is_symlink():
        here.unlink()
    if there.is_dir():
        shutil.copytree(there, here, symlinks=True)
    elif there.is_file():
        shutil.copyfile(there, here)


def create(
    repo_root: Path,
    mode: str,
    out: Path,
    *,
    url_re: re.Pattern[str] = _URL_RE,
    creator: Callable[[Path, Path], None] = ecbundle_create,
) -> dict[str, Any]:
    """Fill ``out`` with the packed tree and its lock; the lock."""
    bundle = repo_root / "bundle.yml"
    if not (repo_root / PRESETS).is_file():
        raise ReleaseError(f"{repo_root} has no {PRESETS}: a leg's `options` names a preset of it")
    projects = read_bundle(bundle, url_re=url_re)
    locked = lock(projects, mode)
    if out.exists():
        raise ReleaseError(f"{out} exists already; the sources go into a fresh directory")
    src_dir = out / "source"
    src_dir.mkdir(parents=True)
    for p in locked:
        fetch_commit(p.git, p.sha, src_dir / p.name, tag=p.version if p.kind == "tag" else None)
        print(f"{p.name}: {p.kind} {p.version} is {p.sha}")
    creator(bundle, src_dir)
    for name in ("bundle.yml", "arch", PRESETS):
        _own_file(repo_root, src_dir, name)
    if not (src_dir / "CMakeLists.txt").is_file():
        raise ReleaseError("ecbundle-create wrote no CMakeLists.txt")
    archive = out / ARCHIVE_NAME
    _run(["tar", "-cf", str(archive), "--owner=0", "--group=0", "-C", str(src_dir), "."], "packing the sources")
    shutil.rmtree(src_dir)
    record = {
        "mode": mode,
        "ecbundle": ECBUNDLE_COMMIT,
        "projects": [asdict(p) for p in locked],
        "sha256": sha256_file(archive),
    }
    (out / LOCK_NAME).write_text(json.dumps(record, indent=2) + "\n")
    return record


def unpack(artifact: Path, dest: Path) -> Mapping[str, Any]:
    """The tree ``create`` packed into ``artifact``, in the new directory ``dest``; its lock."""
    record: dict[str, Any] = json.loads((artifact / LOCK_NAME).read_text())
    archive = artifact / ARCHIVE_NAME
    if (digest := sha256_file(archive)) != record.get("sha256"):
        raise ReleaseError(f"{archive} has sha256 {digest}, {LOCK_NAME} says {record.get('sha256')}")
    if dest.exists():
        raise ReleaseError(f"{dest} exists already; the sources go into a fresh directory")
    dest.mkdir(parents=True)
    _run(["tar", "-xf", str(archive), "--no-same-owner", "-C", str(dest)], "unpacking the sources")
    return record


def _run(command: Sequence[str], what: str) -> None:
    if subprocess.run(command, check=False).returncode != 0:
        raise ReleaseError(f"{what} failed")


@click.command("bundle-sources")
@click.option("--repo-root", type=click.Path(path_type=Path), default=Path("."), show_default=True)
@click.option("--mode", type=click.Choice([MODE_RELEASE, MODE_PRERELEASE, MODE_REHEARSAL, MODE_NIGHTLY]), required=True)
@click.option("--out", type=click.Path(path_type=Path), required=True, help="A fresh directory for the artifact.")
def create_cmd(repo_root: Path, mode: str, out: Path) -> None:
    """Fetch a bundle's projects at one commit each, and pack them as one CMake project."""
    create(repo_root.resolve(), mode, out.resolve())


@click.command("bundle-unpack")
@click.option("--artifact", type=click.Path(path_type=Path), required=True, help="What bundle-sources wrote.")
@click.option("--dest", type=click.Path(path_type=Path), required=True, help="A fresh directory to unpack into.")
def unpack_cmd(artifact: Path, dest: Path) -> None:
    """Unpack a bundle's sources in a build job; output source-dir."""
    for p in unpack(artifact, dest)["projects"]:
        print(f"{p['name']}: {p['version']} ({p['sha']})")
    write_outputs({"source-dir": str(dest)})
