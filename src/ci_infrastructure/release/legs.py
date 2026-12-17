# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Release legs: the manifest's `[matrix.release-*]` legs, validated, each with its ``_release`` context.

Five channels: ``rpm`` and ``deb`` (built on a runner, published to Nexus), ``hpc-module`` (built on
Atos, installed under ``<hpc root>/<package>/<version>/...``, by default a dry-run root in ``$SCRATCH``),
``conda`` (the repo's conda recipe, built on a runner, published to the Nexus conda channel) and
``tarball`` (the source tarball, built from on a runner, kept as an artifact of the run).

``_release`` is everything the release overlay templates read as ``release``; it is rendered
here, once, so the job script needs nothing but bash (and ``ci-infrastructure-render --release``
reproduces it offline). Release legs carry no ``_resolved``: their deps come from ``release-ref``.
"""

from __future__ import annotations

import json
import re
import shlex
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Final, Literal

from .._errors import CIError
from .._github_api import EXECUTION_HPC_ATOS, EXECUTION_RUNNER, Execution, ManifestSchemaError
from ..check_cd_workflow import DEPLOYER_IMAGES
from ..generate_downstream_ci import Manifest, SchemaError, parse_manifest
from ..hpc.sites import Site, production_roots, site_named
from ..manifest import ManifestFile, check_exclude_globs, is_release_kind
from ..manifest import validate as validate_manifest
from . import ReleaseError
from .cpack import HEREDOC_DELIMITER, Generator, cpack_overrides, deb_filename, exclude_script, rpm_filename
from .detect import ReleaseEvent
from .version import MODE_NIGHTLY, MODE_RELEASE, PACKAGE_RELEASE

State = Literal["build", "already-published"]
STATE_BUILD: Final[State] = "build"
STATE_ALREADY_PUBLISHED: Final[State] = "already-published"

CHANNEL_RPM: Final = "rpm"
CHANNEL_DEB: Final = "deb"
CHANNEL_HPC_MODULE: Final = "hpc-module"
CHANNEL_TARBALL: Final = "tarball"
CHANNEL_CONDA: Final = "conda"
#: The channels that build a system package with CPack and publish it to Nexus.
PACKAGE_GENERATORS: Final[Mapping[str, Generator]] = {CHANNEL_RPM: "RPM", CHANNEL_DEB: "DEB"}
#: Channels milestone 1 builds; each maps to its CPack generator ("" = none: an install tree).
CHANNELS: Final[Mapping[str, str]] = {
    **PACKAGE_GENERATORS,
    CHANNEL_TARBALL: "TGZ",
    CHANNEL_CONDA: "",
    CHANNEL_HPC_MODULE: "",
}
#: Channels with jobs of their own: no leg of another channel shares their kind.
_OWN_KIND: Final = frozenset({CHANNEL_TARBALL, CHANNEL_CONDA})
#: The lane each channel builds in.
CHANNEL_EXECUTION: Final[Mapping[str, Execution]] = {
    CHANNEL_RPM: EXECUTION_RUNNER,
    CHANNEL_DEB: EXECUTION_RUNNER,
    CHANNEL_TARBALL: EXECUTION_RUNNER,
    CHANNEL_CONDA: EXECUTION_RUNNER,
    CHANNEL_HPC_MODULE: EXECUTION_HPC_ATOS,
}
#: Per package channel, the other format's names for an arch and what this one calls it.
_FOREIGN_ARCH: Final[Mapping[str, Mapping[str, str]]] = {
    CHANNEL_RPM: {"amd64": "x86_64", "arm64": "aarch64", "ppc64el": "ppc64le", "all": "noarch"},
    CHANNEL_DEB: {"x86_64": "amd64", "aarch64": "arm64", "ppc64le": "ppc64el", "noarch": "all"},
}
#: The architectures a package leg may name, as its format names them.
_ARCHES: Final[Mapping[str, frozenset[str]]] = {
    CHANNEL_RPM: frozenset({"x86_64", "aarch64", "ppc64le", "s390x", "riscv64", "i686", "noarch"}),
    CHANNEL_DEB: frozenset({"amd64", "arm64", "ppc64el", "s390x", "riscv64", "i386", "armhf", "all"}),
}
#: A distribution package an install test installs first: a name, never an option, a file or apt's
#: ``name+`` / ``name-``.
_DISTRO_PACKAGE_RE: Final = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.+_-]*[A-Za-z0-9])?$")
#: A dnf repository the image knows but leaves off: an id, never a glob or a URL.
_DNF_REPO_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
#: One apt source an install test may be given: a signed binary source on one of Debian's own hosts.
#: The only option is ``check-valid-until=no``, which a dated snapshot or the archive needs; never
#: ``trusted=yes``. No comma: the sample joins the lines with one.
_APT_SOURCE_RE: Final = re.compile(
    r"^deb(?: \[check-valid-until=no\])? https?://(?:deb|snapshot|archive|security)\.debian\.org"
    r"(?:/[A-Za-z0-9][A-Za-z0-9._-]*)+ [a-z][a-z0-9-]*(?:/updates)?(?: [a-z][a-z-]*)+$"
)
#: What a tarball leg may not set: it installs no package and publishes nothing.
_NOT_A_TARBALLS: Final = (
    "arch",
    "exclude",
    "install-prefix",
    "install-test-apt-sources",
    "install-test-command",
    "install-test-image",
    "install-test-packages",
    "install-test-repos",
    "nexus-target",
)
#: What a conda leg may set besides the fields of every leg: the recipe says the rest.
_CONDA_FIELDS: Final = frozenset(
    {
        "channel",
        "channels",
        "conda-dir",
        "container",
        "container-credentials",
        "install-test-command",
        "install-test-image",
        "package-name",
        "platform",
        "python-version",
        "runs-on",
        "variant-configs",
    }
)
#: The conda subdirs a leg may build for; macOS has no container to build in yet.
_CONDA_PLATFORMS: Final = frozenset({"linux-64", "linux-aarch64"})
#: Where a recipe is, and the files of variants beside it: plain names, as the job splits them at spaces.
_CONDA_DIR_RE: Final = re.compile(r"^(?:\.?[A-Za-z0-9_][A-Za-z0-9._-]*)(?:/\.?[A-Za-z0-9_][A-Za-z0-9._-]*)*$")
_VARIANT_CONFIG_RE: Final = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*\.ya?ml$")
_CONDA_NAME_RE: Final = re.compile(r"^[a-z0-9_][a-z0-9_.-]*$")
DEFAULT_CONDA_DIR: Final = ".cd/conda"
#: What a leg may add to conda-forge, which comes first: the channel publish-conda fills (ecbuild is only there).
_CONDA_CHANNELS: Final = frozenset({"https://nexus-test.ecmwf.int/repository/conda-ecmwf-public"})
#: Where a tarball's build is installed, into a staging tree: CMake's own default.
_TARBALL_PREFIX: Final = "/usr/local"
#: Debian policy's package name; CPack would lower-case anything else, so the file would not match.
_PACKAGE_NAME_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_DEB_PACKAGE_NAME_RE: Final = re.compile(r"^[a-z0-9][a-z0-9.+-]+$")

#: Release builds and their install-test images come from our registry only.
TRUSTED_REGISTRY: Final = "eccr.ecmwf.int/"

#: Where HPC modules are installed unless the gate is given another root: a dry-run tree of the
#: troika user's scratch, never the production module tree. Expanded on the cluster.
DEFAULT_HPC_ROOT: Final = "$SCRATCH/cd-v3-dry-run"
#: Where nightlies go, whatever hpc-root a release uses; promote keeps the newest few there.
NIGHTLY_HPC_ROOT: Final = "$SCRATCH/cd-v3-nightly"
#: An HPC leg's install-prefix starts with this; the rest is the leg's own (e.g. ``/GNU/8.5``).
HPC_PREFIX_HEAD: Final = "{root}/{package}/{version}"

BUILD_META_DELIMITER: Final = "CI_RELEASE_BUILD_META"

_ID_UNSAFE_RE: Final = re.compile(r"[^A-Za-z0-9._-]")
_PREFIX_COMPONENT_RE: Final = re.compile(r"^[A-Za-z0-9._+-]+$")
_TOKEN_RE: Final = re.compile(r"^[A-Za-z0-9._-]+$")
#: An HPC root: absolute, or under a cluster variable the troika user's login shell sets; expanded there.
_HPC_ROOT_RE: Final = re.compile(r"^(?P<var>\$(?:SCRATCH|HOME|PERM|HPCPERM))?(?P<path>(?:/[A-Za-z0-9._-]+)+)$")
#: A leg's `modules` line, rendered as `module <line>` into the job script.
_MODULE_LINE_RE: Final = re.compile(r"^[A-Za-z0-9._+/=-]+(?: [A-Za-z0-9._+/=-]+)*$")
#: Paths the nightly gc sweeps, which a release must never be installed under.
_CI_WORK_COMPONENT: Final = "github-ci"


def sanitise_id(s: str) -> str:
    """``g++-11`` -> ``gxx-11``; anything else outside ``[A-Za-z0-9._-]`` -> ``_``."""
    return _ID_UNSAFE_RE.sub("_", s.replace("+", "x"))


def check_install_prefix(prefix: object, *, allow_production: bool = False) -> str:
    """Absolute, normalised, plain components, not ``/``; a site's production root only with allow-production."""
    if not isinstance(prefix, str) or not prefix.startswith("/"):
        raise ReleaseError(f"install-prefix must be an absolute path, got {prefix!r}")
    p = PurePosixPath(prefix)
    parts = p.parts[1:]
    # PurePosixPath keeps a leading `//`, which names the same tree as `/`.
    if not parts or p.parts[0] != "/" or str(p) != prefix or any(c in (".", "..") for c in parts):
        raise ReleaseError(f"install-prefix must be a normalised path below /, got {prefix!r}")
    bad = [c for c in parts if not _PREFIX_COMPONENT_RE.fullmatch(c)]
    if bad:
        raise ReleaseError(f"install-prefix component(s) {bad} outside [A-Za-z0-9._+-]: {prefix!r}")
    for root in () if allow_production else production_roots():
        if prefix == root or prefix.startswith(root + "/"):
            raise ReleaseError(f"install-prefix {prefix!r} is under {root}, refused without allow-production")
    return prefix


def check_hpc_root(root: object, *, allow_production: bool = False, site: Site | None = None) -> str:
    """Where HPC modules go: ``$SCRATCH/...`` (``$HOME``, ``$PERM``, ``$HPCPERM``) or an absolute path.

    Plain components only, never under the CI work tree (``github-ci``, swept nightly), and a
    production root only with allow-production. On a ``site`` that has no production root in
    sites.yml an absolute path is refused: what it would overwrite there is unknown.
    """
    m = _HPC_ROOT_RE.fullmatch(root) if isinstance(root, str) else None
    if m is None:
        raise ReleaseError(
            f"HPC root {root!r} must be $SCRATCH/<dir>... ($HOME, $PERM or $HPCPERM too) or an absolute path, "
            "each component of [A-Za-z0-9._-]"
        )
    parts = m.group("path").split("/")[1:]
    if any(c in (".", "..") for c in parts):
        raise ReleaseError(f"HPC root {root!r} must be normalised (no . or .. components)")
    if _CI_WORK_COMPONENT in parts:
        raise ReleaseError(f"HPC root {root!r} is in the CI work tree ({_CI_WORK_COMPONENT}), which is swept nightly")
    if m.group("var") is None:
        if site is not None and site.production_root is None:
            raise ReleaseError(
                f"HPC root {root!r} is an absolute path, but site {site.name!r} has no production-root in "
                "sites.yml: only a root under a cluster variable ($SCRATCH/...) is taken there"
            )
        check_install_prefix(m.group("path"), allow_production=allow_production)
    return str(root)


def site_root(root: str, site: Site) -> str:
    """``root`` for a leg on ``site``: under a cluster variable, a site synced with no other has a root of its own.

    ``$SCRATCH`` may be one file system for several clusters, and a module is built for ``ag`` and for ``ac``
    with one compiler, so one prefix. Beside the shared root, not in it, where the packages are. An
    absolute root is the site's own tree already.
    """
    return f"{root}-{site.name}" if root.startswith("$") and site.sync_tag is None else root


def hpc_prefix(template: object, *, root: str, package: str, version: str) -> str:
    """An HPC leg's install-prefix (``{root}/{package}/{version}[/...]``) for this release."""
    if not isinstance(template, str) or not template.startswith(HPC_PREFIX_HEAD):
        raise ReleaseError(f"an hpc-module install-prefix starts with {HPC_PREFIX_HEAD!r}, got {template!r}")
    rest = template.removeprefix(HPC_PREFIX_HEAD)
    tail = rest.split("/")[1:] if rest else []
    if (rest and not rest.startswith("/")) or any(c in ("", ".", "..") or not _TOKEN_RE.fullmatch(c) for c in tail):
        raise ReleaseError(
            f"install-prefix {template!r}: after {HPC_PREFIX_HEAD!r} only /<component>... of {_TOKEN_RE.pattern}"
        )
    for what, value in (("package", package), ("version", version)):
        if not _TOKEN_RE.fullmatch(value):
            raise ReleaseError(f"the HPC {what} {value!r} must match {_TOKEN_RE.pattern}")
    return f"{root}/{package}/{version}{rest}"


def prefix_shell_word(prefix: str) -> str:
    """``$SCRATCH/a/b`` -> ``"$SCRATCH"/a/b``: one shell word that expands the variable and nothing else."""
    m = _HPC_ROOT_RE.fullmatch(prefix)
    if m is not None and m.group("var"):
        return f'"{m.group("var")}"{shlex.quote(m.group("path"))}'
    return shlex.quote(prefix)


def _require_str(kind: str, leg: Mapping[str, Any], key: str) -> str:
    value = leg.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ReleaseError(f"[matrix.{kind}] leg {_describe(leg)} needs {key!r} (a non-empty string)")
    return value


def _require_token(kind: str, leg: Mapping[str, Any], key: str) -> str:
    value = _require_str(kind, leg, key)
    if not _TOKEN_RE.fullmatch(value):
        raise ReleaseError(f"[matrix.{kind}] {key} {value!r} must match {_TOKEN_RE.pattern}")
    return value


def _describe(leg: Mapping[str, Any]) -> str:
    return "(" + ", ".join(f"{k}={leg[k]}" for k in ("platform", "channel") if k in leg) + ")"


def _check_containers(kind: str, leg: Mapping[str, Any]) -> None:
    if not _require_str(kind, leg, "container").startswith(TRUSTED_REGISTRY):
        raise ReleaseError(f"[matrix.{kind}] container {leg['container']!r} is not from {TRUSTED_REGISTRY}")
    if leg["container"].startswith(DEPLOYER_IMAGES):
        raise ReleaseError(f"[matrix.{kind}] container {leg['container']!r}: a build never runs as the deployer")
    # Whatever the channel: a job may take its container from this field.
    if str(leg.get("install-test-image", "")).startswith(DEPLOYER_IMAGES):
        raise ReleaseError(
            f"[matrix.{kind}] install-test-image {leg['install-test-image']!r}: an install test never runs "
            "as the deployer"
        )


def _validate_conda(kind: str, leg: Mapping[str, Any]) -> None:
    if unknown := sorted(set(leg) - _CONDA_FIELDS):
        raise ReleaseError(f"[matrix.{kind}] {unknown}: a conda leg takes only {sorted(_CONDA_FIELDS)}")
    _check_containers(kind, leg)
    if not _require_str(kind, leg, "install-test-image").startswith(TRUSTED_REGISTRY):
        raise ReleaseError(
            f"[matrix.{kind}] install-test-image {leg['install-test-image']!r} is not from {TRUSTED_REGISTRY}"
        )
    _require_str(kind, leg, "install-test-command")
    if (platform := _require_str(kind, leg, "platform")) not in _CONDA_PLATFORMS:
        raise ReleaseError(f"[matrix.{kind}] platform {platform!r}: a conda leg builds {sorted(_CONDA_PLATFORMS)} only")
    if not isinstance(where := leg.get("conda-dir", DEFAULT_CONDA_DIR), str) or not _CONDA_DIR_RE.fullmatch(where):
        raise ReleaseError(f"[matrix.{kind}] conda-dir {where!r}: the recipe's directory, relative to the repo's root")
    channels = leg.get("channels", [])
    if not isinstance(channels, list) or not set(map(str, channels)) <= _CONDA_CHANNELS:
        raise ReleaseError(f"[matrix.{kind}] channels {channels!r}: besides conda-forge only {sorted(_CONDA_CHANNELS)}")
    configs = leg.get("variant-configs", [])
    if not isinstance(configs, list) or not all(
        isinstance(c, str) and _VARIANT_CONFIG_RE.fullmatch(c) for c in configs
    ):
        raise ReleaseError(f"[matrix.{kind}] variant-configs {configs!r}: a list of .yaml file names in conda-dir")


def validate_leg(kind: str, leg: Mapping[str, Any], *, execution: str, allow_production: bool = False) -> None:
    """The fields a release leg must set; what CI legs may leave to defaults, a release may not."""
    channel = _require_str(kind, leg, "channel")
    if channel not in CHANNELS:
        raise ReleaseError(f"[matrix.{kind}] channel {channel!r}: this release lane builds {sorted(CHANNELS)} only")
    lane = CHANNEL_EXECUTION[channel]
    if execution != lane:
        raise ReleaseError(f"[matrix.{kind}] execution {execution!r}: the {channel} channel builds on {lane!r}")
    if channel == CHANNEL_CONDA:
        _validate_conda(kind, leg)
        return
    spec = _require_str(kind, leg, "job-script")
    if not spec.endswith(".j2"):
        raise ReleaseError(f"[matrix.{kind}] job-script {spec!r} must be a .j2 recipe extending cmake-all-lanes")
    # Options name the CMake preset, as in the base template; a release names it explicitly.
    _require_str(kind, leg, "options")
    if leg.get("tests", True) is False:
        raise ReleaseError(f"[matrix.{kind}] a release leg runs its tests: drop tests = false")
    _check_containers(kind, leg)
    _require_str(kind, leg, "build-type")
    _require_token(kind, leg, "platform")
    if "package-name" in leg and (
        channel == CHANNEL_HPC_MODULE
        or not isinstance(leg["package-name"], str)
        or not _PACKAGE_NAME_RE.fullmatch(leg["package-name"])
    ):
        raise ReleaseError(
            f"[matrix.{kind}] package-name {leg['package-name']!r}: an rpm, deb or tarball leg may name its package "
            f"({_PACKAGE_NAME_RE.pattern}); an HPC module is named by [release] package-name"
        )
    if channel == CHANNEL_TARBALL:
        if given := [key for key in _NOT_A_TARBALLS if key in leg]:
            raise ReleaseError(
                f"[matrix.{kind}] {given}: a tarball is tested by a build from it, and neither installed nor published"
            )
        return
    command = _require_str(kind, leg, "install-test-command")
    if channel == CHANNEL_HPC_MODULE:
        for key in ("install-test-packages", "install-test-repos", "install-test-apt-sources"):
            if key in leg:
                raise ReleaseError(f"[matrix.{kind}] {key}: an HPC install test loads modules, installs nothing")
        _require_token(kind, leg, "site")
        modules = leg.get("modules", [])
        if not isinstance(modules, list) or not all(
            isinstance(m, str) and _MODULE_LINE_RE.fullmatch(m) for m in modules
        ):
            raise ReleaseError(
                f"[matrix.{kind}] modules {modules!r}: a list of `module` arguments, words of [A-Za-z0-9._+/=-]"
            )
        if command.startswith("/"):
            raise ReleaseError(
                f"[matrix.{kind}] install-test-command {command!r}: on HPC it runs in the unpacked prefix, "
                "so name the program relative to it (bin/...)"
            )
        hpc_prefix(leg.get("install-prefix"), root="/r", package="p", version="v")
        return
    if not _require_str(kind, leg, "install-test-image").startswith(TRUSTED_REGISTRY):
        raise ReleaseError(
            f"[matrix.{kind}] install-test-image {leg['install-test-image']!r} is not from {TRUSTED_REGISTRY}"
        )
    for key in ("arch", "nexus-target"):
        _require_token(kind, leg, key)
    if (native := _FOREIGN_ARCH[channel].get(leg["arch"])) is not None:
        raise ReleaseError(f"[matrix.{kind}] arch {leg['arch']!r}: the {channel} name of this arch is {native!r}")
    if leg["arch"] not in _ARCHES[channel]:
        raise ReleaseError(
            f"[matrix.{kind}] arch {leg['arch']!r} is not a {channel} architecture "
            f"({', '.join(sorted(_ARCHES[channel]))})"
        )
    install_test_packages(kind, leg)
    install_test_repos(kind, leg)
    install_test_apt_sources(kind, leg)
    check_install_prefix(leg.get("install-prefix"), allow_production=allow_production)


def install_test_packages(kind: str, leg: Mapping[str, Any]) -> list[str]:
    """What the install test installs before the package (e.g. ``epel-release``): package names only."""
    names = leg.get("install-test-packages", [])
    if not isinstance(names, list) or not all(
        isinstance(n, str) and _DISTRO_PACKAGE_RE.fullmatch(n) and not n.endswith((".rpm", ".deb")) for n in names
    ):
        raise ReleaseError(
            f"[matrix.{kind}] install-test-packages {names!r}: a list of distribution package names, each "
            f"{_DISTRO_PACKAGE_RE.pattern} and not a .rpm or .deb file"
        )
    return list(names)


def install_test_repos(kind: str, leg: Mapping[str, Any]) -> list[str]:
    """The repositories of its image an rpm leg's install test switches on (``powertools`` on Rocky 8)."""
    repos = leg.get("install-test-repos", [])
    if repos and leg.get("channel") != CHANNEL_RPM:
        raise ReleaseError(f"[matrix.{kind}] install-test-repos: only an rpm leg installs with dnf")
    if not isinstance(repos, list) or not all(isinstance(r, str) and _DNF_REPO_RE.fullmatch(r) for r in repos):
        raise ReleaseError(
            f"[matrix.{kind}] install-test-repos {repos!r}: a list of dnf repository ids, each {_DNF_REPO_RE.pattern}"
        )
    return list(repos)


def install_test_apt_sources(kind: str, leg: Mapping[str, Any]) -> list[str]:
    """The apt sources a deb leg's install test uses in place of its image's (an archived release)."""
    lines = leg.get("install-test-apt-sources", [])
    if lines and leg.get("channel") != CHANNEL_DEB:
        raise ReleaseError(f"[matrix.{kind}] install-test-apt-sources: only a deb leg installs with apt")
    if not isinstance(lines, list) or not all(isinstance(s, str) and _APT_SOURCE_RE.fullmatch(s) for s in lines):
        raise ReleaseError(
            f"[matrix.{kind}] install-test-apt-sources {lines!r}: a list of one-line apt sources, each "
            f"{_APT_SOURCE_RE.pattern}"
        )
    return list(lines)


@dataclass(frozen=True)
class ReleaseManifest:
    raw: ManifestFile
    m: Manifest

    @property
    def package_name(self) -> str:
        assert self.raw.release is not None and self.raw.release.package_name is not None
        return self.raw.release.package_name


def load(manifest_path: Path) -> ReleaseManifest:
    try:
        with manifest_path.open("rb") as fh:
            raw = validate_manifest(tomllib.load(fh))
        m = parse_manifest(manifest_path)
    except (ManifestSchemaError, SchemaError, OSError, tomllib.TOMLDecodeError) as exc:
        raise ReleaseError(f"{manifest_path}: {exc}") from exc
    if raw.release is None:
        raise ReleaseError(f"{manifest_path} has no [release] table")
    return ReleaseManifest(raw=raw, m=m)


def source_deps(rm: ReleaseManifest) -> list[dict[str, str]]:
    """The top-level `[[deps]]` with a string release-ref: one per package, built from source."""
    out: list[dict[str, str]] = []
    for d in rm.raw.deps:
        if not isinstance(d.release_ref, str):
            continue
        assert d.repo is not None  # the schema refuses release-ref without repo
        if d.compiler_inputs != ():
            raise ReleaseError(
                f"[[deps]] {d.repo}: release-ref {d.release_ref!r} on a compiled dep (compiler-inputs "
                f"{list(d.compiler_inputs) if d.compiler_inputs is not None else 'unset'}); only source deps "
                "(compiler-inputs = []) can be fetched for a release yet. Use release-ref = false for one the "
                "image provides"
            )
        out += [{"repo": d.repo, "package": p, "ref": d.release_ref} for p in d.packages]
    return out


def leg_id(kind: str, leg: Mapping[str, Any], compiler_inputs: Sequence[str]) -> str:
    # A leg's own package-name is part of it: a server and a UI may share a platform and compiler.
    parts = [
        kind.removeprefix("release-"),
        str(leg.get("package-name", "")),
        str(leg.get("platform", "")),
        *(str(leg.get(f, "")) for f in compiler_inputs),
        *([f"py{leg['python-version']}"] if leg.get("channel") == CHANNEL_CONDA and "python-version" in leg else []),
    ]
    return sanitise_id("-".join(p for p in parts if p))


def job_key(package_name: str, tag_part: str, leg: str, sha: str, bundle_id: str = "") -> str:
    """Package, tag, leg and commit: a rerun of rc2 can never meet an rc1 build's paths or names.

    A bundle's commit does not say what is built: the commits of its projects are part of its key.
    """
    return sanitise_id("-".join(filter(None, (package_name, tag_part, leg, sha[:8], bundle_id))))


def _leg_exclude(kind: str, leg: Mapping[str, Any], default: Sequence[str]) -> tuple[str, ...]:
    """The leg's own `exclude`, which replaces `[release] exclude`: legs of one repo may ship different files."""
    if "exclude" not in leg:
        return tuple(default)
    globs = leg["exclude"]
    if not isinstance(globs, list) or not all(isinstance(g, str) for g in globs):
        raise ReleaseError(f"[matrix.{kind}] exclude {globs!r}: a list of globs, as [release] exclude")
    try:
        return check_exclude_globs(tuple(globs))
    except ValueError as exc:
        raise ReleaseError(f"[matrix.{kind}] exclude: {exc}") from exc


def release_context(
    rm: ReleaseManifest,
    kind: str,
    leg: Mapping[str, Any],
    event: ReleaseEvent,
    *,
    allow_production: bool = False,
    state: State = STATE_BUILD,
    hpc_root: str = DEFAULT_HPC_ROOT,
    bundle_id: str = "",
) -> dict[str, Any]:
    mk = rm.m.matrices[kind]
    validate_leg(kind, leg, execution=mk.execution, allow_production=allow_production)
    meta = rm.raw.release
    assert meta is not None
    version = event.version
    channel = str(leg["channel"])
    generator = CHANNELS[channel]
    compiler_inputs = rm.m.packages[mk.packages[0]].compiler_inputs if mk.packages else rm.m.compiler_inputs
    lid = leg_id(kind, leg, compiler_inputs)
    # One repo may ship several packages (a server and a UI): a package leg may name its own.
    name = str(leg.get("package-name", rm.package_name))
    # What a tarball or a conda package leaves out is CPACK_SOURCE_IGNORE_FILES' or the recipe's to say.
    exclude = () if channel in _OWN_KIND else _leg_exclude(kind, leg, meta.exclude)
    run_name = version.nightly or (version.tag_suffix if version.tag else "rehearsal")
    ctx: dict[str, Any] = {
        "mode": version.mode,
        "tag": version.tag or "",
        "version": version.base,
        "package_name": name,
        "channel": channel,
        "cpack_generator": generator,
        "kind": kind,
        "leg_id": lid,
        "job_key": job_key(name, run_name, lid, event.sha, bundle_id),
        "sha": event.sha,
        "head_sha": event.head_sha,
        "state": state,
        "exclude": list(exclude),
        # Of the commits of a bundle's projects; promote keeps one version to one.
        "bundle_id": bundle_id,
    }
    if meta.bundle and channel != CHANNEL_HPC_MODULE:
        raise ReleaseError(f"[matrix.{kind}] a bundle is released as HPC modules only, not on the {channel} channel")
    if version.mode == MODE_NIGHTLY and channel != CHANNEL_HPC_MODULE:
        raise ReleaseError(f"[matrix.{kind}] a nightly releases HPC modules only, not the {channel} channel")
    if channel == CHANNEL_HPC_MODULE:
        # The version directory and module version, as v2 names them (``2.5.0-rc1``, ``2.5.0-RC1``).
        hpc_version = version.hpc_version
        try:
            site = site_named(str(leg["site"]))
        except CIError as exc:
            raise ReleaseError(f"release leg of {kind}: {exc}") from exc
        prefix = hpc_prefix(
            leg["install-prefix"],
            root=site_root(check_hpc_root(hpc_root, allow_production=allow_production, site=site), site),
            package=rm.package_name,
            version=hpc_version,
        )
        ctx |= {
            "pkg_version": hpc_version,
            "pkg_release": "",
            "prefix": prefix,
            "filename": f"{rm.package_name}-{hpc_version}-{lid}.tar.zst",
            "nexus_target": "",
            # What hpc-sync-tag syncs, and tags (a release only; a prerelease is synced, not tagged).
            "module": {
                "name": rm.package_name,
                "version": hpc_version,
                "tag": "new" if version.mode == MODE_RELEASE else "",
            },
            # False: the site has no such step, or a nightly, which never gets one; release-record says so.
            "sync_tag": site.sync_tag is not None and version.mode != MODE_NIGHTLY,
            "cpack_overrides": "",
            "exclude_script": "",
            "install_test_packages": [],
            "install_test_repos": [],
            "install_test_apt_sources": [],
            # ecbuild sets CMAKE_INSTALL_RPATH_USE_LINK_PATH, so every library linked from a loaded
            # module (Qt, a shared Boost, Python) lands in the RUNPATH; the site's modules live here.
            "runpath_roots": [site.production_root] if site.production_root else [],
        }
    elif channel == CHANNEL_CONDA:
        prefix = ""
        if not _CONDA_NAME_RE.fullmatch(name):
            raise ReleaseError(
                f"[matrix.{kind}] a conda package's name must match {_CONDA_NAME_RE.pattern}, got {name!r}"
            )
        ctx |= {
            # As the recipes spell the tag: 2.5.0rc1, which conda sorts before 2.5.0.
            "pkg_version": version.pypi_version,
            "pkg_release": "",
            "prefix": prefix,
            # conda-build names the build, by a hash; the install test's receipt has the whole name.
            "filename": f"{name}-{version.pypi_version}-*",
            "nexus_target": "",
            "channels": ["conda-forge", *leg.get("channels", [])],
            "conda_dir": leg.get("conda-dir", DEFAULT_CONDA_DIR),
            "variant_configs": list(leg.get("variant-configs", [])),
        }
    elif channel == CHANNEL_TARBALL:
        prefix = _TARBALL_PREFIX
        ctx |= {
            # The project names the file, as with v2: an rc's has the plain version.
            "pkg_version": version.base,
            "pkg_release": "",
            "prefix": prefix,
            "filename": f"{name}-{version.base}-Source.tar.gz",
            "nexus_target": "",
            "cpack_overrides": "",
            "exclude_script": "",
            "runpath_roots": [],
            "install_test_packages": [],
            "install_test_repos": [],
            "install_test_apt_sources": [],
        }
    else:
        prefix = str(leg["install-prefix"])
        if channel == CHANNEL_DEB:
            if not _DEB_PACKAGE_NAME_RE.fullmatch(name):
                raise ReleaseError(
                    f"[matrix.{kind}] a deb's package name must match {_DEB_PACKAGE_NAME_RE.pattern}, got "
                    f"{name!r}: set the leg's package-name"
                )
            if not meta.maintainer:
                raise ReleaseError(f"[matrix.{kind}] a deb needs [release] maintainer (its Maintainer field)")
            pkg_version = version.deb_version
            filename = deb_filename(name, pkg_version, PACKAGE_RELEASE, str(leg["arch"]))
        else:
            pkg_version = version.rpm_version
            filename = rpm_filename(name, pkg_version, PACKAGE_RELEASE, str(leg["arch"]))
        ctx |= {
            "pkg_version": pkg_version,
            "pkg_release": PACKAGE_RELEASE,
            "prefix": prefix,
            "filename": filename,
            "nexus_target": str(leg["nexus-target"]),
            "cpack_overrides": cpack_overrides(
                meta,
                generator=PACKAGE_GENERATORS[channel],
                package_name=name,
                version=pkg_version,
                install_prefix=prefix,
                package_release=PACKAGE_RELEASE,
            ),
            "exclude_script": exclude_script(exclude, install_prefix=prefix),
            # install-test-package checks a package's RUNPATH against its prefix alone.
            "runpath_roots": [],
            "install_test_packages": install_test_packages(kind, leg),
            "install_test_repos": install_test_repos(kind, leg),
            "install_test_apt_sources": install_test_apt_sources(kind, leg),
        }
    ctx["prefix_sh"] = prefix_shell_word(prefix)
    filename = ctx["filename"]
    build_meta = {k: ctx[k] for k in ("mode", "tag", "version", "pkg_version", "package_name", "prefix", "channel")}
    build_meta |= {
        "repo": rm.m.repo,
        "kind": kind,
        "leg_id": lid,
        "job_key": ctx["job_key"],
        "sha": event.sha,
        "head_sha": event.head_sha,
        "filename": filename,
        "exclude": list(exclude),
        "container": leg.get("container"),
        "options": leg.get("options"),
        "build_type": leg.get("build-type"),
    }
    if channel == CHANNEL_HPC_MODULE:
        build_meta |= {"site": leg.get("site"), "modules": list(leg.get("modules") or [])}
    ctx["build_meta"] = json.dumps(build_meta, indent=2, sort_keys=True)
    if BUILD_META_DELIMITER in ctx["build_meta"]:
        raise ReleaseError(f"build metadata contains the heredoc delimiter {BUILD_META_DELIMITER}")
    assert HEREDOC_DELIMITER not in ctx["build_meta"]
    return ctx


def expand(
    rm: ReleaseManifest,
    kinds: Sequence[str],
    event: ReleaseEvent,
    *,
    allow_production: bool = False,
    hpc_root: str = DEFAULT_HPC_ROOT,
    bundle_id: str = "",
) -> dict[str, list[dict[str, Any]]]:
    """Per kind, its legs with ``_release`` (state ``build``); no ``_resolved``.

    ``hpc_root``: where the hpc-module legs install (their ``{root}``). ``bundle_id``: of a bundle's projects.
    """
    out: dict[str, list[dict[str, Any]]] = {}
    seen: dict[str, str] = {}
    artifacts: dict[tuple[str, str], str] = {}
    for kind in kinds:
        if not is_release_kind(kind):
            raise ReleaseError(f"kind {kind!r} is not a release kind (release-<channel>)")
        mk = rm.m.matrices.get(kind)
        if mk is None:
            raise ReleaseError(f"{rm.m.path} has no [matrix.{kind}]")
        if not mk.legs:
            raise ReleaseError(f"[matrix.{kind}] has no legs")
        legs = []
        for leg in mk.legs:
            if "_release" in leg or "_resolved" in leg:
                raise ReleaseError(f"[matrix.{kind}] a leg may not set _release or _resolved itself")
            ctx = release_context(
                rm, kind, leg, event, allow_production=allow_production, hpc_root=hpc_root, bundle_id=bundle_id
            )
            if (twin := seen.get(ctx["leg_id"])) is not None:
                raise ReleaseError(f"[matrix.{kind}] two legs share the leg id {ctx['leg_id']!r} (also in {twin})")
            seen[ctx["leg_id"]] = kind
            # Two legs writing one Nexus file or one HPC prefix: the second would be "already published"
            # with the first's bytes.
            if ctx["channel"] == CHANNEL_HPC_MODULE:
                artifact = (f"hpc:{leg['site']}", ctx["prefix"])
                where = f"the HPC prefix {ctx['prefix']} on {leg['site']}"
            elif ctx["channel"] == CHANNEL_CONDA:
                # The manifest has refused two legs of one platform and python-version.
                artifact, where = ("conda", ctx["leg_id"]), ctx["filename"]
            elif ctx["channel"] == CHANNEL_TARBALL:
                artifact = ("tarball", ctx["filename"])
                where = ctx["filename"]
            else:
                artifact = (ctx["nexus_target"], ctx["filename"])
                where = f"{ctx['filename']} to nexus-target {ctx['nexus_target']!r}"
            if (other := artifacts.get(artifact)) is not None:
                raise ReleaseError(f"[matrix.{kind}] legs {other!r} and {ctx['leg_id']!r} both make {where}")
            artifacts[artifact] = ctx["leg_id"]
            legs.append({**leg, "_release": ctx})
        channels = {leg["_release"]["channel"] for leg in legs}
        if len(channels) > 1 and (own := sorted(channels & _OWN_KIND)):
            raise ReleaseError(f"[matrix.{kind}] a {own[0]} leg needs a kind of its own: [matrix.release-{own[0]}]")
        out[kind] = legs
    return out
