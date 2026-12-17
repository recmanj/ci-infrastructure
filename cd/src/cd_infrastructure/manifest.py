# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""The release settings of a manifest: `[release]` and `[[deps]].release-ref`.

ci-infrastructure knows neither. They are taken out here, and what is left is a CI manifest, which
ci-infrastructure validates. The file is therefore the release workflow's own (`.ci/release.toml`):
CI refuses a `.ci/manifest.toml` that has them.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from ci_infrastructure import manifest as ci_manifest
from ci_infrastructure._github_api import ManifestSchemaError
from ci_infrastructure.generate_downstream_ci import Manifest, _build_manifest
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

#: With `[release]`, kinds named `release-<channel>` build releases (:doc:`/configuring/releases`), not CI artifacts.
RELEASE_KIND_PREFIX: Final = "release-"
_RELEASE_PACKAGE_NAME_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
#: A `[release] exclude` glob: CMake `file(GLOB)` syntax, nothing CMake or a heredoc reads specially.
_RELEASE_EXCLUDE_RE: Final = re.compile(r"^[A-Za-z0-9._+@=,~*?\[\]/-]+$")


def check_exclude_globs(v: tuple[str, ...]) -> tuple[str, ...]:
    """The rules of a release `exclude` list, in `[release]` or on a leg."""
    for pattern in v:
        parts = pattern.split("/")
        if not pattern or pattern.startswith("/"):
            raise ValueError(f"must be a non-empty glob relative to the install prefix, got {pattern!r}")
        if not _RELEASE_EXCLUDE_RE.fullmatch(pattern):
            raise ValueError(f"must match {_RELEASE_EXCLUDE_RE.pattern!r}, got {pattern!r}")
        if any(part in ("", ".", "..") for part in parts):
            raise ValueError(f"must have no empty, '.' or '..' path component, got {pattern!r}")
        if "**" in pattern:
            raise ValueError(f"'**' is not recursive in CMake file(GLOB); name each directory, got {pattern!r}")
    if len(set(v)) != len(v):
        raise ValueError(f"lists a glob twice: {list(v)}")
    return v


def is_release_kind(kind: str) -> bool:
    return kind.startswith(RELEASE_KIND_PREFIX)


class ReleaseTable(BaseModel):
    """`[release]`: how this repo's releases are named and described. Experimental (CD v3)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    package_name: str | None = Field(
        default=None,
        alias="package-name",
        description="Name of the released package, e.g. the rpm name; `[package].name` when absent.",
    )
    tag_prefix: Literal["", "v"] = Field(
        default="", alias="tag-prefix", description='What precedes the version in a release tag: `""` or `"v"`.'
    )
    version_parts: Literal[3, 4] = Field(
        default=3, alias="version-parts", description="Number of dot-separated parts in a version: 3 or 4."
    )
    summary: str = Field(default="", description="One-line package description.")
    license: str = Field(default="", description="SPDX licence expression, e.g. `Apache-2.0`.")
    vendor: str = Field(default="", description="Package vendor.")
    maintainer: str = Field(default="", description="Package maintainer, e.g. an email address.")
    homepage: str = Field(default="", description="Project URL.")
    exclude: tuple[str, ...] = Field(
        default=(),
        description=(
            "Globs, relative to the install prefix, of installed files to leave out of the package "
            '(e.g. `"lib64/pkgconfig/pkg_test_*.pc"`): CMake `file(GLOB)` syntax, so `*` and `?` stay within '
            "one path component. Each removed path is logged; a glob that matches nothing fails the build."
        ),
    )

    bundle: bool = Field(
        default=False,
        description=(
            "The repo is an ecbundle bundle: what is released is the projects of its `bundle.yml`, as one CMake "
            "project, and its version is `bundle.yml`'s."
        ),
    )
    requires_ci: bool = Field(
        default=True,
        alias="requires-ci",
        description=(
            "Whether the release gate waits for a passed `ci.yml` on the commit. `false` is for a repo that has no "
            "`ci.yml`: the release still builds and tests, and its provenance says CI was not checked."
        ),
    )

    @field_validator("package_name")
    @classmethod
    def _package_name_shape(cls, v: str | None) -> str | None:
        if v is not None and not _RELEASE_PACKAGE_NAME_RE.fullmatch(v):
            raise ValueError(f"must match {_RELEASE_PACKAGE_NAME_RE.pattern!r}, got {v!r}")
        return v

    @field_validator("summary", "license", "vendor", "maintainer", "homepage")
    @classmethod
    def _one_line(cls, v: str) -> str:
        if any(ord(c) < 0x20 or c == "\x7f" for c in v):
            raise ValueError(f"must be a single line without control characters, got {v!r}")
        return v.strip()

    @field_validator("exclude")
    @classmethod
    def _exclude_globs(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        return check_exclude_globs(v)


@dataclass(frozen=True)
class ReleaseDep:
    """A top-level `[[deps]]` entry and what a release build takes it at: a tag or 40-char SHA, fetched as
    source, or False when the leg's image or modules provide it."""

    ci: ci_manifest.DepTable
    release_ref: str | Literal[False] | None

    @property
    def repo(self) -> str | None:
        return self.ci.repo

    @property
    def compiler_inputs(self) -> tuple[str, ...] | None:
        return self.ci.compiler_inputs

    @property
    def packages(self) -> tuple[str, ...]:
        return tuple(self.ci.packages)


@dataclass(frozen=True)
class ReleaseFile:
    ci: ci_manifest.ManifestFile
    release: ReleaseTable
    deps: tuple[ReleaseDep, ...]


def _split(data: Mapping[str, Any]) -> tuple[dict[str, Any], Any, list[Any]]:
    """(the CI manifest, the `[release]` table, each dep's `release-ref`)."""
    ci = {k: v for k, v in data.items() if k != "release"}
    refs: list[Any] = []
    deps = data.get("deps")
    if isinstance(deps, list) and all(isinstance(d, Mapping) for d in deps):
        refs = [d.get("release-ref") for d in deps]
        ci["deps"] = [{k: v for k, v in d.items() if k != "release-ref"} for d in deps]
    packages = data.get("packages")
    for prefix, entry in packages.items() if isinstance(packages, Mapping) else ():
        nested = entry.get("deps") if isinstance(entry, Mapping) else None
        if isinstance(nested, list) and any(isinstance(d, Mapping) and "release-ref" in d for d in nested):
            raise ManifestSchemaError(
                f"[packages.{prefix}] sets release-ref on a dep; it belongs on the top-level [[deps]] only"
            )
    return ci, data.get("release"), refs


def _release_table(data: Any, default_name: str) -> ReleaseTable:
    if data is None:
        raise ManifestSchemaError("has no [release] table")
    try:
        table = ReleaseTable.model_validate(data)
    except ValidationError as exc:
        err = exc.errors()[0]
        where = ".".join(["[release]", *map(str, err["loc"])])
        raise ManifestSchemaError(f"{where} {err['msg'].removeprefix('Value error, ')}") from exc
    if table.package_name is None:
        if not _RELEASE_PACKAGE_NAME_RE.fullmatch(default_name):
            raise ManifestSchemaError(
                f"[package].name {default_name!r} cannot name a release package "
                f"({_RELEASE_PACKAGE_NAME_RE.pattern}): set [release] package-name"
            )
        table.package_name = default_name
    return table


def _release_ref(i: int, dep: ci_manifest.DepTable, ref: Any) -> str | Literal[False] | None:
    where = f"[[deps]][{i}]"
    if dep.repo is None:
        if ref is not None:
            raise ManifestSchemaError(
                f"{where} 'release-ref' without 'repo': a package of this repo is built from the same commit"
            )
        return None
    if ref is None:
        raise ManifestSchemaError(
            f"{where} ({dep.repo}) needs release-ref: a tag or 40-char SHA to build releases "
            "against, or false when the image or modules provide it"
        )
    if ref is False:
        return False
    if isinstance(ref, str) and ref.strip() and not any(c.isspace() for c in ref.strip()):
        return ref.strip()
    raise ManifestSchemaError(f'{where}.release-ref must be a tag or 40-char SHA, e.g. "3.16.0", or false; got {ref!r}')


def _check_kinds(ci: ci_manifest.ManifestFile) -> None:
    """A release leg gets exactly the `[[deps]]` whose `release-ref` is a string, so it declares no others."""
    for kind, body in ci.matrix.items():
        if not is_release_kind(kind):
            continue
        if body.publishes:
            raise ManifestSchemaError(f"[matrix.{kind}] is a release kind: set publishes = false")
        if body.triggers:
            raise ManifestSchemaError(f"[matrix.{kind}] is a release kind: it takes no triggers")
        if body.packages is None:
            raise ManifestSchemaError(f"[matrix.{kind}] is a release kind: list the packages it builds in packages")
        for prefix in ci.built_by(kind):
            if prefix in ci.packages and ci.packages[prefix].deps:
                raise ManifestSchemaError(
                    f"[matrix.{kind}] builds [packages.{prefix}], which declares deps; a release package "
                    "takes its deps from the top-level [[deps]] release-ref only"
                )


def validate(data: Mapping[str, Any]) -> ReleaseFile:
    ci_data, table, refs = _split(data)
    ci = ci_manifest.validate(ci_data)
    release = _release_table(table, ci.package.name)
    deps = tuple(ReleaseDep(d, _release_ref(i, d, refs[i])) for i, d in enumerate(ci.deps))
    _check_kinds(ci)
    return ReleaseFile(ci=ci, release=release, deps=deps)


def load(path: Path) -> tuple[ReleaseFile, Manifest]:
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    return validate(data), _build_manifest(path, _split(data)[0])
