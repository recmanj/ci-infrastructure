# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""The schema of `.ci/manifest.toml`: one model per TOML table.

Cross-manifest rules (the `needs` graph, trigger cycles) live in `generate_downstream_ci`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any, Final, Literal, TypeAlias

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ._github_api import (
    _OPTION_TOKEN_RE,
    EXECUTION_HPC_ATOS,
    EXECUTION_RUNNER,
    Execution,
    ManifestSchemaError,
    resolve_reuse_matrix,
)

Visibility: TypeAlias = Literal["public", "private"]
VISIBILITY_PUBLIC: Final[Visibility] = "public"
VISIBILITY_PRIVATE: Final[Visibility] = "private"

_LANES: Final = frozenset({EXECUTION_RUNNER, EXECUTION_HPC_ATOS})

TRIGGER_UPSTREAM_CHANGE: Final = "upstream-change"
TRIGGER_REBUILD_REQUEST: Final = "rebuild-request"
_VALID_TRIGGERS: Final = frozenset({TRIGGER_UPSTREAM_CHANGE, TRIGGER_REBUILD_REQUEST})

_ARTIFACT_PREFIX_RE: Final = re.compile(r"^[A-Za-z0-9_-]+$")

CiYml: TypeAlias = Literal["generated", "custom"]
CI_YML_GENERATED: Final[CiYml] = "generated"
FROM_DEPENDENCIES: Final = "from-dependencies"
FROM_DEPENDENCIES_RE: Final = re.compile(rf"^{FROM_DEPENDENCIES}\+(\d+)$")
_CRON_FIELD_RE: Final = re.compile(r"^[0-9*,/-]+$")


def _check_ci_schedule(v: Any) -> str | bool:
    if v is False or (isinstance(v, str) and FROM_DEPENDENCIES_RE.match(v)):
        return v
    fields = v.split() if isinstance(v, str) else []
    if len(fields) == 5 and all(_CRON_FIELD_RE.match(f) for f in fields):
        return " ".join(fields)
    raise ValueError(
        f"'ci-schedule' takes \"{FROM_DEPENDENCIES}+<minutes>\", false or a five-field cron string, got {v!r}"
    )


#: Kinds named `release-<channel>` build releases (see :doc:`/configuring/releases`), not CI artifacts.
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


def _check_repo(v: str) -> str:
    if v.count("/") != 1 or not all(v.split("/", 1)):
        raise ValueError(f"repo must be 'owner/name', got {v!r}")
    return v


def _check_install_dirs(v: tuple[str, ...]) -> tuple[str, ...]:
    for d in v:
        parts = PurePosixPath(d).parts
        if not d or d.startswith("/") or ".." in parts or any(c in d for c in ":;$`\\\n"):
            raise ValueError(f"'add-to-path' takes directories inside the install tree, e.g. \"bin\"; got {d!r}")
    return v


# PATH has add-to-path; the CI composes the other two from every dep itself.
_RESERVED_ENV = frozenset({"PATH", "LD_LIBRARY_PATH", "CMAKE_PREFIX_PATH"})


def _check_set_env(v: dict[str, str]) -> dict[str, str]:
    for name, value in v.items():
        if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", name) or name in _RESERVED_ENV:
            raise ValueError(
                f"'set-env' takes environment variable names other than {', '.join(sorted(_RESERVED_ENV))}; "
                f"got {name!r}"
            )
        # Exported in double quotes on the cluster, and one line of GITHUB_ENV on a runner.
        if any(c in value for c in '"$`\\\n'):
            raise ValueError(f"'set-env' values cannot contain quotes, $, backticks, or newlines; got {value!r}")
    return v


def _check_compiler_inputs(v: tuple[str, ...]) -> tuple[str, ...]:
    cleaned = tuple(s.strip() for s in v)
    if any(not s for s in cleaned):
        raise ValueError(f"'compiler-inputs' contains an empty entry: {list(v)!r}")
    return cleaned


class _Table(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class PackageTable(_Table):
    """`[package]`: this repo's own package."""

    name: str = Field(
        min_length=1,
        description="Package name, unique across the graph. Other manifests' `needs` refer to it as `<name>/<kind>`.",
    )
    prefix: str = Field(
        default="",
        min_length=1,
        description="Artifact-name prefix, `name` when absent. Consumers name it in `[[deps]].package`.",
    )
    repo: str | None = Field(
        default=None,
        description="`owner/name` of this repo. The resolver falls back to `--self-repo`; the generator requires it.",
    )
    compiler_inputs: tuple[str, ...] = Field(
        alias="compiler-inputs",
        description="Leg fields naming the compilers in this package's artifact name, joined in alphabetical "
        "field-name order. `[]` for an uncompiled package.",
    )
    visibility: Visibility = Field(
        description="`public` or `private`. A public repo triggers a private "
        "consumer by dispatch rather than `workflow_call`. Set it only once the security and exposure risks "
        "are understood, see :doc:`/configuring/manifest`.",
    )
    submodules: Literal["true", "recursive"] | None = Field(
        default=None, description="`actions/checkout` `submodules` for the build jobs."
    )
    meta: bool = Field(
        strict=True,
        default=False,
        description="An umbrella package: no artifact of its own. A dep on it stands for its `[[deps]]`.",
    )
    add_to_path: tuple[str, ...] = Field(
        default=(),
        alias="add-to-path",
        description="Directories of the install tree, relative to it, that a consumer's build job puts on `PATH`, "
        'e.g. `["bin"]` for tools the consumer\'s tests run. Nothing by default.',
    )
    set_env: dict[str, str] = Field(
        default_factory=dict,
        alias="set-env",
        description="Environment variables a consumer's build job sets; `{prefix}` in a value stands for this "
        'package\'s install prefix, e.g. `{ PLUGINS_MANIFEST_PATH = "{prefix}/share/plugins" }`. Nothing by default.',
    )
    git_read: tuple[str, ...] = Field(
        default=(),
        alias="git-read",
        description="`owner/name` of repos the runner build fetches over git, e.g. a cargo git dependency. "
        "The job gets a token that can only read these; same owner as `repo`.",
    )
    fork_pull_requests: bool = Field(
        strict=True,
        default=False,
        alias="fork-pull-requests",
        description="Run CI for pull requests from forks once a maintainer re-runs their failed run; "
        'needs `visibility = "public"`, see :doc:`/configuring/fork-pull-requests`.',
    )
    allow_stale_deps: bool = Field(
        strict=True,
        default=False,
        alias="allow-stale-deps",
        description="The default of `[[deps]].allow-stale` for the deps of `[package]`. "
        "Once set here or in any `[packages.<prefix>]`, every one of them sets it too, to the same value.",
    )
    ci_yml: CiYml = Field(
        default=CI_YML_GENERATED,
        alias="ci-yml",
        description="`generated`: the generator writes `.github/workflows/ci.yml`. `custom`: the repo writes "
        "its own, which the generator never touches.",
    )
    ci_schedule: str | bool = Field(
        default=f"{FROM_DEPENDENCIES}+15",
        alias="ci-schedule",
        description=f'When `ci.yml` runs on its own: `"{FROM_DEPENDENCIES}+<minutes>"`, that many minutes '
        "after the latest schedule of the dependencies; `false` for never; or a cron string (UTC). A repo "
        "without a dependency that has a schedule sets it.",
    )
    ci_pre_commit: bool = Field(
        strict=True,
        default=True,
        alias="ci-pre-commit",
        description="Run the repository's pre-commit hooks in `ci.yml`.",
    )
    full_history: bool = Field(
        strict=True,
        default=False,
        alias="full-history",
        description="Check the repository out with its whole history in `ci.yml`, e.g. for setuptools-scm.",
    )
    ci_paths_ignore: tuple[str, ...] = Field(
        default=(),
        alias="ci-paths-ignore",
        description="`paths-ignore` of `ci.yml`'s `push` and `pull_request` triggers.",
    )

    @field_validator("ci_schedule", mode="before")
    @classmethod
    def _ci_schedule_shape(cls, v: Any) -> str | bool:
        return _check_ci_schedule(v)

    @field_validator("ci_paths_ignore")
    @classmethod
    def _ci_paths_ignore_shape(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if any(not p.strip() or "\n" in p for p in v):
            raise ValueError(f"'ci-paths-ignore' takes path patterns, got {list(v)!r}")
        return v

    @field_validator("repo")
    @classmethod
    def _repo_shape(cls, v: str | None) -> str | None:
        return v if v is None else _check_repo(v)

    @field_validator("git_read")
    @classmethod
    def _git_read_shape(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_check_repo(r) for r in v)

    @model_validator(mode="after")
    def _git_read_same_owner(self) -> PackageTable:
        owner = (self.repo or "").split("/", 1)[0]
        foreign = [r for r in self.git_read if self.repo and r.split("/", 1)[0] != owner]
        if foreign:
            raise ValueError(f"git-read {foreign!r}: one app token covers one owner, '{owner}'")
        return self

    @model_validator(mode="after")
    def _fork_pull_requests_public(self) -> PackageTable:
        if self.fork_pull_requests and self.visibility != VISIBILITY_PUBLIC:
            raise ValueError("fork-pull-requests needs visibility = 'public'")
        return self

    @field_validator("compiler_inputs")
    @classmethod
    def _compiler_inputs(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        return _check_compiler_inputs(v)

    @field_validator("add_to_path")
    @classmethod
    def _add_to_path(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        return _check_install_dirs(v)

    @field_validator("set_env")
    @classmethod
    def _set_env(cls, v: dict[str, str]) -> dict[str, str]:
        return _check_set_env(v)

    @model_validator(mode="after")
    def _prefix_defaults_to_name(self) -> PackageTable:
        self.prefix = self.prefix or self.name
        return self


class DepTable(_Table):
    """`[[deps]]`: one upstream package whose artifact every applicable leg fetches."""

    repo: str | None = Field(
        default=None, description="`owner/name` of the upstream repo; absent for a package of this repo."
    )
    package: str | tuple[str, ...] = Field(
        description="The upstream's `[package].prefix`; a list declares one dep per package, sharing the other fields."
    )
    ref: str | None = Field(
        default=None,
        description="Branch, tag or 40-char SHA; required with `repo`. A `sync/` or `feature/` branch of the "
        "same name in the upstream overrides it. A package of this repo is built from the same commit.",
    )
    compiler_inputs: tuple[str, ...] | None = Field(
        default=None,
        alias="compiler-inputs",
        description="Leg fields holding the upstream's compilers; must match the upstream package's "
        "`compiler-inputs`, which apply when this is omitted. `[]` if the upstream is compiler-independent. "
        "A leg without one of these fields uses the upstream's field in the same sorted position.",
    )
    build_type_input: str = Field(
        default="build-type", alias="build-type-input", description="Leg field selecting the upstream's build type."
    )
    platform_input: str = Field(
        default="platform",
        alias="platform-input",
        description="Leg field selecting the upstream's platform; a leg without it uses `platform`.",
    )
    options: str = Field(
        default="",
        description="Build option of the upstream artifact to consume, one name per CMake preset. "
        "Options do not propagate: without this or `options-input` the plain build is used.",
    )
    options_input: str | None = Field(
        default=None, alias="options-input", description="Leg field to read the upstream's build option from."
    )
    python_version_input: str | None = Field(
        default=None,
        alias="python-version-input",
        description="Leg field to read the upstream's `python-version` from, for an upstream built per Python, "
        "e.g. a wheel with compiled extensions. Without it the upstream's leg without `python-version` is used.",
    )
    when: dict[str, tuple[str, ...]] | None = Field(
        default=None,
        description="Leg predicate: the dep applies only to legs where every field has one of the accepted "
        "values, compared as strings. A scalar is a one-element list. `execution` is the leg's lane "
        "(`runner` or `hpc-atos`). A scoped-out dep is absent from the leg's `cmake-prefix-path` and its deps hash.",
    )
    unless: dict[str, tuple[str, ...]] | None = Field(
        default=None,
        description="The negation of `when`, in the same form: the dep does not apply to legs where every field "
        "has one of the listed values.",
    )
    crates: tuple[str, ...] = Field(
        default=(),
        description="Rust crates of the upstream repo that the package's Cargo.toml depends on. Rust-bindings "
        "legs patch them to the commit the upstream's artifact was built from, and fail where Cargo.toml disagrees.",
    )
    allow_stale: bool | None = Field(
        default=None,
        strict=True,
        alias="allow-stale",
        description="In pull requests, use an artifact of the dep's commit built against older upstreams of "
        "its own instead of waiting for its rebuild. Defaults to `[package].allow-stale-deps`, see "
        ":doc:`/configuring/downstream`.",
    )
    release_ref: str | Literal[False] | None = Field(
        default=None,
        alias="release-ref",
        description="What a release build takes this dep at: a tag or 40-char SHA, fetched as source, or `false` "
        "when the leg's image or modules provide it. Required on every dep with `repo` once `[release]` is "
        "present; no `sync/` or `feature/` override applies. See :doc:`/configuring/releases`.",
    )

    @field_validator("repo")
    @classmethod
    def _repo_shape(cls, v: str | None) -> str | None:
        return v if v is None else _check_repo(v)

    @field_validator("compiler_inputs")
    @classmethod
    def _compiler_inputs(cls, v: tuple[str, ...] | None) -> tuple[str, ...] | None:
        return v if v is None else _check_compiler_inputs(v)

    @field_validator("ref")
    @classmethod
    def _ref_nonempty(cls, v: str | None) -> str | None:
        if v is None:
            return v
        s = v.strip()
        if not s:
            raise ValueError('must be a branch, tag or 40-char SHA, e.g. "main"')
        return s

    @field_validator("release_ref", mode="before")
    @classmethod
    def _release_ref_shape(cls, v: Any) -> Any:
        if v is None or v is False:
            return v
        if isinstance(v, str) and v.strip() and not any(c.isspace() for c in v.strip()):
            return v.strip()
        raise ValueError(f'must be a tag or 40-char SHA, e.g. "3.16.0", or false; got {v!r}')

    @model_validator(mode="after")
    def _ref_goes_with_repo(self) -> DepTable:
        if self.repo is not None and self.ref is None:
            raise ValueError("needs a 'ref' with its 'repo'")
        if self.repo is None and self.ref is not None:
            raise ValueError("'ref' without 'repo': a package of this repo is built from the same commit")
        if self.repo is None and self.release_ref is not None:
            raise ValueError("'release-ref' without 'repo': a package of this repo is built from the same commit")
        return self

    @property
    def packages(self) -> tuple[str, ...]:
        return (self.package,) if isinstance(self.package, str) else self.package

    @field_validator("options", mode="before")
    @classmethod
    def _option_scalar(cls, v: Any) -> Any:
        if isinstance(v, (list, tuple)):
            raise ValueError(f"must be a scalar config name, not a list ({v!r}); name the combination (e.g. 'a-b')")
        if isinstance(v, str) and v and not _OPTION_TOKEN_RE.fullmatch(v):
            raise ValueError(f"invalid build option {v!r}: only [A-Za-z0-9_-] allowed")
        return v

    @field_validator("package", mode="before")
    @classmethod
    def _package_shape(cls, v: Any) -> Any:
        if isinstance(v, str):
            if not v:
                raise ValueError("must not be empty")
            return v
        if not isinstance(v, (list, tuple)) or not v or not all(isinstance(x, str) and x for x in v):
            raise ValueError(f"must be a package prefix or a non-empty list of them, got {v!r}")
        if len(set(v)) != len(v):
            raise ValueError(f"lists a package twice: {list(v)}")
        return tuple(v)

    @field_validator("when", "unless", mode="before")
    @classmethod
    def _predicate_shape(cls, v: Any, info: ValidationInfo) -> Any:
        if v is None:
            return v
        name = info.field_name
        if not isinstance(v, dict) or not v:
            raise ValueError(
                f'must be a non-empty table of matrix field to accepted value(s), e.g. {{ options = ["extended"] }}; '
                f"got {v!r}"
            )
        out: dict[str, tuple[str, ...]] = {}
        for key, accepted in v.items():
            values = accepted if isinstance(accepted, (list, tuple)) else [accepted]
            if not values:
                raise ValueError(f"{name}.{key} must list at least one accepted value")
            if any(isinstance(x, (dict, list, tuple)) for x in values):
                raise ValueError(f"{name}.{key} values must be scalars, got {accepted!r}")
            if key == "execution" and (bad := sorted({str(x) for x in values} - _LANES)):
                raise ValueError(f"{name}.execution names no lane: {bad}; lanes are {sorted(_LANES)}")
            out[str(key)] = tuple(str(x) for x in values)
        return out


class PackageEntry(_Table):
    """`[packages.<prefix>]`: a further package of this repo, published under `<prefix>`."""

    compiler_inputs: tuple[str, ...] = Field(
        alias="compiler-inputs", description="As `[package].compiler-inputs`, for this package."
    )
    deps: tuple[DepTable, ...] = Field(default=(), description="As `[[deps]]`, for this package.")
    add_to_path: tuple[str, ...] = Field(
        default=(), alias="add-to-path", description="As `[package].add-to-path`, for this package."
    )
    set_env: dict[str, str] = Field(
        default_factory=dict, alias="set-env", description="As `[package].set-env`, for this package."
    )
    allow_stale_deps: bool | None = Field(
        default=None,
        strict=True,
        alias="allow-stale-deps",
        description="As `[package].allow-stale-deps`, for this package, and equal to it.",
    )

    @field_validator("compiler_inputs")
    @classmethod
    def _compiler_inputs(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        return _check_compiler_inputs(v)

    @field_validator("add_to_path")
    @classmethod
    def _add_to_path(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        return _check_install_dirs(v)

    @field_validator("set_env")
    @classmethod
    def _set_env(cls, v: dict[str, str]) -> dict[str, str]:
        return _check_set_env(v)


class TriggerDownstreamTable(_Table):
    """`[[trigger-downstream]]`: a consumer repo this one fans out to after a completed CI run."""

    repo: str = Field(description="`owner/name` of the consumer repo.")
    ref: str = Field(description="Ref of the consumer to build.")

    @model_validator(mode="before")
    @classmethod
    def _exact_keys(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            raise ValueError(f"must be a table (got {type(data).__name__})")
        if set(data.keys()) != {"repo", "ref"}:
            raise ValueError(f"must define exactly 'repo' and 'ref' (got {sorted(data.keys())})")
        return data

    @field_validator("ref")
    @classmethod
    def _ref_nonempty(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("'ref' must be a non-empty string")
        return s


class MatrixKindTable(_Table):
    """`[matrix.<kind>]`: one job kind and its legs.

    A leg (`[[matrix.<kind>.include]]`) is free-form: every field is available to
    its recipe, the Jinja template it names in `job-script`. `platform` is required and names the
    binary-compatibility class; `build-type`, `python-version`, `options` and the
    `compiler-inputs` fields enter the artifact name; `runs-on` and `container`
    only schedule the job.
    """

    triggers: tuple[str, ...] = Field(
        default=(),
        description="Events that run this kind in `cross-repo-trigger.yml`: `upstream-change`, `rebuild-request`. "
        "Empty keeps the kind out of it.",
    )
    needs: tuple[str, ...] = Field(
        default=(),
        description="Kinds that must finish first: `<kind>` locally, `<package-name>/<kind>` across repos. "
        "Without cross-repo entries, a kind with `triggers` gets them from `[[deps]]`: per producer that triggers "
        "this repo, its triggered kind publishing the dep in the same lane.",
    )
    reuse_matrix: str | None = Field(
        default=None,
        alias="reuse-matrix",
        description="Share the legs of another kind of this manifest instead of `include`; no chaining.",
    )
    include: tuple[dict[str, Any], ...] = Field(default=(), description="The legs.")
    defaults: dict[str, Any] = Field(
        default_factory=dict,
        description="Fields every leg gets unless it sets them. Under `reuse-matrix` they go beneath the reused "
        "kind's own.",
    )
    execution: Execution = Field(
        default=EXECUTION_RUNNER,
        description="`runner` (a GitHub Actions job) or `hpc-atos` (a SLURM job on Atos).",
    )
    publishes: bool = Field(
        strict=True,
        default=True,
        description="Upload the install tree as an artifact; `false` for test kinds.",
    )
    artifact_prefix: str | None = Field(
        default=None,
        alias="artifact-prefix",
        description="Publish under this prefix instead of `[package].prefix`, for a secondary artifact.",
    )
    packages: tuple[str, ...] | None = Field(
        default=None,
        description="The packages this kind publishes: `[package].prefix` or keys of `[packages]`. By default "
        "`[package]`, or every `[packages]` entry when `[package]` is `meta`. With `publishes = false`, the "
        "packages it builds and tests against their deps without publishing them.",
    )
    container_credentials: StrictBool | str = Field(
        default=False,
        alias="container-credentials",
        description="Pull the leg's `container` with registry credentials: `true` for the "
        '`ECCR_PULL_ROBOT_NAME`/`_TOKEN` secrets, or the prefix of another pair, e.g. `"ECCR_PULL_ATOS_CITESTER"` '
        "for `ECCR_PULL_ATOS_CITESTER_NAME`/`_TOKEN`.",
    )
    ci: bool = Field(
        strict=True,
        default=True,
        description="A job of the generated `ci.yml`; `false` for a kind only another workflow runs, e.g. publishing.",
    )

    @model_validator(mode="before")
    @classmethod
    def _no_unknown_keys(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            raise ValueError(f"must be a table (got {type(data).__name__})")
        allowed = {f.alias or name for name, f in cls.model_fields.items()}
        unknown = set(data.keys()) - allowed
        if unknown:
            raise ValueError(f"has unknown key(s) {sorted(unknown)}; allowed: {sorted(allowed)}")
        return data

    @field_validator("triggers")
    @classmethod
    def _triggers_valid(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        bad = [t for t in v if t not in _VALID_TRIGGERS]
        if bad:
            raise ValueError(f"triggers entries must be drawn from {sorted(_VALID_TRIGGERS)}; got unknown: {bad}")
        if len(set(v)) != len(v):
            raise ValueError(f"triggers must not contain duplicates: {list(v)}")
        return v

    @field_validator("artifact_prefix")
    @classmethod
    def _artifact_prefix_shape(cls, v: str | None) -> str | None:
        if v is None:
            return v
        stripped = v.strip()
        if not stripped:
            raise ValueError("artifact-prefix must be a non-empty string (or omitted to inherit [package].prefix)")
        if not _ARTIFACT_PREFIX_RE.fullmatch(stripped):
            raise ValueError(
                f"artifact-prefix must match {_ARTIFACT_PREFIX_RE.pattern!r} "
                f"(letters, digits, hyphen, underscore); got {v!r}"
            )
        return stripped

    @field_validator("container_credentials")
    @classmethod
    def _credentials_prefix(cls, v: bool | str) -> bool | str:
        if isinstance(v, str) and not re.fullmatch(r"[A-Z][A-Z0-9_]*", v):
            raise ValueError(
                f"container-credentials must be true, false or a secret prefix like ECCR_PULL_ROBOT; got {v!r}"
            )
        return v


class GeneratedTable(_Table):
    """`[generated]`: how the generated workflows are written."""

    header: str = Field(
        default="", description="Comment lines written above the generated-file banner, e.g. a licence header."
    )

    @field_validator("header")
    @classmethod
    def _comment_lines_only(cls, v: str) -> str:
        for line in v.splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                raise ValueError(
                    f"header lines must be YAML comments starting with '#'; got {line!r}. "
                    "Anything else would land above the workflow document and corrupt it."
                )
        return v


class DownstreamTable(_Table):
    """`[downstream]`: this repo's own fan-out to its consumers."""

    exclude: tuple[str, ...] = Field(
        default=(),
        description="Consumer packages this repo's fan-out skips, together with every consumer in it that "
        "depends on them.",
    )
    run_default: Literal["require-decision", "all"] | StrictInt = Field(
        default="require-decision",
        alias="run-default",
        description='What a pull request without a downstream-CI label runs: `"require-decision"` runs nothing '
        "and blocks the merge until it carries one, "
        '`"all"` or a level from 1 runs as if it carried `run-downstream-ci:all` or `run-downstream-ci:<n>`. '
        "A label, also `downstream-ci-not-needed`, still decides instead.",
    )

    @field_validator("run_default")
    @classmethod
    def _run_default_level(cls, v: str | int) -> str | int:
        if isinstance(v, int) and v < 1:
            raise ValueError(f'run-default must be "require-decision", "all" or a level from 1, got {v!r}')
        return v

    @property
    def default_level(self) -> str:
        """The level an undecided pull request runs at, `all` or digits; empty to require a decision."""
        return "" if self.run_default == "require-decision" else str(self.run_default)


class ReleaseTable(_Table):
    """`[release]`: how this repo's releases are named and described. Experimental (CD v3)."""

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


class ManifestFile(_Table):
    """The whole of `.ci/manifest.toml`."""

    package: PackageTable
    deps: tuple[DepTable, ...] = ()
    packages: dict[str, PackageEntry] = Field(default_factory=dict)
    trigger_downstream: tuple[TriggerDownstreamTable, ...] = Field(default=(), alias="trigger-downstream")
    downstream: DownstreamTable | None = None
    generated: GeneratedTable | None = None
    matrix: dict[str, MatrixKindTable] = Field(default_factory=dict)
    release: ReleaseTable | None = None

    def published_by(self, kind: str) -> tuple[str, ...]:
        """The prefixes `kind` publishes; empty for a kind that publishes nothing."""
        body = self.matrix[kind]
        if not body.publishes:
            return ()
        if body.packages is not None:
            return body.packages
        if body.artifact_prefix is not None:
            return (body.artifact_prefix,)
        return tuple(self.packages) if self.package.meta else (self.package.prefix,)

    def built_by(self, kind: str) -> tuple[str, ...]:
        """The prefixes `kind` builds: what it publishes, or its `packages` when it publishes nothing."""
        body = self.matrix[kind]
        if not body.publishes and body.packages is not None:
            return body.packages
        return self.published_by(kind)

    def deps_of(self, prefix: str) -> tuple[DepTable, ...]:
        """A package's own `deps`; `[[deps]]` for `[package]` and an `artifact-prefix`."""
        entry = self.packages.get(prefix)
        return self.deps if entry is None else entry.deps

    @model_validator(mode="after")
    def _packages_consistent(self) -> ManifestFile:
        own = self.package.prefix
        for key in self.packages:
            if not _ARTIFACT_PREFIX_RE.fullmatch(key):
                raise ValueError(f"[packages.{key}] is not a valid prefix ({_ARTIFACT_PREFIX_RE.pattern})")
            if key == own:
                raise ValueError(f"[packages.{key}] repeats [package].prefix")
        publishable = set(self.packages) | ({own} if not self.package.meta else set())
        for where, deps in [("[[deps]]", self.deps), *((f"[packages.{k}]", e.deps) for k, e in self.packages.items())]:
            for d in deps:
                if d.repo is not None:
                    continue
                unknown = [p for p in d.packages if p not in publishable]
                if unknown:
                    raise ValueError(
                        f"{where} names {unknown} of this repo, which declares no such package; "
                        f"its packages are {sorted(publishable)}"
                    )
        self._no_sibling_cycle()
        for kind, body in self.matrix.items():
            if body.packages is not None and body.artifact_prefix is not None:
                raise ValueError(f"[matrix.{kind}] sets both packages and artifact-prefix; use packages")
            if body.packages is not None:
                if not body.packages or len(set(body.packages)) != len(body.packages):
                    raise ValueError(f"[matrix.{kind}].packages must list distinct packages, got {list(body.packages)}")
                unknown = [p for p in body.packages if p not in publishable]
                if unknown:
                    raise ValueError(
                        f"[matrix.{kind}].packages names {unknown}; this repo publishes {sorted(publishable)}"
                    )
            if self.package.meta and body.publishes and not self.published_by(kind):
                raise ValueError(
                    f"[matrix.{kind}] would publish the meta package {own!r}, which has no artifact; "
                    "list its [packages] or set publishes = false"
                )
        return self

    def legs(self, kind: str) -> tuple[dict[str, Any], ...]:
        """The legs of `kind`, over its `defaults`, after `reuse-matrix`."""
        blocks = {
            k: {"reuse-matrix": b.reuse_matrix, "include": b.include, "defaults": b.defaults}
            for k, b in self.matrix.items()
        }
        body = self.matrix[kind]
        return resolve_reuse_matrix(kind, body.include, body.reuse_matrix, blocks)

    def compiler_inputs_of(self, prefix: str) -> tuple[str, ...]:
        entry = self.packages.get(prefix)
        return self.package.compiler_inputs if entry is None else entry.compiler_inputs

    @model_validator(mode="after")
    def _unique_artifact_identities(self) -> ManifestFile:
        for kind in self.matrix:
            try:
                legs = self.legs(kind)
            except ManifestSchemaError as exc:
                raise ValueError(str(exc)) from exc
            for prefix in self.published_by(kind):
                _check_leg_identities(kind, legs, self.compiler_inputs_of(prefix))
        return self

    def _no_sibling_cycle(self) -> None:
        edges = {k: [p for d in e.deps if d.repo is None for p in d.packages] for k, e in self.packages.items()}
        edges[self.package.prefix] = [p for d in self.deps if d.repo is None for p in d.packages]
        state: dict[str, int] = {}

        def walk(node: str, path: list[str]) -> None:
            if state.get(node) == 2:
                return
            if state.get(node) == 1:
                raise ValueError(f"packages of this repo depend on each other in a cycle: {' -> '.join(path)}")
            state[node] = 1
            for nxt in edges.get(node, []):
                walk(nxt, [*path, nxt])
            state[node] = 2

        for node in edges:
            walk(node, [node])

    @model_validator(mode="after")
    def _allow_stale_deps_agree(self) -> ManifestFile:
        tables = {
            "[package]": self.package.allow_stale_deps if "allow_stale_deps" in self.package.model_fields_set else None
        }
        tables |= {f"[packages.{k}]": e.allow_stale_deps for k, e in self.packages.items()}
        if all(v is None for v in tables.values()):
            return self
        missing = [t for t, v in tables.items() if v is None]
        if missing:
            raise ValueError(f"allow-stale-deps is set in some tables only; set it in {', '.join(missing)} too")
        if len(set(tables.values())) > 1:
            raise ValueError(f"allow-stale-deps differs between {', '.join(tables)}; one value for all")
        return self

    @model_validator(mode="after")
    def _release_rules(self) -> ManifestFile:
        """The dependency rule of :doc:`/configuring/releases`: a release leg gets exactly the `[[deps]]`
        whose `release-ref` is a string, so every one of them must say which it is."""
        if self.release is not None and self.release.package_name is None:
            if not _RELEASE_PACKAGE_NAME_RE.fullmatch(self.package.name):
                raise ValueError(
                    f"[package].name {self.package.name!r} cannot name a release package "
                    f"({_RELEASE_PACKAGE_NAME_RE.pattern}): set [release] package-name"
                )
            self.release.package_name = self.package.name
        nested = [f"[packages.{k}]" for k, e in self.packages.items() if any(d.release_ref is not None for d in e.deps)]
        if nested:
            raise ValueError(f"{nested[0]} sets release-ref on a dep; it belongs on the top-level [[deps]] only")
        release_kinds = [k for k in self.matrix if is_release_kind(k)]
        if self.release is None:
            if any(d.release_ref is not None for d in self.deps):
                raise ValueError("[[deps]] sets release-ref but the manifest has no [release] table")
            if release_kinds:
                raise ValueError(
                    f"[matrix.{release_kinds[0]}] is a release kind but the manifest has no [release] table"
                )
            return self
        for i, d in enumerate(self.deps):
            if d.repo is not None and d.release_ref is None:
                raise ValueError(
                    f"[[deps]][{i}] ({d.repo}) needs release-ref: a tag or 40-char SHA to build releases "
                    "against, or false when the image or modules provide it"
                )
        for kind in release_kinds:
            body = self.matrix[kind]
            if body.publishes:
                raise ValueError(f"[matrix.{kind}] is a release kind: set publishes = false")
            if body.triggers:
                raise ValueError(f"[matrix.{kind}] is a release kind: it takes no triggers")
            if body.packages is None:
                raise ValueError(f"[matrix.{kind}] is a release kind: list the packages it builds in packages")
            for prefix in self.built_by(kind):
                if prefix in self.packages and self.packages[prefix].deps:
                    raise ValueError(
                        f"[matrix.{kind}] builds [packages.{prefix}], which declares deps; a release package "
                        "takes its deps from the top-level [[deps]] release-ref only"
                    )
        return self

    @model_validator(mode="after")
    def _no_duplicate_triggers(self) -> ManifestFile:
        seen: set[str] = set()
        for t in self.trigger_downstream:
            if t.repo in seen:
                raise ValueError(f"duplicate [[trigger-downstream]] for {t.repo!r}")
            seen.add(t.repo)
        return self


# Leg fields make_artifact_name reads (plus [package].compiler-inputs).
_FIXED_NAME_FIELDS: Final = ("build-type", "platform", "python-version", "options")


def _artifact_identity(leg: Mapping[str, Any], compiler_inputs: Sequence[str]) -> tuple[str, ...]:
    """The leg fields the artifact name depends on, with resolve_deps' defaults."""
    parts = [str(leg.get(f, "Release" if f == "build-type" else "")).strip() for f in _FIXED_NAME_FIELDS]
    parts.extend(str(leg.get(f, "")).strip() for f in sorted(compiler_inputs))
    return tuple(parts)


def _check_leg_identities(kind: str, legs: Sequence[Mapping[str, Any]], compiler_inputs: Sequence[str]) -> None:
    seen: dict[tuple[str, ...], Mapping[str, Any]] = {}
    for leg in legs:
        identity = _artifact_identity(leg, compiler_inputs)
        twin = seen.get(identity)
        if twin is not None:
            shared = dict(zip((*_FIXED_NAME_FIELDS, *sorted(compiler_inputs)), identity))
            differ = sorted(k for k in set(leg) | set(twin) if str(leg.get(k)) != str(twin.get(k)))
            raise ValueError(
                f"[matrix.{kind}] has two legs with the same artifact identity "
                f"{shared} — they differ only in {differ or 'nothing'}, which is not part of "
                f"the artifact name, so they would publish different builds under one name. "
                f"The name is built from platform + "
                f"{sorted(compiler_inputs) or '(no compiler fields)'} + build-type + "
                f"python-version + options; give them distinct values there. For a different "
                f"module set or compiler that means a distinct `platform` slug (e.g. "
                f"'hpc-atos-gnu-r2'), which is also what invalidates the cache. Or drop one."
            )
        seen[identity] = leg


def validate(data: Mapping[str, Any]) -> ManifestFile:
    """Validate a loaded manifest; the first violation raises in TOML notation (`[matrix.build].publishes ...`)."""
    try:
        return ManifestFile.model_validate(data)
    except ValidationError as exc:
        raise ManifestSchemaError(_format_validation_error(exc)) from exc


def _format_validation_error(exc: ValidationError) -> str:
    err = exc.errors()[0]
    # pydantic prefixes errors raised from our validators.
    msg = err["msg"].removeprefix("Value error, ")
    prefix = _format_loc(tuple(err["loc"]))
    sep = " " if prefix and not prefix.endswith(" ") else ""
    return f"{prefix}{sep}{msg}".rstrip()


#: `array`: `[[deps]][2]`; `subtable` absorbs the next element: `[matrix.build]`.
_LOC_HEADS: Final = {
    "trigger-downstream": "array",
    "deps": "array",
    "matrix": "subtable",
    "packages": "subtable",
    "package": "table",
    "generated": "table",
    "downstream": "table",
    "release": "table",
}


def _format_loc(loc: tuple[str | int, ...]) -> str:
    """E.g. ("deps", 2, "package") -> "[[deps]][2].package"."""
    if not loc:
        return ""
    head, rest = str(loc[0]), loc[1:]
    shape = _LOC_HEADS.get(head)
    if shape is None:
        return ".".join(str(p) for p in loc)
    if shape == "array":
        prefix = f"[[{head}]]"
        if rest and isinstance(rest[0], int):
            prefix, rest = f"{prefix}[{rest[0]}]", rest[1:]
    elif shape == "subtable" and rest:
        prefix, rest = f"[{head}.{rest[0]}]", rest[1:]
    else:
        prefix = f"[{head}]"
    if rest:
        prefix += "." + ".".join(str(p) for p in rest)
    return prefix
