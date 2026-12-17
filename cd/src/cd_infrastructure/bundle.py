# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""A bundle's sources: each project at one commit, fetched once for every leg of a release.

The release gate reads the repo's ``bundle.yml`` (ecbundle) and resolves each project's version to a
commit (:func:`lock_file`); what follows builds those commits, in this run and every re-run of its
jobs. ``bundle-sources`` checks them out, lets ``ecbundle-create`` write the ``CMakeLists.txt`` over
them, and packs the tree with the repo's ``CMakePresets.json``: from there a bundle is one CMake
project. ``bundle-unpack`` is the other end, in a build job.

A release takes each project at a tag or commit; a nightly or rehearsal may follow a branch.
Projects come from https://github.com, anonymously: CD v3 has no account for ECMWF's Bitbucket.
"""

from __future__ import annotations

import hashlib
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
from ci_infrastructure._github_api import write_outputs

from . import ReleaseError
from .nexus import sha256_file
from .source_deps import fetch_commit
from .version import MODE_NIGHTLY, MODE_REHEARSAL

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
#: What an entry may hold. `subdir`, `submodules`, `dir` and the rest reach sources no commit here names.
_PROJECT_KEYS: Final = frozenset({"git", "version", "cmake", "require", "bundle"})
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
    if unknown := sorted(set(data) - {"name", "version", "projects", "options", "cmake", "languages"}):
        raise ReleaseError(f"{path}: a release does not support {unknown}")
    out: list[Project] = []
    bitbucket, elsewhere = [], []
    for entry in entries:
        if not isinstance(entry, dict) or len(entry) != 1:
            raise ReleaseError(f"{path}: a project is one `name: {{git, version, ...}}` entry, got {entry!r}")
        [(name, body)] = entry.items()
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or any(p.name == name for p in out):
            raise ReleaseError(f"{path}: project name {name!r} is not a plain name, or is there twice")
        body = body if isinstance(body, dict) else {}
        if unknown := sorted(set(body) - _PROJECT_KEYS):
            raise ReleaseError(f"{path}: project {name}: a release does not support {unknown}")
        git, version = body.get("git"), body.get("version")
        if not isinstance(git, str):
            raise ReleaseError(f"{path}: project {name} has no `git`")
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


def _git_env() -> dict[str, str]:
    """No configuration from outside: a URL rewrite or a credential helper would fetch something else, or as someone."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return {**env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}


def _ls_remote(url: str, refs: Sequence[str]) -> dict[str, str]:
    # Outside the checkout, whose own .git/config git would read.
    command = ["git", "ls-remote", url, *refs]
    done = subprocess.run(command, capture_output=True, text=True, env=_git_env(), cwd="/", check=False)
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


def lock_file(path: Path, mode: str) -> list[dict[str, str]]:
    """Every project of the ``bundle.yml`` at ``path`` with its commit: the gate's ``bundle`` output."""
    if not path.is_file():
        raise ReleaseError(f"[release] bundle = true, but there is no {path}")
    locked = [asdict(p) for p in lock(read_bundle(path), mode)]
    for p in locked:
        print(f"{p['name']}: {p['kind']} {p['version']} is {p['sha']}")
    return locked


def digest(projects: Sequence[Mapping[str, str]]) -> str:
    """Eight characters that differ when any project is at another commit: part of a leg's job key."""
    text = json.dumps([[p["name"], p["git"], p["sha"]] for p in projects])
    return hashlib.sha256(text.encode()).hexdigest()[:8]


def validate(projects: Any, *, url_re: re.Pattern[str] = _URL_RE) -> list[Locked]:
    """The gate's ``bundle`` output, read back in another job."""
    fields = {
        "name": _NAME_RE,
        "git": url_re,
        "version": _REF_RE,
        "kind": re.compile("tag|commit|branch"),
        "sha": _SHA_RE,
    }
    if not isinstance(projects, list) or not projects:
        raise ReleaseError("no projects: pass the gate's `bundle` output, of a [release] with bundle = true")
    for p in projects:
        if not isinstance(p, dict) or set(p) != set(fields):
            raise ReleaseError(f"{p!r} is not a project of the gate's `bundle` output")
        if bad := sorted(k for k, r in fields.items() if not isinstance(p[k], str) or not r.fullmatch(p[k])):
            raise ReleaseError(f"project {p['name']!r} of the gate's `bundle` output has a malformed {bad}")
    return [Locked(**p) for p in projects]


def ecbundle_create(bundle: Path, src_dir: Path) -> None:
    """ecbundle's CMakeLists.txt over the projects already in ``src_dir``: it leaves a checkout it finds alone."""
    command = [
        *("uvx", "--no-config", "--exclude-newer", ECBUNDLE_DEPS_BEFORE),
        *("--from", f"git+{GITHUB}/ecmwf/ecbundle@{ECBUNDLE_COMMIT}"),
        *("ecbundle-create", "--no-colour", "--bundle", str(bundle), "--src-dir", str(src_dir)),
    ]
    # ecbundle takes <BUNDLE>_<PROJECT>_VERSION, _GIT and _CMAKE from the environment over bundle.yml.
    env = {
        k: v for k, v in _git_env().items() if k in ("PATH", "HOME", "SSL_CERT_FILE") or k.startswith(("UV_", "GIT_"))
    }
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
    projects: Sequence[Locked],
    out: Path,
    *,
    url_re: re.Pattern[str] = _URL_RE,
    creator: Callable[[Path, Path], None] = ecbundle_create,
) -> dict[str, Any]:
    """Fill ``out`` with the packed tree and its lock; the lock."""
    bundle = repo_root / "bundle.yml"
    if not (repo_root / PRESETS).is_file():
        raise ReleaseError(f"{repo_root} has no {PRESETS}: a leg's `options` names a preset of it")
    wanted = [(p.name, p.git, p.version) for p in read_bundle(bundle, url_re=url_re)]
    if wanted != [(p.name, p.git, p.version) for p in projects]:
        raise ReleaseError(f"{bundle} is not the one the gate read: its projects differ")
    if out.exists():
        raise ReleaseError(f"{out} exists already; the sources go into a fresh directory")
    src_dir = out / "source"
    src_dir.mkdir(parents=True)
    for p in projects:
        fetch_commit(p.git, p.sha, src_dir / p.name, tag=p.version if p.kind == "tag" else None, env=_git_env())
        print(f"{p.name}: {p.version} ({p.sha})")
    creator(bundle, src_dir)
    for name in ("bundle.yml", "arch", PRESETS):
        _own_file(repo_root, src_dir, name)
    if not (src_dir / "CMakeLists.txt").is_file():
        raise ReleaseError("ecbundle-create wrote no CMakeLists.txt")
    archive = out / ARCHIVE_NAME
    _run(["tar", "-cf", str(archive), "--owner=0", "--group=0", "-C", str(src_dir), "."], "packing the sources")
    shutil.rmtree(src_dir)
    record = {
        "ecbundle": ECBUNDLE_COMMIT,
        "projects": [asdict(p) for p in projects],
        "sha256": sha256_file(archive),
    }
    (out / LOCK_NAME).write_text(json.dumps(record, indent=2) + "\n")
    return record


def unpack(artifact: Path, projects: Sequence[Locked], dest: Path) -> Mapping[str, Any]:
    """The tree ``create`` packed into ``artifact``, in the new directory ``dest``; refused unless of ``projects``."""
    record: dict[str, Any] = json.loads((artifact / LOCK_NAME).read_text())
    if record.get("projects") != [asdict(p) for p in projects]:
        raise ReleaseError(f"{artifact} holds other commits than this release's: re-run all jobs")
    archive = artifact / ARCHIVE_NAME
    if (found := sha256_file(archive)) != record.get("sha256"):
        raise ReleaseError(f"{archive} has sha256 {found}, {LOCK_NAME} says {record.get('sha256')}")
    if dest.exists():
        raise ReleaseError(f"{dest} exists already; the sources go into a fresh directory")
    dest.mkdir(parents=True)
    _run(["tar", "-xf", str(archive), "--no-same-owner", "-C", str(dest)], "unpacking the sources")
    return record


def _run(command: Sequence[str], what: str) -> None:
    if subprocess.run(command, check=False).returncode != 0:
        raise ReleaseError(f"{what} failed")


_projects_option = click.option("--projects", "projects_json", required=True, help="The gate's bundle output (JSON).")


@click.command("bundle-sources")
@click.option("--repo-root", type=click.Path(path_type=Path), default=Path("."), show_default=True)
@_projects_option
@click.option("--out", type=click.Path(path_type=Path), required=True, help="A fresh directory for the artifact.")
def create_cmd(repo_root: Path, projects_json: str, out: Path) -> None:
    """Fetch a bundle's projects at the commits the gate resolved, and pack them as one CMake project."""
    create(repo_root.resolve(), validate(json.loads(projects_json)), out.resolve())


@click.command("bundle-unpack")
@click.option("--artifact", type=click.Path(path_type=Path), required=True, help="What bundle-sources wrote.")
@_projects_option
@click.option("--dest", type=click.Path(path_type=Path), required=True, help="A fresh directory to unpack into.")
def unpack_cmd(artifact: Path, projects_json: str, dest: Path) -> None:
    """Unpack a bundle's sources in a build job; output source-dir."""
    for p in unpack(artifact, validate(json.loads(projects_json)), dest)["projects"]:
        print(f"{p['name']}: {p['version']} ({p['sha']})")
    write_outputs({"source-dir": str(dest)})
