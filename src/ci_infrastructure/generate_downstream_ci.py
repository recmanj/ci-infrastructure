#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Validate the cross-repo trigger / needs graph of .ci/manifest.toml and emit its workflows, per lane.

  - cross-repo-trigger{-hpc}.yml: per-kind jobs, entered via `workflow_call`
    from an upstream orchestrator or via `workflow_dispatch` (`rebuild-request`).
  - trigger-downstream{-hpc}.yml (repos with consumers only): on a completed
    CI run, fan out one job per transitive consumer and post a `downstream/<lane>` status.
  - ci-fork.yml (with `fork-pull-requests` only): runs ci.yml for an approved fork pull request.
  - pr-label-downstream-ci.yml: the run-downstream-ci decision on the lanes' required
    `downstream/<lane>` statuses; a lane without consumers is success at once.
  - pr-label-hpc-ci.yml (with HPC legs only): on run-hpc-ci, re-runs a finished CI's skipped HPC legs;
    sets ci-result/hpc-atos for hpc-ci-not-needed.
  - pr-sync-branch.yml: lists a sync branch's pull requests in each of them.

Sibling manifests are fetched over the GitHub GraphQL API (GH_TOKEN, or gh's own auth).
--check compares parsed documents, so hand-added comments never count as drift.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
import tomllib
from collections import defaultdict, deque
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final, Literal, TypeAlias, TypeVar

import click
import yaml

from ._errors import CIError
from ._github_api import (
    EXECUTION_HPC_ATOS,
    EXECUTION_RUNNER,
    Execution,
    ManifestSchemaError,
    fetch_manifests_layer,
    lane_suffix,
    select_token,
)
from .hpc import jobscript
from .manifest import (
    CI_YML_GENERATED,
    TRIGGER_REBUILD_REQUEST,
    TRIGGER_UPSTREAM_CHANGE,
    VISIBILITY_PRIVATE,
    VISIBILITY_PUBLIC,
    DepTable,
    ManifestFile,
    Visibility,
    is_release_kind,
)
from .manifest import validate as validate_manifest
from .sync_branch import SYNC_BRANCH_PREFIXES

GENERATED_HEADER: Final = (
    "# GENERATED FILE - DO NOT EDIT.\n"
    "# Regenerate via the ci-infrastructure-generate CLI.\n"
    "# Source of truth: each repo's .ci/manifest.toml.\n"
)

FORK_CI_WORKFLOW: Final = "ci-fork.yml"
LABEL_GATE_WORKFLOW: Final = "pr-label-downstream-ci.yml"
HPC_LABEL_WORKFLOW: Final = "pr-label-hpc-ci.yml"
SYNC_BRANCH_WORKFLOW: Final = "pr-sync-branch.yml"
RETRY_NIGHTLY_WORKFLOW: Final = "retry-nightly.yml"
# Every file _render_one_repo may write or delete; the regenerate bot touches no other.
GENERATED_WORKFLOWS: Final = (
    FORK_CI_WORKFLOW,
    "cross-repo-trigger.yml",
    "cross-repo-trigger-hpc-atos.yml",
    "trigger-downstream.yml",
    "trigger-downstream-hpc-atos.yml",
    LABEL_GATE_WORKFLOW,
    HPC_LABEL_WORKFLOW,
    SYNC_BRANCH_WORKFLOW,
    RETRY_NIGHTLY_WORKFLOW,
    "ci.yml",
)
# Re-runs of a failed scheduled CI run, beyond its first attempt.
NIGHTLY_RETRIES: Final = 2
FORK_CI_NAME: Final = "CI (fork)"
FORK_CI_RUN_NAME: Final = (
    "CI (fork) #${{ github.event.pull_request.number }} @ ${{ github.event.pull_request.head.sha }}"
)


def _normalise_header(header: str) -> str:
    stripped = header.strip("\n")
    return f"{stripped}\n\n" if stripped else ""


# 1-CPU, unprivileged, cheap: only for jobs that talk to APIs and shuffle YAML.
SLIM_RUNNER: Final = "ubuntu-slim"
# Free for public repositories, with 4 CPUs: replaces SLIM_RUNNER there.
PUBLIC_RUNNER: Final = "ubuntu-latest"
# For short jobs that run the ci_infrastructure package, in private repos too: a pod's start-up
# would dominate them, and the package's venv comes from the Actions cache.
PACKAGE_RUNNER: Final = "ubuntu-latest"


Step: TypeAlias = dict[str, Any]
NodeT = TypeVar("NodeT")


class _BlockScalar(str):
    """Dumped as a `|` block scalar."""


class _WorkflowDumper(yaml.SafeDumper):
    """YAML 1.2 booleans, so `on:` is not quoted; sequences indented under their key."""

    def increase_indent(self, flow: bool = False, indentless: bool = False) -> None:
        super().increase_indent(flow, False)


class _WorkflowLoader(yaml.SafeLoader):
    """YAML 1.2 booleans, so `on:` does not load as True."""


def _use_yaml12_bools(cls: type[yaml.SafeDumper] | type[yaml.SafeLoader]) -> None:
    cls.yaml_implicit_resolvers = {
        k: [(tag, regexp) for tag, regexp in v if tag != "tag:yaml.org,2002:bool"]
        for k, v in cls.yaml_implicit_resolvers.items()
    }
    # Both codes: whether this call is typed depends on the unpinned types-PyYAML.
    cls.add_implicit_resolver(  # type: ignore[no-untyped-call, unused-ignore]
        "tag:yaml.org,2002:bool",
        re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
        list("tTfF"),
    )


_use_yaml12_bools(_WorkflowDumper)
_use_yaml12_bools(_WorkflowLoader)


def _parse_workflow(text: str) -> Any:
    return yaml.load(text, Loader=_WorkflowLoader)


def _block_scalar_representer(dumper: _WorkflowDumper, data: _BlockScalar) -> yaml.ScalarNode:
    return dumper.represent_scalar("tag:yaml.org,2002:str", str(data), style="|")


_WorkflowDumper.add_representer(_BlockScalar, _block_scalar_representer)
_FLOW_LIST_WIDTH: Final = 80


def _list_representer(dumper: _WorkflowDumper, data: list[Any]) -> yaml.SequenceNode:
    """Short lists of plain words on one line, e.g. `needs: [ci-approval, resolve]`."""
    flow = (
        bool(data)
        and all(isinstance(x, str) and re.fullmatch(r"[\w.*/-]+", x) for x in data)
        and len(", ".join(data)) <= _FLOW_LIST_WIDTH
    )
    return dumper.represent_sequence("tag:yaml.org,2002:seq", data, flow_style=flow)


def _none_representer(dumper: _WorkflowDumper, _: None) -> yaml.ScalarNode:
    return dumper.represent_scalar("tag:yaml.org,2002:null", "")


def _str_representer(dumper: _WorkflowDumper, data: str) -> yaml.ScalarNode:
    """Quoted when it holds a `*`, such as a cron string or a glob."""
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style='"' if "*" in data else None)


_WorkflowDumper.add_representer(list, _list_representer)
_WorkflowDumper.add_representer(str, _str_representer)
_WorkflowDumper.add_representer(type(None), _none_representer)


def _space_out(text: str) -> str:
    """A blank line before each top-level key and each job."""
    out: list[str] = []
    in_jobs = False
    for line in text.splitlines(keepends=True):
        top = re.match(r"[A-Za-z_]", line) is not None
        if top:
            in_jobs = line.startswith("jobs:")
        if out and out[-1] != "jobs:\n" and (top or (in_jobs and re.match(r"  [\w-]+:$", line))):
            out.append("\n")
        out.append(line)
    return "".join(out)


def _dump_workflow(doc: Mapping[str, Any]) -> str:
    out: str = yaml.dump(
        dict(doc),
        Dumper=_WorkflowDumper,
        sort_keys=False,
        default_flow_style=False,
        width=10**9,
        allow_unicode=True,
    )
    return _space_out(out)


def _render_doc(m: Manifest, doc: Mapping[str, Any]) -> str:
    if m.visibility == VISIBILITY_PUBLIC:
        for job in doc.get("jobs", {}).values():
            if job.get("runs-on") == SLIM_RUNNER:
                job["runs-on"] = PUBLIC_RUNNER
    return m.generated_header + GENERATED_HEADER + _dump_workflow(doc)


def _lane_label(lane: Execution) -> str:
    return "runner" if lane == EXECUTION_RUNNER else "HPC"


def _status_context(lane: Execution) -> str:
    """Per lane, so each can be a separate required check."""
    return f"downstream/{lane}"


class SchemaError(Exception):
    """A manifest violates the schema or a cross-repo invariant."""


@dataclass(frozen=True)
class MatrixKind:
    name: str
    triggers: frozenset[str]
    needs: Sequence[str]
    reuse_matrix: str | None
    legs: Sequence[dict[str, Any]]  # after reuse-matrix resolution
    execution: Execution
    publishes: bool
    container_credentials: bool | str
    artifact_prefix: str | None = None
    # The prefixes this kind publishes; empty when it publishes nothing.
    packages: tuple[str, ...] = ()
    # What it builds: `packages`, or what it tests without publishing.
    builds: tuple[str, ...] = ()
    in_ci: bool = True


@dataclass(frozen=True)
class TriggerDownstream:
    repo: str
    ref: str


@dataclass(frozen=True)
class DepRef:
    repo: str
    package: str
    when: Mapping[str, tuple[str, ...]] | None = None
    unless: Mapping[str, tuple[str, ...]] | None = None

    def excluded_from(self, lane: Execution) -> bool:
        """Only `execution` is known before a run; anything else might still match."""
        if self.when is not None and "execution" in self.when and lane not in self.when["execution"]:
            return True
        return self.unless is not None and set(self.unless) == {"execution"} and lane in self.unless["execution"]


@dataclass(frozen=True)
class PackageRef:
    compiler_inputs: tuple[str, ...]
    # Deps in other repos; a dep on a package of this repo is in `siblings`.
    deps: tuple[DepRef, ...]
    siblings: tuple[str, ...] = ()
    meta: bool = False


@dataclass
class Manifest:
    path: Path
    repo_root: Path
    package_name: str
    repo: str
    prefix: str = ""
    compiler_inputs: tuple[str, ...] = ()
    visibility: Visibility = VISIBILITY_PRIVATE
    submodules: str | None = None
    git_read: tuple[str, ...] = ()
    fork_pull_requests: bool = False
    ci_yml: str = "generated"
    ci_schedule: str | bool = "from-dependencies+15"
    ci_pre_commit: bool = True
    full_history: bool = False
    ci_paths_ignore: tuple[str, ...] = ()
    deps: list[DepRef] = field(default_factory=list)
    triggers: list[TriggerDownstream] = field(default_factory=list)
    matrices: dict[str, MatrixKind] = field(default_factory=dict)
    downstream_exclude: tuple[str, ...] = ()
    downstream_default: str = ""
    generated_header: str = ""
    packages: dict[str, PackageRef] = field(default_factory=dict)


def parse_manifest(path: Path) -> Manifest:
    with path.open("rb") as fh:
        raw_dict = tomllib.load(fh)
    return _build_manifest(path, raw_dict)


def parse_manifest_text(text: str, path: Path) -> Manifest:
    """`path` is used only in error messages."""
    return _build_manifest(path, tomllib.loads(text))


def _build_manifest(path: Path, raw_dict: dict[str, Any]) -> Manifest:
    try:
        raw = validate_manifest(raw_dict)
    except ManifestSchemaError as exc:
        raise SchemaError(f"{path}: {exc}") from exc
    if raw.package.repo is None:
        raise SchemaError(f"{path}: [package].repo is required")

    matrices = _resolve_matrices(path, raw)

    def refs(deps: Sequence[DepTable]) -> PackageRef:
        return PackageRef(
            compiler_inputs=(),
            deps=tuple(
                DepRef(repo=d.repo, package=p, when=d.when, unless=d.unless)
                for d in deps
                if d.repo is not None
                for p in d.packages
            ),
            siblings=tuple(p for d in deps if d.repo is None for p in d.packages),
        )

    packages = {
        raw.package.prefix: replace(refs(raw.deps), compiler_inputs=raw.package.compiler_inputs, meta=raw.package.meta)
    }
    for prefix, entry in raw.packages.items():
        packages[prefix] = replace(refs(entry.deps), compiler_inputs=entry.compiler_inputs)
    for mk in matrices.values():
        for prefix in mk.packages:
            packages.setdefault(prefix, replace(packages[raw.package.prefix], meta=False))

    return Manifest(
        path=path,
        repo_root=path.parents[1],
        package_name=raw.package.name,
        repo=raw.package.repo,
        prefix=raw.package.prefix,
        compiler_inputs=raw.package.compiler_inputs,
        visibility=raw.package.visibility,
        submodules=raw.package.submodules,
        git_read=raw.package.git_read,
        fork_pull_requests=raw.package.fork_pull_requests,
        ci_yml=raw.package.ci_yml,
        ci_schedule=raw.package.ci_schedule,
        ci_pre_commit=raw.package.ci_pre_commit,
        full_history=raw.package.full_history,
        ci_paths_ignore=raw.package.ci_paths_ignore,
        deps=_distinct([d for info in packages.values() for d in info.deps]),
        triggers=[TriggerDownstream(repo=t.repo, ref=t.ref) for t in raw.trigger_downstream],
        matrices=matrices,
        downstream_exclude=raw.downstream.exclude if raw.downstream else (),
        downstream_default=raw.downstream.default_level if raw.downstream else "",
        generated_header=_normalise_header(raw.generated.header if raw.generated else ""),
        packages=packages,
    )


def _resolve_matrices(path: Path, raw: ManifestFile) -> dict[str, MatrixKind]:
    raw_matrix = raw.matrix
    resolved: dict[str, MatrixKind] = {}
    for kind, body in raw_matrix.items():
        legs = raw.legs(kind)

        scripted = [bool(leg.get("job-script")) for leg in legs]
        if any(scripted) and not all(scripted):
            raise SchemaError(
                f"{path}: [matrix.{kind}] gives some legs a `job-script` and not others; "
                f"set it in [matrix.{kind}.defaults] or on every leg"
            )
        if body.triggers and not all(scripted):
            raise SchemaError(
                f"{path}: [matrix.{kind}] declares triggers = {sorted(body.triggers)!r} but a leg has no "
                f"`job-script`; there is no recipe to run. Set it in [matrix.{kind}.defaults] or on the leg"
            )
        published = raw.published_by(kind)

        resolved[kind] = MatrixKind(
            name=kind,
            triggers=frozenset(body.triggers),
            needs=tuple(body.needs),
            reuse_matrix=body.reuse_matrix,
            legs=legs,
            execution=body.execution,
            publishes=body.publishes,
            container_credentials=body.container_credentials,
            artifact_prefix=body.artifact_prefix,
            packages=published,
            builds=raw.built_by(kind),
            # A release kind is the release workflow's, whatever `ci` says.
            in_ci=body.ci and not is_release_kind(kind),
        )
    return resolved


@dataclass(frozen=True)
class JobRef:
    package: str
    kind: str


def _split_need(raw: str) -> tuple[str | None, str]:
    if "/" in raw:
        pkg, _, kind = raw.partition("/")
        return pkg, kind
    return None, raw


def _index_unique(manifests: Sequence[Manifest], key: Callable[[Manifest], str], label: str) -> dict[str, Manifest]:
    out: dict[str, Manifest] = {}
    for m in manifests:
        if key(m) in out:
            raise SchemaError(f"duplicate {label} {key(m)!r}: {out[key(m)].path} and {m.path}")
        out[key(m)] = m
    return out


def derive_cross_repo_needs(manifests: Sequence[Manifest]) -> None:
    """Fill in a triggered kind's cross-repo `needs` from `[[deps]]`, unless it lists any itself.

    Per dep whose producer triggers this repo: the producer's triggered kind that
    publishes the dep's prefix in the same lane.
    """
    by_repo = {m.repo: m for m in manifests}
    for m in manifests:
        for kind, mk in m.matrices.items():
            own = [m.packages[p] for p in mk.packages] or [m.packages[m.prefix]]
            local = [
                k
                for p in dict.fromkeys(s for info in own for s in info.siblings)
                for k, other in m.matrices.items()
                if k != kind and other.execution == mk.execution and p in other.packages
            ]
            derived: list[str] = [k for k in dict.fromkeys(local) if k not in mk.needs]
            if mk.triggers and not any("/" in n for n in mk.needs):
                for dep in _expand_meta([d for info in own for d in info.deps], by_repo, mk.execution):
                    up = by_repo.get(dep.repo)
                    if up is None or not any(t.repo == m.repo for t in up.triggers):
                        continue
                    candidates = [
                        k
                        for k, uk in up.matrices.items()
                        if uk.triggers and uk.execution == mk.execution and dep.package in uk.packages
                    ]
                    if len(candidates) > 1:
                        raise SchemaError(
                            f"{m.path}: [matrix.{kind}] cannot derive its needs on {dep.package!r}: "
                            f"{up.path} publishes it from {candidates}; name the one in needs"
                        )
                    derived += [n for n in (f"{up.package_name}/{k}" for k in candidates) if n not in derived]
            if derived:
                m.matrices[kind] = replace(mk, needs=(*mk.needs, *derived))


def build_order(m: Manifest, kind: str) -> list[str]:
    """The packages `kind` publishes, each after the packages of this repo it depends on."""
    wanted = set(m.matrices[kind].packages)
    out: list[str] = []

    def place(p: str) -> None:
        if p in out:
            return
        for s in m.packages[p].siblings:
            if s in wanted:
                place(s)
        out.append(p)

    for p in m.matrices[kind].packages:
        place(p)
    return out


def _distinct(deps: Sequence[DepRef]) -> list[DepRef]:
    """Order-preserving; DepRef holds dicts, so not by hash."""
    out: list[DepRef] = []
    for d in deps:
        if d not in out:
            out.append(d)
    return out


def _expand_meta(deps: Sequence[DepRef], by_repo: Mapping[str, Manifest], lane: Execution) -> list[DepRef]:
    """Replace a dep on a meta package by its members in `lane`, recursively; unknown producers stay."""
    out: list[DepRef] = []
    for dep in deps:
        if dep.excluded_from(lane):
            continue
        up = by_repo.get(dep.repo)
        info = up.packages.get(dep.package) if up is not None else None
        if up is None or info is None or not info.meta:
            out.append(dep)
            continue
        members = [*info.deps, *(DepRef(repo=up.repo, package=s) for s in info.siblings)]
        out += _expand_meta(members, by_repo, lane)
    return _distinct(out)


def validate_graph(manifests: Sequence[Manifest]) -> None:
    by_repo = _index_unique(manifests, lambda m: m.repo, "manifest for repo")
    by_pkg = _index_unique(manifests, lambda m: m.package_name, "package name")

    _check_subset_invariant(manifests, by_repo)
    _check_trigger_cycles(manifests, by_repo)
    _check_needs(manifests, by_pkg)
    _check_kinds_have_legs(manifests)


def validate_job_templates(m: Manifest) -> None:
    """Local manifest only: siblings have no recipes on disk."""
    if not m.path.is_file():
        return
    for kind, mk in m.matrices.items():
        for leg in mk.legs:
            spec = str(leg.get("job-script") or "")
            if not jobscript.is_job_template(spec):
                continue
            path = m.repo_root / spec.removeprefix("./")
            if not path.is_file():
                raise SchemaError(f"{m.path}: [matrix.{kind}] job-script '{spec}' does not exist at {path}")
            try:
                missing = jobscript.undeclared_template_names(
                    path.read_text(), leg, template_name=str(path), search_path=path.parent
                )
            except jobscript.JobTemplateError as exc:
                raise SchemaError(f"{m.path}: [matrix.{kind}] {exc}") from exc
            if missing:
                raise SchemaError(f"{m.path}: [matrix.{kind}] {jobscript.undeclared_names_message(spec, missing, leg)}")


def _check_subset_invariant(manifests: Sequence[Manifest], by_repo: Mapping[str, Manifest]) -> None:
    """Triggers are a subset of reverse-deps: if A triggers B, then B must list A as a dep."""
    for m in manifests:
        for t in m.triggers:
            target = by_repo.get(t.repo)
            if target is None:
                continue
            depends_on_us = any(d.repo == m.repo for d in target.deps)
            if not depends_on_us:
                raise SchemaError(
                    f"{m.path}: [[trigger-downstream]] points at {t.repo}, but "
                    f"{target.path} does not list {m.repo} as a [[deps]] entry "
                    f"(triggers must be a subset of the reverse-deps graph)"
                )


def _require_acyclic(
    graph: Mapping[NodeT, Sequence[NodeT]], roots: Iterable[NodeT], *, label: str, render: Callable[[NodeT], str]
) -> None:
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[NodeT, int] = defaultdict(lambda: WHITE)

    def dfs(node: NodeT, stack: list[NodeT]) -> None:
        color[node] = GRAY
        for nxt in graph.get(node, ()):
            if color[nxt] == GRAY:
                cycle = stack[stack.index(nxt) :] + [nxt]
                raise SchemaError(f"{label}: " + " -> ".join(render(n) for n in cycle))
            if color[nxt] == WHITE:
                dfs(nxt, stack + [nxt])
        color[node] = BLACK

    for root in roots:
        if color[root] == WHITE:
            dfs(root, [root])


def _check_trigger_cycles(manifests: Sequence[Manifest], by_repo: Mapping[str, Manifest]) -> None:
    graph = {m.repo: [t.repo for t in m.triggers if t.repo in by_repo] for m in manifests}
    _require_acyclic(graph, [m.repo for m in manifests], label="trigger-downstream cycle", render=str)


def _check_needs(manifests: Sequence[Manifest], by_pkg: Mapping[str, Manifest]) -> None:
    out_edges: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)

    for m in manifests:
        for kind, mk in m.matrices.items():
            for need in mk.needs:
                pkg, target_kind = _split_need(need)
                if pkg is None:
                    if target_kind not in m.matrices:
                        raise SchemaError(
                            f"{m.path}: [matrix.{kind}].needs references local kind "
                            f"{target_kind!r}, but no [matrix.{target_kind}] exists"
                        )
                    continue
                upstream = by_pkg.get(pkg)
                if upstream is None:
                    raise SchemaError(
                        f"{m.path}: [matrix.{kind}].needs references unknown package "
                        f"{pkg!r} (no manifest in scope has package.name = {pkg!r})"
                    )
                up_kind = upstream.matrices.get(target_kind)
                if up_kind is None:
                    raise SchemaError(
                        f"{m.path}: [matrix.{kind}].needs references {pkg}/{target_kind}, "
                        f"but {upstream.path} has no [matrix.{target_kind}]"
                    )
                if not up_kind.triggers:
                    raise SchemaError(
                        f"{m.path}: [matrix.{kind}].needs references {pkg}/{target_kind}, "
                        f"but [matrix.{target_kind}] in {upstream.path} has no triggers — "
                        f"the kind exists for push/PR runs only and can't originate a "
                        f"cross-repo dispatch"
                    )
                if not any(t.repo == m.repo for t in upstream.triggers):
                    raise SchemaError(
                        f"{m.path}: [matrix.{kind}] needs {pkg}/{target_kind} but "
                        f"{upstream.path} has no [[trigger-downstream]] back to {m.repo} - "
                        f"the orchestrator will never call us"
                    )
                out_edges[(m.package_name, kind)].append((pkg, target_kind))

    _require_acyclic(
        out_edges,
        list(out_edges),
        label="cross-repo needs cycle",
        render=lambda node: f"{node[0]}/{node[1]}",
    )


def _check_kinds_have_legs(manifests: Sequence[Manifest]) -> None:
    for m in manifests:
        for kind, mk in m.matrices.items():
            if not mk.legs and (mk.triggers or mk.reuse_matrix is not None):
                raise SchemaError(
                    f"{m.path}: [matrix.{kind}] has no include legs (directly or via "
                    f"reuse-matrix={mk.reuse_matrix!r}); cannot generate a runnable matrix"
                )


def job_id(package: str, kind: str) -> str:
    return f"{_id_segment(package)}__{_id_segment(kind)}"


def _id_segment(s: str) -> str:
    return s.replace("/", "_").replace("-", "_")


def transitive_cross_repo_needs(m: Manifest, kind: str, by_pkg: Mapping[str, Manifest]) -> list[JobRef]:
    """Every cross-repo (package, kind) this kind transitively needs; its from-jobs filter set."""
    cross: list[JobRef] = []
    seen_refs: set[tuple[str, str]] = set()
    seen_local: set[tuple[str, str]] = set()

    def walk(manifest: Manifest, k: str) -> None:
        key = (manifest.package_name, k)
        if key in seen_local:
            return
        seen_local.add(key)
        mk = manifest.matrices.get(k)
        if mk is None:
            return
        for need in mk.needs:
            pkg, target_kind = _split_need(need)
            if pkg is None:
                walk(manifest, target_kind)
                continue
            ref_key = (pkg, target_kind)
            if ref_key not in seen_refs:
                seen_refs.add(ref_key)
                cross.append(JobRef(pkg, target_kind))
            upstream = by_pkg.get(pkg)
            if upstream is not None:
                walk(upstream, target_kind)

    walk(m, kind)
    return cross


def render_workflow(m: Manifest, by_pkg: Mapping[str, Manifest], *, lane: Execution) -> str | None:
    """cross-repo-trigger{-hpc}.yml for the kinds with triggers on `lane`, or None."""
    runnable = _runnable_kinds(m, lane)
    if not runnable:
        return None

    cross_needs_per_kind: dict[str, list[JobRef]] = {k: transitive_cross_repo_needs(m, k, by_pkg) for k in runnable}
    union_cross: list[JobRef] = []
    seen: set[tuple[str, str]] = set()
    for k in runnable:
        for r in cross_needs_per_kind[k]:
            key = (r.package, r.kind)
            if key not in seen:
                seen.add(key)
                union_cross.append(r)

    repos = upstream_repos(m, {x.repo: x for x in by_pkg.values()})
    jobs: dict[str, Any] = {
        _RESOLVE_JOB_ID: _resolve_job(m, runnable, union_cross, repos),
        REBUILD_JOB_ID: _rebuild_job(repos, [_RESOLVE_JOB_ID]),
    }
    for kind in runnable:
        jid = job_id(m.package_name, kind)
        jobs[jid] = _kind_job(m, kind, cross_needs_per_kind[kind], repos)
        jobs.update(
            _check_run_jobs(
                f"{m.package_name}/{kind}",
                kind,
                jid,
                _render_kind_filter(cross_needs_per_kind[kind], m.matrices[kind].triggers),
            )
        )

    doc: dict[str, Any] = {
        "name": f"Cross-repo trigger ({m.package_name})",
        # dispatch-id lets resolve_deps find the run it dispatched; ignored under workflow_call.
        "run-name": ("Cross-repo trigger (${{ inputs.from-repo }}@${{ inputs.from-sha }}) [${{ inputs.dispatch-id }}]"),
        "on": {
            "workflow_call": {"inputs": _shared_trigger_inputs()},
            "workflow_dispatch": {"inputs": _workflow_dispatch_inputs()},
        },
        # Not github.workflow: under workflow_call that is the caller's, and sharing
        # its group deadlocks; nor github.ref, the caller's default branch for all its PRs.
        # No cancel, so a late dispatcher reuses the in-flight run.
        "concurrency": {
            "group": f"cross-repo-trigger-{lane}-{m.package_name}-" + "${{ inputs.from-repo }}-${{ inputs.from-sha }}",
            "cancel-in-progress": False,
        },
        # Artifacts and sccache live in separate buckets.
        "env": {
            "ARTIFACT_POLL_INTERVAL": "${{ vars.ARTIFACT_POLL_INTERVAL || '60' }}",
            "ARTIFACT_WAIT_TIMEOUT": "${{ vars.ARTIFACT_WAIT_TIMEOUT || '1800' }}",
            "ARTIFACT_S3_ENDPOINT": "${{ secrets.ARTIFACT_S3_ENDPOINT }}",
            "ARTIFACT_S3_BUCKET": "${{ secrets.ARTIFACT_S3_BUCKET }}",
            "SCCACHE_BUCKET": "${{ secrets.SCCACHE_BUCKET }}",
            "AWS_ACCESS_KEY_ID": "${{ secrets.AWS_ACCESS_KEY_ID }}",
            "AWS_SECRET_ACCESS_KEY": "${{ secrets.AWS_SECRET_ACCESS_KEY }}",
        },
        "jobs": jobs,
    }
    return _render_doc(m, doc)


def _runnable_kinds(m: Manifest, lane: Execution) -> list[str]:
    """The kinds cross-repo-trigger{-hpc}.yml runs, and its resolve job resolves."""
    return sorted(k for k, mk in m.matrices.items() if mk.triggers and mk.execution == lane)


def _shared_trigger_inputs() -> dict[str, dict[str, Any]]:
    return {**_trigger_inputs(), **_resolved_inputs()}


def _resolved_inputs() -> dict[str, dict[str, Any]]:
    """What the downstream runner resolved for this repo; a dispatch leaves them empty and resolves itself."""
    return {
        "resolved": {
            "description": (
                "The resolve-deps json output for this repo's kinds, resolved by the downstream runner "
                "with the rest of its run. Empty resolves here."
            ),
            "required": False,
            "default": "",
            "type": "string",
        },
        "resolved-ref": {
            "description": "The commit of this repo that `resolved` is for",
            "required": False,
            "default": "",
            "type": "string",
        },
    }


def _trigger_inputs() -> dict[str, dict[str, Any]]:
    return {
        "from-repo": {
            "description": "owner/repo of the dispatcher (upstream producer or downstream consumer)",
            "required": True,
            "type": "string",
        },
        "from-sha": {
            "description": "SHA of the dispatcher commit",
            "required": True,
            "type": "string",
        },
        "from-jobs": {
            "description": (
                "JSON array of package/kinds that triggered us (e.g. "
                '\'["fortmath/build","fortmath/build-hpc"]\') for upstream-change dispatches. '
                "'[]' when rebuild-request is true."
            ),
            "required": False,
            "default": "[]",
            "type": "string",
        },
        "rebuild-request": {
            "description": (
                "True when a downstream consumer dispatches us because our artifact was "
                "missing. Mutually exclusive with from-jobs."
            ),
            "required": False,
            "default": False,
            "type": "boolean",
        },
        "branch": {
            "description": "Dispatcher branch name; we attempt branch-matching against it",
            "required": True,
            "type": "string",
        },
        "fallback-ref": {
            "description": "Ref to check out if branch does not exist in this repo",
            "required": False,
            "type": "string",
            "default": "main",
        },
        "pin": {
            "description": (
                "Space-separated owner/repo@sha to resolve against: those of the downstream runner, or "
                "of the consumer that requests a rebuild. Empty pins from-repo@from-sha alone."
            ),
            "required": False,
            "default": "",
            "type": "string",
        },
    }


def _workflow_dispatch_inputs() -> dict[str, dict[str, Any]]:
    return {
        "dispatch-id": {
            "description": "Correlation id stamped into run-name so the dispatcher can find this run",
            "required": False,
            "default": "",
            "type": "string",
        },
        **_shared_trigger_inputs(),
    }


def _render_kind_filter(refs: Sequence[JobRef], triggers: Iterable[str]) -> str:
    """OR of `contains(from-jobs, 'pkg/kind')` per ref and/or `inputs.rebuild-request`; "false" if none."""
    triggers_set = frozenset(triggers)
    clauses: list[str] = []
    if TRIGGER_UPSTREAM_CHANGE in triggers_set:
        clauses.extend(f"contains(fromJSON(inputs.from-jobs), '{r.package}/{r.kind}')" for r in refs)
    if TRIGGER_REBUILD_REQUEST in triggers_set:
        clauses.append("inputs.rebuild-request")
    return " || ".join(clauses) if clauses else "false"


def upstream_repos(m: Manifest, by_repo: Mapping[str, Manifest]) -> list[str]:
    """`m`'s repo and every repo it depends on, transitively, as far as the fetched manifests tell."""
    seen: dict[str, None] = {m.repo: None}
    queue = [d.repo for d in m.deps]
    while queue:
        repo = queue.pop()
        if repo in seen:
            continue
        seen[repo] = None
        if (up := by_repo.get(repo)) is not None:
            queue += [d.repo for d in up.deps]
    return sorted(seen)


def _reader_mint_step(repos: Sequence[str] | str) -> Step:
    """Read-only, on the repos the job resolves (or '*'): the job checks out code under test."""
    return {
        "id": "mint",
        "uses": "ecmwf/ci-infrastructure/actions/mint-token@main",
        "with": {
            "client-id": "${{ vars.CI_READER_APP_CLIENT_ID }}",
            "private-key": "${{ secrets.CI_READER_APP_PRIVATE_KEY }}",
            "repositories": repos if isinstance(repos, str) else ",".join(r.split("/", 1)[1] for r in repos),
            "permissions": "contents:read actions:read",
        },
    }


def _resolver_mint_step(repos: Sequence[str] | str) -> Step:
    """Also pull-requests:read, to tell whether a sync/ or feature/ branch has an open pull request."""
    step = _reader_mint_step(repos)
    step["with"]["permissions"] += " pull-requests:read"
    return step


def _git_read_mint_step(m: Manifest) -> Step:
    """A second reader token, on `git-read` alone, for the job script."""
    step = _reader_mint_step(m.git_read)
    step["id"] = "git-read"
    step["with"]["permissions"] = "contents:read"
    return step


REBUILD_JOB_ID: Final = "rebuild-producers"


def _rebuild_job(repos: Sequence[str], needs: Sequence[str] = ()) -> dict[str, Any]:
    """Starts the producer rebuilds `resolve` planned, with the dispatcher key in a job without a checkout.

    With nothing to rebuild it passes at once instead of being skipped, so the jobs after it need no `if:`.
    """
    plans = f"needs.{_RESOLVE_JOB_ID}.outputs.dispatch-plans"
    job: dict[str, Any] = {}
    if needs:
        job["needs"] = list(needs)
    job["runs-on"] = PACKAGE_RUNNER
    job["steps"] = [
        {
            "if": f"{plans} != '' && {plans} != '[]'",
            "uses": "ecmwf/ci-infrastructure/actions/dispatch-producers@main",
            "with": {
                "dispatch-plans": f"${{{{ {plans} }}}}",
                "repositories": ",".join(r.split("/", 1)[1] for r in repos),
                "client-id": "${{ vars.CI_DISPATCHER_APP_CLIENT_ID }}",
                "app-private-key": "${{ secrets.CI_DISPATCHER_APP_PRIVATE_KEY }}",
            },
        }
    ]
    return job


# An upstream change is tested at its commit, or at the downstream runner's pins;
# a rebuild request carries the requesting consumer's pin.
_PIN_CHANGE_UNDER_TEST: Final = (
    "${{ !inputs.rebuild-request && (inputs.pin || format('{0}@{1}', inputs.from-repo, inputs.from-sha))"
    " || inputs.pin }}"
)


def _resolve_job(m: Manifest, runnable: Sequence[str], cross: Sequence[JobRef], repos: Sequence[str]) -> dict[str, Any]:
    matrix_arg = ",".join(runnable)
    all_triggers: frozenset[str] = frozenset().union(*(m.matrices[k].triggers for k in runnable))
    cond = _render_kind_filter(cross, all_triggers)
    return {
        # The downstream runner resolved this repo already.
        "if": f"({cond}) && !inputs.resolved",
        "runs-on": PACKAGE_RUNNER,
        "outputs": {
            "ref": "${{ steps.r.outputs.own-sha }}",
            "json": "${{ steps.r.outputs.json }}",
            "dispatch-plans": "${{ steps.r.outputs.dispatch-plans }}",
        },
        "steps": [
            _resolver_mint_step(repos),
            {
                "id": "pick",
                "uses": "ecmwf/ci-infrastructure/actions/pick-ref@main",
                "with": {
                    "repo": m.repo,
                    "try-branch": "${{ inputs.branch }}",
                    "fallback-ref": "${{ inputs.fallback-ref }}",
                    "token": "${{ steps.mint.outputs.token }}",
                },
            },
            {
                # Explicit repository: under workflow_call github.repository is the caller's.
                "uses": "actions/checkout@v6",
                "with": {
                    "repository": m.repo,
                    "ref": "${{ steps.pick.outputs.ref }}",
                    "token": "${{ steps.mint.outputs.token }}",
                    "persist-credentials": False,
                },
            },
            {
                "id": "r",
                "uses": "ecmwf/ci-infrastructure/actions/resolve-deps@main",
                "with": {
                    "current-branch": "${{ steps.pick.outputs.ref }}",
                    "pin": _PIN_CHANGE_UNDER_TEST,
                    "matrix": matrix_arg,
                    "token": "${{ steps.mint.outputs.token }}",
                    "rebuild-missing": "true",
                },
            },
        ],
    }


def _job_script_step(m: Manifest, mk: MatrixKind) -> Step:
    """Render the leg's recipe and run it on the runner."""
    return {
        "name": "Build" if mk.publishes else "Run",
        "id": "build",
        "uses": "ecmwf/ci-infrastructure/actions/run-job-script@main",
        "with": {
            "job-script": "${{ matrix.job-script }}",
            "matrix-leg": "${{ toJSON(matrix) }}",
            "package": m.package_name,
            "cmake-prefix-path": "${{ steps.deps.outputs.cmake-prefix-path }}",
            **({"git-token": "${{ steps.git-read.outputs.token }}"} if m.git_read else {}),
        },
    }


def container_credentials(value: bool | str) -> dict[str, str]:
    """The registry credentials of `container-credentials`: `true` or a secret-pair prefix."""
    prefix = "ECCR_PULL_ROBOT" if value is True else value
    return {"username": f"${{{{ secrets.{prefix}_NAME }}}}", "password": f"${{{{ secrets.{prefix}_TOKEN }}}}"}


def _hpc_build_step(mk: MatrixKind) -> Step:
    """Submit the leg's recipe to the cluster; the action also publishes."""
    with_block: dict[str, str] = {
        "site": "${{ matrix.site }}",
        "job-script": "${{ matrix.job-script }}",
        "matrix-leg": "${{ toJSON(matrix) }}",
        "artifact-name": "${{ matrix._resolved['own-artifact-name'] }}",
        "cmake-prefix-path": "${{ steps.deps.outputs.cmake-prefix-path }}",
        "work-dir": "${{ vars.HPC_CI_WORK_DIR }}",
        "remote-work-dir": "${{ vars.HPC_CI_REMOTE_WORK_DIR }}",
    }
    if not mk.publishes:
        with_block["publish"] = "false"
    return {
        "name": "Build on HPC" if mk.publishes else "Run on HPC",
        "id": "build",
        "uses": "ecmwf/ci-infrastructure/actions/build-on-hpc@main",
        "with": with_block,
    }


# Only a public upstream's dispatch (workflow_dispatch with from-jobs) posts check
# runs; reusable-workflow calls already show on the PR.
_CHECK_RUN_WHEN: Final = "github.event_name == 'workflow_dispatch' && inputs.from-jobs != '[]'"
_REPORT_CHECK_RUNS_ACTION: Final = "ecmwf/ci-infrastructure/actions/report-check-runs@main"
_ANNOUNCE_IMAGE_ACTION: Final = "ecmwf/ci-infrastructure/actions/announce-image@main"
# A called workflow's jobs get at most what the calling job grants, and without a
# `permissions:` block that is the repo's default token: under the read-only default,
# check-finish's `actions: read` fails the whole caller at startup. Must cover every
# job of cross-repo-trigger{-hpc}.yml.
_CROSS_REPO_TRIGGER_PERMISSIONS: Final = {"actions": "read", "contents": "read"}
_RUN_URL: Final = "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}"


def _announce_image_step() -> Step:
    """Log the container image; a no-op outside our images."""
    return {
        "name": "Announce image",
        "uses": _ANNOUNCE_IMAGE_ACTION,
    }


def _kind_matrix(kind: str) -> str:
    return f"fromJSON(inputs.resolved || needs.{_RESOLVE_JOB_ID}.outputs.json)['{kind}']"


def _check_run_jobs(display: str, kind: str, jid: str, kind_filter: str) -> dict[str, dict[str, Any]]:
    """The kind's check runs on the dispatcher's commit, from two jobs beside its legs: no reporter key in a leg."""
    start, finish = f"check-start__{jid}", f"check-finish__{jid}"
    report = {
        "client-id": "${{ vars.CI_REPORTER_APP_CLIENT_ID }}",
        "private-key": "${{ secrets.CI_REPORTER_APP_PRIVATE_KEY }}",
        "head-repo": "${{ inputs.from-repo }}",
        "head-sha": "${{ inputs.from-sha }}",
    }
    runs = f"needs.{start}.outputs.check-runs"
    return {
        start: {
            "needs": [_RESOLVE_JOB_ID],
            "if": f"${{{{ !failure() && !cancelled() && ({kind_filter}) && {_CHECK_RUN_WHEN} }}}}",
            "runs-on": PACKAGE_RUNNER,
            "permissions": {},
            "outputs": {"check-runs": "${{ steps.report.outputs.check-runs }}"},
            "steps": [
                {
                    "id": "report",
                    "uses": _REPORT_CHECK_RUNS_ACTION,
                    "with": {
                        **report,
                        "phase": "start",
                        "job-name": display,
                        "matrix": f"${{{{ toJSON({_kind_matrix(kind)}) }}}}",
                    },
                }
            ],
        },
        finish: {
            "needs": [start, jid],
            "if": f"${{{{ always() && {runs} != '' && {runs} != '{{}}' }}}}",
            "runs-on": PACKAGE_RUNNER,
            "permissions": {"actions": "read"},
            "steps": [
                {
                    "uses": _REPORT_CHECK_RUNS_ACTION,
                    "with": {
                        **report,
                        "phase": "finish",
                        "check-runs": f"${{{{ {runs} }}}}",
                        "job-result": f"${{{{ needs.{jid}.result }}}}",
                    },
                }
            ],
        },
    }


def _publish_steps(m: Manifest, kind: str, root_output: str, found: str | None = None) -> list[Step]:
    """One publish step per package of a kind that publishes several, from `<root>/<name>`."""
    steps: list[Step] = []
    for p in build_order(m, kind):
        with_block = {
            "install-path": f"${{{{ steps.build.outputs.{root_output} }}}}/{p}",
            "artifact-name": f"${{{{ matrix._resolved.packages['{p}']['own-artifact-name'] }}}}",
        }
        if found is not None:
            with_block["found"] = found
        steps.append(
            {
                "name": f"Publish {p}",
                "uses": "ecmwf/ci-infrastructure/actions/publish-artifact@main",
                "with": with_block,
            }
        )
    return steps


_RESOLVED_REF: Final = "${{ inputs.resolved-ref || needs.resolve.outputs.ref }}"


def _kind_job(m: Manifest, kind: str, cross: Sequence[JobRef], repos: Sequence[str]) -> dict[str, Any]:
    mk = m.matrices[kind]
    display = f"{m.package_name}/{kind}"

    local_needs = [n for n in mk.needs if "/" not in n]
    needs_list = [_RESOLVE_JOB_ID, REBUILD_JOB_ID] + [job_id(m.package_name, n) for n in local_needs]

    # `resolve` is skipped when the downstream runner passes `resolved`, and `rebuild-producers` when
    # nothing is missing, so their results are not required.
    # Starts with `!`, so it needs the `${{ }}`.
    cond = (
        "${{ "
        + " && ".join(
            [
                "!failure() && !cancelled()",
                f"({_render_kind_filter(cross, mk.triggers)})",
                *(f"needs.{job_id(m.package_name, n)}.result == 'success'" for n in local_needs),
            ]
        )
        + " }}"
    )

    # The slots come from resolve_deps (job_names), shared with the repo's own ci.yml.
    job_name = f"{display} (${{{{ matrix._resolved['job-name'] }}}})"

    steps: list[Step] = [
        _reader_mint_step(repos),
        # Before checkout, so an early failure still names the image.
        _announce_image_step(),
        {
            "uses": "actions/checkout@v6",
            "with": {
                "repository": m.repo,
                "ref": _RESOLVED_REF,
                "token": "${{ steps.mint.outputs.token }}",
                "persist-credentials": False,
                **({"submodules": m.submodules} if m.submodules else {}),
            },
        },
    ]
    is_hpc = mk.execution == EXECUTION_HPC_ATOS
    fetch_with = {
        "deps-json": "${{ toJSON(matrix._resolved.deps) }}",
        "token": "${{ steps.mint.outputs.token }}",
    }
    if is_hpc:
        # Built for the cluster: only staged here, the job script sets them up on the node.
        fetch_with["stage-only"] = "true"
    steps.append(
        {
            "name": "Fetch resolved deps",
            "id": "deps",
            "uses": "ecmwf/ci-infrastructure/actions/fetch-deps@main",
            "with": fetch_with,
        }
    )
    if is_hpc:
        steps.append(_hpc_build_step(mk))
        if len(mk.packages) > 1:
            steps += _publish_steps(m, kind, "install-path", found="${{ steps.build.outputs.cache-hit }}")
    else:
        if m.git_read:
            steps.append(_git_read_mint_step(m))
        steps.append(_job_script_step(m, mk))
        if len(mk.packages) > 1:
            steps += _publish_steps(m, kind, "install-root")
        elif mk.publishes:
            steps.append(
                {
                    "name": "Publish",
                    "uses": "ecmwf/ci-infrastructure/actions/publish-artifact@main",
                    "with": {
                        "install-path": "${{ steps.build.outputs.install-path }}",
                        "artifact-name": "${{ matrix._resolved['own-artifact-name'] }}",
                    },
                }
            )

    job: dict[str, Any] = {
        "needs": needs_list,
        "if": cond,
        "name": job_name,
        "runs-on": "${{ matrix['runs-on'] }}",
    }
    # An empty image runs on the host. HPC legs need it too: the ssh identity lives in the image.
    container: dict[str, Any] = {"image": "${{ matrix.container || '' }}"}
    if mk.container_credentials:
        container["credentials"] = container_credentials(mk.container_credentials)
    job["container"] = container
    job["strategy"] = {
        "fail-fast": False,
        "matrix": f"${{{{ {_kind_matrix(kind)} }}}}",
    }
    job["steps"] = steps
    return job


def compute_transitive_consumers(
    manifests: Sequence[Manifest],
) -> dict[str, dict[str, dict[str, list[str]]]]:
    """Per repo: `pkg/kind` → transitive `consumers` and their `expected-checks`, flattened to depth 1."""
    by_pkg = {m.package_name: m for m in manifests}
    by_repo = {m.repo: m for m in manifests}

    direct: dict[tuple[str, str], set[str]] = defaultdict(set)
    for m in manifests:
        for mk in m.matrices.values():
            for need in mk.needs:
                pkg, target_kind = _split_need(need)
                if pkg is None:
                    continue
                direct[(pkg, target_kind)].add(m.repo)

    trigger_out: dict[str, list[str]] = {m.repo: [t.repo for t in m.triggers if t.repo in by_repo] for m in manifests}

    out: dict[str, dict[str, dict[str, list[str]]]] = {m.repo: {} for m in manifests}
    for (pkg, kind), starts in direct.items():
        upstream = by_pkg.get(pkg)
        if upstream is None:
            continue
        seen: set[str] = set()
        q: deque[str] = deque(starts)
        while q:
            node = q.popleft()
            if node in seen:
                continue
            seen.add(node)
            for nxt in trigger_out.get(node, []):
                if nxt not in seen:
                    q.append(nxt)

        upstream_ref = (pkg, kind)
        expected: list[str] = []
        for consumer_repo in seen:
            consumer = by_repo[consumer_repo]
            for c_kind, mk in consumer.matrices.items():
                if TRIGGER_UPSTREAM_CHANGE not in mk.triggers:
                    continue
                refs = transitive_cross_repo_needs(consumer, c_kind, by_pkg)
                if any((r.package, r.kind) == upstream_ref for r in refs):
                    expected.append(f"{consumer.package_name}/{c_kind}")

        out[upstream.repo][f"{pkg}/{kind}"] = {
            "consumers": sorted(seen),
            "expected-checks": sorted(expected),
        }
    return out


def resolve_consumer_refs(m: Manifest, by_repo: Mapping[str, Manifest]) -> dict[str, str]:
    """{consumer: ref} over m's trigger closure; SchemaError if two paths disagree."""
    refs: dict[str, str] = {}
    seen: set[str] = set()
    queue: deque[str] = deque([m.repo])
    while queue:
        node = queue.popleft()
        if node in seen:
            continue
        seen.add(node)
        parent = by_repo.get(node)
        if parent is None:
            continue
        for t in parent.triggers:
            if t.repo not in by_repo:
                continue
            existing = refs.get(t.repo)
            if existing is None:
                refs[t.repo] = t.ref
            elif existing != t.ref:
                raise SchemaError(
                    f"transitive ref disagreement for consumer {t.repo}: "
                    f"got both {existing!r} and {t.ref!r} via different paths from {m.repo}"
                )
            queue.append(t.repo)
    return refs


# GHA limits per top-level run, checked at generation time, per lane:
#   1. 256 jobs; called workflows expand inside the orchestrator's run (220 keeps a margin).
#   2. 10 nesting levels; the flat closure fixes our depth at 2.
#   3. 50 distinct reusable workflows, i.e. consumer packages.
ORCHESTRATOR_MAX_TOTAL_JOBS: Final = 220
ORCHESTRATOR_MAX_REUSABLE_WORKFLOWS: Final = 50


def render_orchestrator_workflow(
    m: Manifest,
    by_pkg: Mapping[str, Manifest],
    by_repo: Mapping[str, Manifest],
    closures: Mapping[str, dict[str, dict[str, list[str]]]],
    *,
    lane: Execution,
) -> str | None:
    """trigger-downstream{-hpc}.yml, or None without in-lane consumers.

    `uses:@<ref>` pins only the workflow definition; the consumer's pick-ref still branch-matches the code.
    """
    self_closure = closures.get(m.repo, {})
    if not self_closure:
        return None

    consumer_refs = resolve_consumer_refs(m, by_repo)

    # cpkg -> in-lane `pkg/kind` originators reaching it; one call carries them all.
    origins: dict[str, set[str]] = {}
    for orig_key in sorted(self_closure.keys()):
        okind = orig_key.split("/", 1)[1]
        if m.matrices[okind].execution != lane:
            continue
        for r in self_closure[orig_key]["consumers"]:
            if _in_lane_kinds(by_repo[r], {orig_key}, by_pkg, lane=lane):
                origins.setdefault(by_repo[r].package_name, set()).add(orig_key)

    fanout = {by_repo[r].package_name for c in self_closure.values() for r in c["consumers"]}
    if unknown := sorted(set(m.downstream_exclude) - fanout):
        raise SchemaError(
            f"{m.path}: [downstream].exclude names {unknown}, which are not consumers of {m.repo}; "
            f"its fan-out is {sorted(fanout)}"
        )
    excluded = _excluded_with_dependents(m.downstream_exclude, _cross_package_deps(sorted(origins), by_pkg, lane=lane))
    for pkg in sorted(excluded - set(m.downstream_exclude)):
        print(f"::notice::{m.package_name} {lane} fan-out: {pkg} skipped, it depends on an excluded package.")
    origins = {p: o for p, o in origins.items() if p not in excluded}

    if not origins:
        return None

    _check_orchestrator_caps(m, origins, by_pkg, lane=lane)

    all_consumers = sorted(origins)
    consumer_deps = _cross_package_deps(all_consumers, by_pkg, lane=lane)
    levels = _consumer_levels(consumer_deps)

    called = [p for p in all_consumers if not _edge_needs_dispatch(m, by_pkg[p])]
    repos = sorted({r for p in [m.package_name, *called] for r in upstream_repos(by_pkg[p], by_repo)})
    jobs: dict[str, Any] = {
        "validate": _validate_job(),
        _RESOLVE_JOB_ID: _orchestrator_resolve_job(
            [
                (by_pkg[p], consumer_refs[by_pkg[p].repo], levels[p])
                for p in sorted(called, key=lambda p: (levels[p], p))
            ],
            repos,
            lane=lane,
        ),
        REBUILD_JOB_ID: _rebuild_job(repos, [_RESOLVE_JOB_ID]),
        "report-start": _report_start_job(lane),
        "report-ci-failure": _report_ci_failure_job(lane),
    }
    consumer_job_ids: list[str] = []
    for cpkg in all_consumers:
        cmanifest = by_pkg[cpkg]
        crepo = cmanifest.repo
        cref = consumer_refs[crepo]
        jid = _orchestrator_job_id(cpkg)
        consumer_job_ids.append(jid)
        dep_ids = sorted(_orchestrator_job_id(p) for p in consumer_deps.get(cpkg, set()))
        from_jobs = sorted(origins[cpkg])
        if cpkg in called:
            jobs[jid] = _orchestrator_job(cpkg, crepo, cref, from_jobs, dep_ids, lane=lane)
        else:
            jobs[jid] = _orchestrator_dispatch_job(cpkg, crepo, cref, from_jobs, dep_ids, lane=lane)

    jobs["report-result"] = _report_result_job(lane, consumer_job_ids)

    jobs = _apply_label_gate(
        jobs,
        {_orchestrator_job_id(p): levels[p] for p in all_consumers},
        {_orchestrator_job_id(p): by_pkg[p].repo.rpartition("/")[2] for p in all_consumers},
        lane=lane,
        default_level=m.downstream_default,
    )
    jobs = _require_approval(_require_context(jobs, fork_pull_requests=m.fork_pull_requests))

    # No pull_request trigger: its runs, all jobs skipped for any other label, would list on the pull request.
    # A level label dispatches this instead, from the label gate.
    on: dict[str, Any] = {
        "workflow_run": {
            "workflows": ["CI", FORK_CI_NAME] if m.fork_pull_requests else ["CI"],
            "types": ["completed"],
        },
        # Write access only, and the workflow file is a branch of this repository.
        "workflow_dispatch": {"inputs": _orchestrator_dispatch_inputs()},
    }
    # A fork's run carries the base branch's commit, so its run-name names the pull request.
    run_key = "github.event.workflow_run.head_sha"
    if m.fork_pull_requests:
        run_key = (
            f"(github.event.workflow_run.name == '{FORK_CI_NAME}' && github.event.workflow_run.display_title) "
            f"|| {run_key}"
        )
    doc: dict[str, Any] = {
        "name": f"Downstream {_lane_label(lane)} ({m.package_name})",
        "on": on,
        # Concurrency cannot see `needs`, so the commit comes from the event.
        "concurrency": {
            "group": f"trigger-downstream-{lane}-" + f"${{{{ {run_key} || inputs.pull-request }}}}",
            "cancel-in-progress": True,
        },
        "jobs": jobs,
    }
    return _render_doc(m, doc)


_CONTEXT_JOB_ID: Final = "context"

_HEAD_SHA: Final = f"${{{{ needs.{_CONTEXT_JOB_ID}.outputs.head-sha }}}}"
_HEAD_BRANCH: Final = f"${{{{ needs.{_CONTEXT_JOB_ID}.outputs.head-branch }}}}"
_CI_URL: Final = f"${{{{ needs.{_CONTEXT_JOB_ID}.outputs.ci-url }}}}"
_CI_SUMMARY: Final = f"${{{{ needs.{_CONTEXT_JOB_ID}.outputs.ci-summary }}}}"
_CI_CONCLUSION: Final = f"needs.{_CONTEXT_JOB_ID}.outputs.ci-conclusion"

_SUCCESS_GATE: Final = f"${{{{ {_CI_CONCLUSION} == 'success' }}}}"


def _post_status_script(*, state: str, context: str, target_url: str, description: str, preamble: str = "") -> str:
    """`gh api` posting one commit status; `state` and `description` arrive shell-quoted."""
    return (
        preamble + "gh api -X POST \\\n"
        '  "/repos/${{ github.repository }}/statuses/' + _HEAD_SHA + '" \\\n'
        f"  -f state={state} \\\n"
        f"  -f context='{context}' \\\n"
        f'  -f target_url="{target_url}" \\\n'
        f"  -f description={description}\n"
    )


def _status_job(*, when: str, step_name: str, script: str, needs: Sequence[str] = ()) -> dict[str, Any]:
    """Exactly one final status per completed CI run: report-result or report-ci-failure."""
    job: dict[str, Any] = {}
    if needs:
        job["needs"] = list(needs)
    job["if"] = when
    job["runs-on"] = SLIM_RUNNER
    job["permissions"] = {"statuses": "write"}
    job["steps"] = [
        {"name": step_name, "env": {"GH_TOKEN": "${{ github.token }}"}, "run": _BlockScalar(script)},
    ]
    return job


def _report_start_job(lane: Execution) -> dict[str, Any]:
    """`pending`, before any consumer starts."""
    return _status_job(
        when=_SUCCESS_GATE,
        step_name="Post pending downstream status",
        script=_post_status_script(
            state="pending",
            context=_status_context(lane),
            target_url=_RUN_URL,
            description=f"'Downstream {_lane_label(lane)} tests running'",
        ),
    )


def _report_ci_failure_job(lane: Execution) -> dict[str, Any]:
    """`failure` linking the CI run, when CI did not succeed (the complement of _SUCCESS_GATE)."""
    return _status_job(
        # '' is a label set while CI still runs: the workflow_run on its completion reports.
        when=f"${{{{ {_CI_CONCLUSION} != 'success' && {_CI_CONCLUSION} != '' }}}}",
        step_name="Post downstream failure status",
        script=_post_status_script(
            state="failure",
            context=_status_context(lane),
            target_url=_CI_URL,
            description=f'"{_CI_SUMMARY}; downstream {_lane_label(lane)} not run"',
        ),
    )


def _report_result_job(lane: Execution, consumer_job_ids: Sequence[str]) -> dict[str, Any]:
    """`failure` if validate or any consumer failed or was cancelled, else `success`."""
    needs = ["validate", *consumer_job_ids]
    results = " ".join(f"${{{{ needs.{jid}.result }}}}" for jid in needs)
    return _status_job(
        needs=needs,
        when=f"${{{{ always() && {_CI_CONCLUSION} == 'success' }}}}",
        step_name="Post final downstream status",
        script=_post_status_script(
            preamble=(
                "state=success\n"
                f"for r in {results}; do\n"
                '  if [ "$r" = failure ] || [ "$r" = cancelled ]; then\n'
                "    state=failure\n"
                "  fi\n"
                "done\n"
                # should-downstream-run only ever outputs `all` or digits here.
                f'depth="${{{{ {_GATE_DEPTH} }}}}"\n'
                'scope=""\n'
                'if [ "$depth" != all ]; then scope=" (up to level $depth)"; fi\n'
            ),
            state='"$state"',
            context=_status_context(lane),
            target_url=_RUN_URL,
            description=f'"Downstream {_lane_label(lane)} tests $state$scope"',
        ),
    )


def _orchestrator_job_id(consumer_pkg: str) -> str:
    return _id_segment(consumer_pkg)


def _edge_needs_dispatch(caller: Manifest, consumer: Manifest) -> bool:
    """Public -> private: a called workflow's jobs would log into the caller's public run.

    Dispatched instead; the orchestrator waits on the conclusion, the consumer posts check runs back.
    """
    return caller.visibility == VISIBILITY_PUBLIC and consumer.visibility == VISIBILITY_PRIVATE


def _cross_package_deps(
    consumer_pkgs: Sequence[str], by_pkg: Mapping[str, Manifest], *, lane: Execution
) -> dict[str, set[str]]:
    """In-scope consumer packages each consumer needs via its `lane` kinds."""
    out: dict[str, set[str]] = {p: set() for p in consumer_pkgs}
    in_scope = set(consumer_pkgs)
    for cpkg in consumer_pkgs:
        cmanifest = by_pkg[cpkg]
        for mk in cmanifest.matrices.values():
            if mk.execution != lane:
                continue
            for need in mk.needs:
                pkg, _ = _split_need(need)
                if pkg is None or pkg == cpkg or pkg not in in_scope:
                    continue
                out[cpkg].add(pkg)
    return out


def _excluded_with_dependents(exclude: Iterable[str], consumer_deps: Mapping[str, set[str]]) -> set[str]:
    """`exclude` plus every consumer depending on one of them: it could not resolve that dep."""
    out = set(exclude)
    grew = True
    while grew:
        grew = False
        for pkg, deps in consumer_deps.items():
            if pkg not in out and deps & out:
                out.add(pkg)
                grew = True
    return out


def _consumer_levels(consumer_deps: Mapping[str, set[str]]) -> dict[str, int]:
    """1 + the highest level among a consumer's in-fan-out deps, so a level cut keeps its deps."""
    levels: dict[str, int] = {}

    def level(pkg: str) -> int:
        if pkg not in levels:
            levels[pkg] = 1 + max((level(d) for d in consumer_deps.get(pkg, ())), default=0)
        return levels[pkg]

    for pkg in consumer_deps:
        level(pkg)
    return levels


_GATE_JOB_ID: Final = "label-gate"
HPC_LABEL: Final = "run-hpc-ci"
HPC_OPT_OUT_LABEL: Final = "hpc-ci-not-needed"
# 'false' switches every repo's HPC legs off and their required status green, e.g. while the HPC is unreachable.
HPC_ENABLED: Final = "${{ vars.HPC_CI_ENABLED }}"
# Index syntax, not `needs.label-gate`: a hyphen in a context path parses as minus.
_GATE_PASSED: Final = f"needs['{_GATE_JOB_ID}'].outputs.run == 'true'"
_GATE_DEPTH: Final = f"needs['{_GATE_JOB_ID}'].outputs.depth"
_GATE_QUARANTINED: Final = f"needs['{_GATE_JOB_ID}'].outputs.quarantined"


def _prepend_need(job: dict[str, Any], jid: str) -> None:
    needs = job.get("needs", [])
    job["needs"] = [jid, *(needs if isinstance(needs, list) else [needs])]


def _apply_label_gate(
    jobs: dict[str, Any],
    levels: Mapping[str, int],
    repos: Mapping[str, str],
    *,
    lane: Execution,
    default_level: str = "",
) -> dict[str, Any]:
    """Gate every job, and a consumer job by its level too; `>=` compares numbers, so `all` never passes.

    A consumer of a quarantined repository is skipped too, and so, as it needs that job, every consumer below it.
    """
    gated: dict[str, Any] = {_GATE_JOB_ID: _label_gate_job(lane, default_level=default_level)}
    for jid, job in jobs.items():
        _prepend_need(job, _GATE_JOB_ID)
        cond = job.get("if")
        inner = cond[3:-2].strip() if isinstance(cond, str) and cond.startswith("${{") else None
        gate = _GATE_PASSED
        if jid in levels:
            gate += f" && ({_GATE_DEPTH} == 'all' || {_GATE_DEPTH} >= {levels[jid]})"
            gate += f" && !contains({_GATE_QUARANTINED}, ',{repos[jid]},')"
        job["if"] = f"${{{{ ({inner}) && {gate} }}}}" if inner else f"${{{{ {gate} }}}}"
        gated[jid] = job
    return gated


_APPROVAL_JOB_ID: Final = "ci-approval"


def _require_approval(jobs: dict[str, Any]) -> dict[str, Any]:
    """The same approval gate as ci.yml in front of every job; a fork pull request needs a fresh approval."""
    ordered: dict[str, Any] = {
        _APPROVAL_JOB_ID: {
            "runs-on": SLIM_RUNNER,
            "permissions": {"contents": "read"},
            "steps": [{"uses": "ecmwf/ci-infrastructure/actions/require-ci-approval@main"}],
        }
    }
    for jid, job in jobs.items():
        _prepend_need(job, _APPROVAL_JOB_ID)
        ordered[jid] = job
    return ordered


def _orchestrator_dispatch_inputs() -> dict[str, dict[str, Any]]:
    return {
        "pull-request": {
            "description": "Number of the pull request whose commit to run downstream CI for",
            "required": True,
            "type": "string",
        },
        "level": {
            "description": "'all', or the highest consumer level to run (as the run-downstream-ci labels)",
            "required": True,
            "default": "1",
            "type": "string",
        },
    }


def _require_context(jobs: dict[str, Any], *, fork_pull_requests: bool = False) -> dict[str, Any]:
    ordered: dict[str, Any] = {_CONTEXT_JOB_ID: _context_job(fork_pull_requests=fork_pull_requests)}
    for jid, job in jobs.items():
        _prepend_need(job, _CONTEXT_JOB_ID)
        ordered[jid] = job
    return ordered


def _context_job(*, fork_pull_requests: bool = False) -> dict[str, Any]:
    with_: dict[str, str] = {"pull-request": "${{ inputs.pull-request }}"}
    if fork_pull_requests:
        with_["fork-ci-workflow"] = FORK_CI_WORKFLOW
    return {
        "runs-on": SLIM_RUNNER,
        "permissions": {"actions": "read", "pull-requests": "read"},
        "outputs": {
            "head-sha": "${{ steps.ctx.outputs.head-sha }}",
            "head-branch": "${{ steps.ctx.outputs.head-branch }}",
            "ci-conclusion": "${{ steps.ctx.outputs.ci-conclusion }}",
            "ci-url": "${{ steps.ctx.outputs.ci-url }}",
            "ci-run-id": "${{ steps.ctx.outputs.ci-run-id }}",
            "ci-summary": "${{ steps.ctx.outputs.ci-summary }}",
            "pull-request": "${{ steps.ctx.outputs.pull-request }}",
            "hpc-only": "${{ steps.ctx.outputs.hpc-only }}",
        },
        "steps": [
            {
                "name": "Resolve the commit under test",
                "id": "ctx",
                "uses": "ecmwf/ci-infrastructure/actions/resolve-dispatch-context@main",
                "with": with_,
            },
        ],
    }


def _label_gate_job(lane: Execution, *, default_level: str = "") -> dict[str, Any]:
    """Not gated on CI success: report-ci-failure needs it too.

    Uses github.token with explicit `permissions`; an App token 403s on non-public repos.
    The HPC lane also needs run-hpc-ci: without it, the commit's CI built no HPC artifacts.
    With `[downstream].run-default`, a pull request without a label runs at `default_level`.
    The runner lane skips a CI attempt that re-ran only the HPC legs: its result is the earlier one's.
    """
    with_ = {
        "sha": _HEAD_SHA,
        "pull-request": f"${{{{ needs.{_CONTEXT_JOB_ID}.outputs.pull-request }}}}",
        "level": "${{ inputs.level }}",
    }
    if default_level:
        with_["default-level"] = default_level
    job: dict[str, Any] = {}
    if lane == EXECUTION_HPC_ATOS:
        with_["require-label"] = HPC_LABEL
    else:
        job["if"] = f"needs.{_CONTEXT_JOB_ID}.outputs.hpc-only != 'true'"
    return job | {
        "runs-on": SLIM_RUNNER,
        "permissions": {"pull-requests": "read"},
        "outputs": {
            "run": "${{ steps.gate.outputs.run }}",
            "depth": "${{ steps.gate.outputs.depth }}",
            "quarantined": "${{ steps.gate.outputs.quarantined }}",
        },
        "steps": [
            {
                "name": "Check the downstream-CI label",
                "id": "gate",
                "uses": "ecmwf/ci-infrastructure/actions/should-downstream-run@main",
                "with": with_,
            },
        ],
    }


def _validate_job() -> dict[str, Any]:
    """allow-unsafe-pr-checkout is safe only because nothing checked out is executed; never copy it.

    For a fork's pull request the head commit is the fork's, which actions/checkout refuses under
    workflow_run without it. The generator only parses the checked-out manifests and workflows, and
    `context` passes only a commit with an approved CI (fork) run.
    """
    return {
        "if": _SUCCESS_GATE,
        "runs-on": PACKAGE_RUNNER,
        "steps": [
            _reader_mint_step("*"),
            {
                "uses": "actions/checkout@v6",
                "with": {
                    "ref": _HEAD_SHA,
                    "token": "${{ steps.mint.outputs.token }}",
                    "persist-credentials": False,
                    "allow-unsafe-pr-checkout": True,
                },
            },
            {
                "uses": "ecmwf/ci-infrastructure/actions/validate-generated-workflows@main",
                "with": {"token": "${{ steps.mint.outputs.token }}"},
            },
        ],
    }


_RESOLVE_JOB_ID: Final = "resolve"
# Only well-formed pins of other repos: the commit under test is the context's, whatever the artifact says.
_START_PINS_SCRIPT: Final = """\
set -euo pipefail
pins="${GITHUB_REPOSITORY}@${HEAD_SHA}"
dir="${RUNNER_TEMP}/resolved-pins"
if [ -n "${CI_RUN_ID}" ] && gh run download "${CI_RUN_ID}" --repo "${GITHUB_REPOSITORY}" \\
     --name resolved-pins --dir "$dir" 2>/dev/null; then
  while read -r pin; do
    if [[ "$pin" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$ ]] && [[ "$pin" != "${GITHUB_REPOSITORY}@"* ]]; then
      pins="$pins $pin"
    fi
  done < <(tr ' ' '\\n' < "$dir/pins.txt")
  echo "Starting from the commits run ${CI_RUN_ID} resolved: $pins"
else
  echo "::notice::No resolved-pins artifact on CI run '${CI_RUN_ID}'; the other repos resolve at their branch tips."
fi
echo "PINS=$pins" >> "$GITHUB_ENV"
echo "EXPECTED=" >> "$GITHUB_ENV"
"""
_PINS: Final = f"${{{{ needs.{_RESOLVE_JOB_ID}.outputs.pins }}}}"
# Artifacts and the dep-tree sidecars resolve-deps records beside them.
_RESOLVE_ENV: Final = {
    "ARTIFACT_S3_ENDPOINT": "${{ secrets.ARTIFACT_S3_ENDPOINT }}",
    "ARTIFACT_S3_BUCKET": "${{ secrets.ARTIFACT_S3_BUCKET }}",
    "AWS_ACCESS_KEY_ID": "${{ secrets.AWS_ACCESS_KEY_ID }}",
    "AWS_SECRET_ACCESS_KEY": "${{ secrets.AWS_SECRET_ACCESS_KEY }}",
}


def _orchestrator_resolve_job(
    consumers: Sequence[tuple[Manifest, str, int]], repos: Sequence[str], *, lane: Execution
) -> dict[str, Any]:
    """Every called consumer resolved once, upstream first, against one set of commits.

    The pins start from the commits the upstream's CI resolved (its `resolved-pins` artifact), and each
    consumer is pinned to the commits the ones before it resolved, and takes the artifacts they publish
    as on their way, so a merge since that CI resolved cannot change the tree between them.
    A consumer that fails to resolve here resolves in its own run and reports the error there.
    Dispatched consumers get the pins only.
    """
    steps: list[Step] = [
        _resolver_mint_step(repos),
        {
            "name": "Pin the commits the upstream's CI resolved",
            "env": {
                "GH_TOKEN": "${{ steps.mint.outputs.token }}",
                "HEAD_SHA": _HEAD_SHA,
                "CI_RUN_ID": f"${{{{ needs.{_CONTEXT_JOB_ID}.outputs.ci-run-id }}}}",
            },
            "run": _START_PINS_SCRIPT,
        },
    ]
    outputs: dict[str, str] = {}
    for cm, cref, level in consumers:
        seg = _id_segment(cm.package_name)
        run_it = f"({_GATE_DEPTH} == 'all' || {_GATE_DEPTH} >= {level})"
        path = f".downstream/{cm.package_name}"
        steps += [
            {
                "id": f"pick-{seg}",
                "if": run_it,
                "uses": "ecmwf/ci-infrastructure/actions/pick-ref@main",
                "with": {
                    "repo": cm.repo,
                    "try-branch": _HEAD_BRANCH,
                    "fallback-ref": cref,
                    "token": "${{ steps.mint.outputs.token }}",
                },
            },
            {
                "if": run_it,
                "uses": "actions/checkout@v6",
                "with": {
                    "repository": cm.repo,
                    "ref": f"${{{{ steps.pick-{seg}.outputs.ref }}}}",
                    "token": "${{ steps.mint.outputs.token }}",
                    "persist-credentials": False,
                    "path": path,
                    "sparse-checkout": ".ci",
                },
            },
            {
                "name": f"Resolve {cm.package_name}",
                "id": f"r-{seg}",
                "if": run_it,
                "continue-on-error": True,
                "uses": "ecmwf/ci-infrastructure/actions/resolve-deps@main",
                "with": {
                    "manifest": f"{path}/.ci/manifest.toml",
                    "current-branch": f"${{{{ steps.pick-{seg}.outputs.ref }}}}",
                    "pin": "${{ env.PINS }}",
                    "expected-artifacts": "${{ env.EXPECTED }}",
                    "matrix": ",".join(_runnable_kinds(cm, lane)),
                    "token": "${{ steps.mint.outputs.token }}",
                    "rebuild-missing": "true",
                },
            },
            {
                "name": f"Carry {cm.package_name}'s commits to the next consumer",
                "if": f"steps.r-{seg}.outcome == 'success'",
                "env": {
                    "R_PINS": f"${{{{ steps.r-{seg}.outputs.pins }}}}",
                    "R_ARTIFACTS": f"${{{{ steps.r-{seg}.outputs.artifacts }}}}",
                },
                "run": (
                    'echo "PINS=${R_PINS}" >> "$GITHUB_ENV"\n'
                    'echo "EXPECTED=${EXPECTED} ${R_ARTIFACTS}" >> "$GITHUB_ENV"'
                ),
            },
        ]
        # Empty unless it resolved: the consumer then resolves itself.
        outputs[seg] = f"${{{{ steps.r-{seg}.outcome == 'success' && steps.r-{seg}.outputs.json || '' }}}}"
        outputs[f"{seg}-ref"] = f"${{{{ steps.r-{seg}.outcome == 'success' && steps.r-{seg}.outputs.own-sha || '' }}}}"
    steps.append({"id": "pins", "run": 'echo "pins=${PINS}" >> "$GITHUB_OUTPUT"'})
    outputs["pins"] = "${{ steps.pins.outputs.pins }}"
    plan_env = {
        f"PLANS_{n}": f"${{{{ steps.r-{_id_segment(cm.package_name)}.outputs.dispatch-plans || '[]' }}}}"
        for n, (cm, _, _) in enumerate(consumers)
    }
    steps.append(
        {
            "id": "plans",
            "env": plan_env,
            "run": (
                "plans=$(printf '%s\\n' " + " ".join(f'"${{{k}}}"' for k in plan_env) + " | jq -cs 'add // []')\n"
                'echo "dispatch-plans=${plans}" >> "$GITHUB_OUTPUT"'
            ),
        }
    )
    outputs["dispatch-plans"] = "${{ steps.plans.outputs.dispatch-plans }}"
    return {
        "if": _SUCCESS_GATE,
        "needs": ["validate"],
        "runs-on": PACKAGE_RUNNER,
        "env": dict(_RESOLVE_ENV),
        "outputs": outputs,
        "steps": steps,
    }


def _consumer_inputs(cref: str, from_jobs: Sequence[str]) -> dict[str, str]:
    return {
        "from-repo": "${{ github.repository }}",
        "from-sha": _HEAD_SHA,
        "from-jobs": json.dumps(sorted(from_jobs), separators=(",", ":")),
        "branch": _HEAD_BRANCH,
        "fallback-ref": cref,
        "pin": _PINS,
    }


def _orchestrator_job(
    cpkg: str,
    crepo: str,
    cref: str,
    from_jobs: Sequence[str],
    dep_job_ids: Sequence[str],
    *,
    lane: Execution,
) -> dict[str, Any]:
    seg = _id_segment(cpkg)
    # rebuild-producers is skipped when nothing is missing; everything else must have succeeded.
    succeeded = " && ".join(f"needs['{j}'].result == 'success'" for j in ["validate", _RESOLVE_JOB_ID, *dep_job_ids])
    return {
        "name": cpkg,
        "needs": ["validate", _RESOLVE_JOB_ID, REBUILD_JOB_ID, *dep_job_ids],
        "if": f"${{{{ !cancelled() && !failure() && {succeeded} }}}}",
        "uses": f"{crepo}/.github/workflows/cross-repo-trigger{lane_suffix(lane)}.yml@{cref}",
        "permissions": dict(_CROSS_REPO_TRIGGER_PERMISSIONS),
        "with": {
            **_consumer_inputs(cref, from_jobs),
            "resolved": f"${{{{ needs.{_RESOLVE_JOB_ID}.outputs.{seg} }}}}",
            "resolved-ref": f"${{{{ needs.{_RESOLVE_JOB_ID}.outputs.{seg}-ref }}}}",
        },
        "secrets": "inherit",
    }


def _orchestrator_dispatch_job(
    cpkg: str,
    crepo: str,
    cref: str,
    from_jobs: Sequence[str],
    dep_job_ids: Sequence[str],
    *,
    lane: Execution,
) -> dict[str, Any]:
    dispatch_with: dict[str, Any] = {"consumer-repo": crepo}
    if lane == EXECUTION_HPC_ATOS:
        dispatch_with["workflow-file"] = f"cross-repo-trigger{lane_suffix(lane)}.yml"
    dispatch_with["ref"] = cref
    dispatch_with.update(_consumer_inputs(cref, from_jobs))
    dispatch_with.update(
        {
            "token": "${{ steps.mint.outputs.token }}",
            "artifact-names": "",
            "wait-for-run-conclusion": "true",
        }
    )
    return {
        "name": cpkg,
        "needs": ["validate", _RESOLVE_JOB_ID, *dep_job_ids],
        "runs-on": SLIM_RUNNER,
        "steps": [
            {
                "id": "mint",
                "uses": "ecmwf/ci-infrastructure/actions/mint-token@main",
                "with": {
                    "client-id": "${{ vars.CI_DISPATCHER_APP_CLIENT_ID }}",
                    "private-key": "${{ secrets.CI_DISPATCHER_APP_PRIVATE_KEY }}",
                    "repositories": crepo.split("/", 1)[1],
                    "permissions": "actions:write",
                },
            },
            {
                "name": f"Dispatch {cpkg} (private consumer)",
                "uses": "ecmwf/ci-infrastructure/actions/dispatch-and-wait@main",
                "with": dispatch_with,
            },
        ],
    }


def _in_lane_kinds(
    consumer: Manifest, orig_keys: Collection[str], by_pkg: Mapping[str, Manifest], *, lane: Execution
) -> list[str]:
    """The consumer's `lane` kinds an upstream change to any of `orig_keys` rebuilds."""
    return [
        kind
        for kind, mk in consumer.matrices.items()
        if TRIGGER_UPSTREAM_CHANGE in mk.triggers
        and mk.execution == lane
        and any(f"{r.package}/{r.kind}" in orig_keys for r in transitive_cross_repo_needs(consumer, kind, by_pkg))
    ]


def _check_orchestrator_caps(
    m: Manifest,
    origins: Mapping[str, set[str]],
    by_pkg: Mapping[str, Manifest],
    *,
    lane: Execution,
) -> None:
    estimated_jobs = 4  # validate + report-start + report-result + report-ci-failure
    distinct_consumers = set(origins)
    for cpkg, orig_keys in origins.items():
        cmanifest = by_pkg[cpkg]
        estimated_jobs += 2  # caller job + resolve
        for ckind in _in_lane_kinds(cmanifest, orig_keys, by_pkg, lane=lane):
            estimated_jobs += max(1, len(cmanifest.matrices[ckind].legs))

    if estimated_jobs > ORCHESTRATOR_MAX_TOTAL_JOBS:
        raise SchemaError(
            f"{m.path}: orchestrator for {m.package_name} would expand to ~{estimated_jobs} jobs, "
            f"exceeding the safety limit of {ORCHESTRATOR_MAX_TOTAL_JOBS} (GHA hard cap is 256 "
            f"jobs per workflow run). Reduce matrix density or split via tiered fan-out."
        )

    if len(distinct_consumers) > ORCHESTRATOR_MAX_REUSABLE_WORKFLOWS:
        raise SchemaError(
            f"{m.path}: orchestrator for {m.package_name} would call {len(distinct_consumers)} distinct "
            f"reusable workflows, exceeding GHA's limit of {ORCHESTRATOR_MAX_REUSABLE_WORKFLOWS} reusable "
            f"workflows callable from one top-level workflow run. Split the fan-out into tiers."
        )


_FETCH_DEPTH_CAP: Final = 8


def _local_sibling_layer(
    layer: Sequence[tuple[str, str]],
    sibling_root: Path,
    manifest_path: str,
) -> dict[tuple[str, str], tuple[str | None, bool]]:
    """fetch_manifests_layer from the working trees under `sibling_root`; refs are ignored."""
    out: dict[tuple[str, str], tuple[str | None, bool]] = {}
    for repo, ref in layer:
        candidate = sibling_root / repo.split("/")[-1] / manifest_path
        out[(repo, ref)] = (candidate.read_text() if candidate.is_file() else None, False)
    return out


def _fetch_sibling_manifests(
    local: Manifest,
    token: str | None,
    manifest_path: str,
    sibling_root: Path | None = None,
) -> list[Manifest]:
    """`local` first, then every manifest reachable via deps and triggers.

    A missing trigger target is skipped with a warning: it may not be on that ref yet, or, under
    `sibling_root` (the regenerator's clones of the rolled-out repos), not rolled out yet, so it has no
    jobs to contribute. A missing dep under `sibling_root` is an error.
    """

    def neighbours(m: Manifest) -> list[tuple[str, str]]:
        return [(d.repo, "HEAD") for d in m.deps] + [(t.repo, t.ref or "HEAD") for t in m.triggers]

    seen: dict[str, Manifest] = {local.repo: local}
    missing: set[str] = set()
    dep_repos: set[str] = {d.repo for d in local.deps}
    queue = neighbours(local)

    for _ in range(_FETCH_DEPTH_CAP):
        layer = [(r, ref) for (r, ref) in queue if r not in seen]
        if not layer:
            break
        if sibling_root is not None:
            results = _local_sibling_layer(layer, sibling_root, manifest_path)
        else:
            results = fetch_manifests_layer(layer, sync_branch=None, token=token, manifest_path=manifest_path)
        next_q: list[tuple[str, str]] = []
        for (repo, ref), (text, _sync) in results.items():
            if text is None:
                missing.add(repo)
                continue
            m = parse_manifest_text(text, Path(f"github://{repo}@{ref}/{manifest_path}"))
            seen[repo] = m
            dep_repos.update(d.repo for d in m.deps)
            next_q.extend(neighbours(m))
        queue = next_q

    missing_deps = sorted(missing & dep_repos)
    if sibling_root is not None and missing_deps:
        raise CIError(
            f"no {manifest_path} under {sibling_root} for: {', '.join(missing_deps)}. "
            "--sibling-root must hold a clone of every repo reachable via deps."
        )

    # An unreadable trigger target silently shrinks the fan-out; warn.
    unresolved = sorted(missing - dep_repos)
    if sibling_root is not None:
        hint = f"Check the repo name; otherwise it is not rolled out yet (no clone under {sibling_root})."
    else:
        hint = (
            "Check the repo name; if the manifest simply is not on that ref yet (a coordinated change "
            "still on branches), pass --sibling-root <dir> to read the sibling clones instead."
        )
    for repo in unresolved:
        print(
            f"::warning::[[trigger-downstream]] target {repo} has no readable {manifest_path} at the ref "
            f"it declares, so it contributes no jobs to this repo's orchestrator. {hint}",
            file=sys.stderr,
        )

    return [local] + sorted((m for m in seen.values() if m.repo != local.repo), key=lambda m: m.repo)


@dataclass(frozen=True)
class Change:
    action: Literal["delete", "update", "create"]
    path: Path
    where: Sequence[str] = ()  # where the parsed documents disagree

    def render(self) -> str:
        lines = [f"  - [{self.action}] {self.path}"]
        lines += [f"      {w}" for w in self.where]
        return "\n".join(lines)


_MAX_DIFF_LOCATIONS: Final = 6


def _yaml_diff_locations(rendered: Any, checked_in: Any, path: str = "") -> list[str]:
    label = path or "<root>"
    if type(rendered) is not type(checked_in):
        return [f"{label}: {type(rendered).__name__} vs {type(checked_in).__name__}"]
    out: list[str] = []
    if isinstance(rendered, dict):
        for key in sorted(set(rendered) | set(checked_in), key=str):
            if key not in checked_in:
                out.append(f"{path}.{key}: only in the rendered output")
            elif key not in rendered:
                out.append(f"{path}.{key}: only in the checked-in file")
            else:
                out += _yaml_diff_locations(rendered[key], checked_in[key], f"{path}.{key}")
            if len(out) >= _MAX_DIFF_LOCATIONS:
                break
    elif isinstance(rendered, list):
        if len(rendered) != len(checked_in):
            out.append(f"{label}: {len(rendered)} entries rendered, {len(checked_in)} checked in")
        for i, (a, b) in enumerate(zip(rendered, checked_in)):
            out += _yaml_diff_locations(a, b, f"{path}[{i}]")
            if len(out) >= _MAX_DIFF_LOCATIONS:
                break
    elif rendered != checked_in:
        out.append(f"{label}: {rendered!r} rendered, {checked_in!r} checked in")
    return out[:_MAX_DIFF_LOCATIONS]


def _write_or_check_path(out: Path, content: str | None, check: bool) -> tuple[bool, list[str]]:
    """Write, delete (`content=None`) or --check one file; returns (changed, where)."""
    existing = out.read_text() if out.exists() else None
    if content is None:
        if existing is None:
            return False, []
        if not check:
            out.unlink()
        return True, []
    if existing == content:
        return False, []
    if check:
        if existing is None:
            return True, []
        try:
            rendered_doc, existing_doc = _parse_workflow(content), _parse_workflow(existing)
        except yaml.YAMLError as exc:
            return True, [f"cannot parse the checked-in file: {str(exc).splitlines()[0]}"]
        if rendered_doc == existing_doc:
            return False, []
        return True, _yaml_diff_locations(rendered_doc, existing_doc)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(content)
    return True, []


@click.command(help=__doc__)
@click.option(
    "--manifest-path",
    "manifest_path",
    default=".ci/manifest.toml",
    help="Path to this repo's manifest, also used for sibling manifests.",
)
@click.option(
    "--check",
    is_flag=True,
    help="Don't write; report any generated file that is stale.",
)
@click.option(
    "--fail-on-drift",
    "fail_on_drift",
    is_flag=True,
    help="With --check, exit 1 on drift instead of only warning.",
)
@click.option(
    "--sibling-root",
    "sibling_root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=None,
    help="Read sibling manifests from clones under <root>/<repo-name> instead of GitHub, "
    "for a coordinated change still on branches. Every repo reachable via deps and triggers needs a clone there.",
)
@click.option(
    "--print-ci-yml",
    "print_ci_yml",
    is_flag=True,
    help="Write nothing; print the ci.yml this manifest generates, e.g. to start a custom one from.",
)
def main(manifest_path: str, check: bool, fail_on_drift: bool, sibling_root: Path | None, print_ci_yml: bool) -> None:
    _run(manifest_path, check, sibling_root, fail_on_drift=fail_on_drift, print_ci_yml=print_ci_yml)


def _run(
    manifest_path: str,
    check: bool,
    sibling_root: Path | None = None,
    *,
    fail_on_drift: bool = False,
    print_ci_yml: bool = False,
) -> None:
    if fail_on_drift and not check:
        raise CIError(
            "--fail-on-drift only applies with --check; without it, drift is written away rather than reported"
        )
    local_manifest_path = Path(manifest_path)
    if not local_manifest_path.is_file():
        raise CIError(f"no manifest found at {local_manifest_path}")

    try:
        local = parse_manifest(local_manifest_path)
        validate_job_templates(local)
        # No env token is fine: gh falls back to its own auth.
        manifests = _fetch_sibling_manifests(local, select_token(), manifest_path, sibling_root)
        derive_cross_repo_needs(manifests)
        validate_graph(manifests)
        closures = compute_transitive_consumers(manifests)
        by_pkg = {m.package_name: m for m in manifests}
        by_repo = {m.repo: m for m in manifests}
        if print_ci_yml:
            from .ci_yml import render_ci_workflow

            click.echo(render_ci_workflow(local, by_repo), nl=False)
            return
        # Siblings only feed validation and the closure; render the local repo alone.
        changed = _render_one_repo(local, by_pkg, by_repo, closures, check)
    except SchemaError as e:
        raise CIError(str(e)) from e

    _report(changed, check, manifest_path, fail_on_drift=fail_on_drift)


def _render_one_repo(
    m: Manifest,
    by_pkg: Mapping[str, Manifest],
    by_repo: Mapping[str, Manifest],
    closures: Mapping[str, dict[str, dict[str, list[str]]]],
    check: bool,
) -> list[Change]:
    changed: list[Change] = []
    wf_dir = m.repo_root / ".github" / "workflows"

    rendered: list[tuple[str, str | None]] = [(FORK_CI_WORKFLOW, render_fork_workflow(m))]
    lanes: dict[Execution, str] = {}
    for lane in (EXECUTION_RUNNER, EXECUTION_HPC_ATOS):
        suffix = lane_suffix(lane)
        orchestrator = render_orchestrator_workflow(m, by_pkg, by_repo, closures, lane=lane)
        rendered += [
            (f"cross-repo-trigger{suffix}.yml", render_workflow(m, by_pkg, lane=lane)),
            (f"trigger-downstream{suffix}.yml", orchestrator),
        ]
        if orchestrator is not None:
            lanes[lane] = f"trigger-downstream{suffix}.yml"
    rendered.append((LABEL_GATE_WORKFLOW, render_label_gate_workflow(m, lanes)))
    rendered.append((HPC_LABEL_WORKFLOW, render_hpc_label_workflow(m)))
    rendered.append((SYNC_BRANCH_WORKFLOW, render_sync_branch_workflow(m)))
    rendered.append((RETRY_NIGHTLY_WORKFLOW, render_retry_nightly_workflow(m)))
    if m.ci_yml == CI_YML_GENERATED:
        from .ci_yml import CI_YML, render_ci_workflow

        rendered.append((CI_YML, render_ci_workflow(m, by_repo)))
    for basename, content in rendered:
        path = wf_dir / basename
        existed = path.exists()
        needed, where = _write_or_check_path(path, content, check)
        if needed:
            if content is None:
                changed.append(Change("delete", path, where))
            else:
                changed.append(Change("update" if existed else "create", path, where))

    return changed


def render_fork_workflow(m: Manifest) -> str | None:
    """`ci.yml` again for an approved fork pull request, with the base repo's secrets; None without the opt-in."""
    if not m.fork_pull_requests:
        return None
    doc: dict[str, Any] = {
        "name": FORK_CI_NAME,
        # The run itself carries the base branch's commit; resolve-dispatch-context reads these back.
        "run-name": FORK_CI_RUN_NAME,
        # pull_request_target: the workflow files are the base branch's, never the fork's.
        "on": {"pull_request_target": {"types": ["opened", "synchronize", "reopened"]}},
        # statuses: ci.yml's ci-result job posts the required `ci-result` onto the fork's commit.
        "permissions": {"contents": "read", "pull-requests": "read", "statuses": "write"},
        "jobs": {
            "ci": {
                # Fails at ci.yml's gate until a maintainer re-runs it, approving its commit.
                "if": "github.event.pull_request.head.repo.full_name != github.repository",
                "uses": "./.github/workflows/ci.yml",
                "secrets": "inherit",
            }
        },
    }
    return _render_doc(m, doc)


def render_label_gate_workflow(m: Manifest, lanes: Mapping[Execution, str]) -> str:
    """The label decision on the lanes' required `downstream/<lane>` statuses; a level label dispatches the lanes.

    Every lane's status is posted, so the required checks are the same whatever the repo's consumers.
    """
    decision: Step = {"uses": "ecmwf/ci-infrastructure/actions/post-downstream-decision@main", "with": {}}
    if m.downstream_default and lanes:
        decision["with"]["default-level"] = m.downstream_default
    if runner_lanes := [lane for lane in lanes if lane != EXECUTION_HPC_ATOS]:
        decision["with"]["contexts"] = " ".join(_status_context(lane) for lane in runner_lanes)
    if EXECUTION_HPC_ATOS in lanes:
        decision["with"]["hpc-contexts"] = _status_context(EXECUTION_HPC_ATOS)
    if idle := [lane for lane in (EXECUTION_RUNNER, EXECUTION_HPC_ATOS) if lane not in lanes]:
        decision["with"]["no-consumers"] = " ".join(_status_context(lane) for lane in idle)
    steps = [decision]
    if lanes:
        # The dispatched run looks up the commit's CI itself, and waits for nothing.
        dispatch: Step = {
            "uses": "ecmwf/ci-infrastructure/actions/dispatch-downstream@main",
            "with": {"workflows": " ".join(lanes.values())},
        }
        if m.downstream_default:
            dispatch["with"]["default-level"] = m.downstream_default
        steps.append(dispatch)
    doc: dict[str, Any] = {
        "name": "[PR] Downstream-CI label gate",
        # Payload only, so pull_request_target is safe; its base-branch workflow and write token
        # mean a pull request cannot post its own decision, and a fork's gets posted at all.
        "on": {"pull_request_target": {"types": ["opened", "reopened", "synchronize", "labeled", "unlabeled"]}},
        "permissions": {"statuses": "write", **({"actions": "write"} if lanes else {})},
        "jobs": {"gate": {"runs-on": SLIM_RUNNER, "steps": steps}},
    }
    return _render_doc(m, doc)


def render_hpc_label_workflow(m: Manifest) -> str | None:
    """Re-run CI's skipped HPC legs once run-hpc-ci is set, and keep ci-result/hpc-atos in line with the labels.

    A label set while CI runs is acted on at its completion. None without HPC legs.
    """
    if not any(mk.execution == EXECUTION_HPC_ATOS for mk in m.matrices.values()):
        return None
    with_: dict[str, str] = {
        "client-id": "${{ vars.CI_DISPATCHER_APP_CLIENT_ID }}",
        "app-private-key": "${{ secrets.CI_DISPATCHER_APP_PRIVATE_KEY }}",
        "enabled": HPC_ENABLED,
    }
    if m.fork_pull_requests:
        with_["fork-ci-workflow"] = FORK_CI_WORKFLOW
    hpc_labels = f'fromJSON(\'["{HPC_LABEL}", "{HPC_OPT_OUT_LABEL}"]\')'
    doc: dict[str, Any] = {
        "name": "[PR] HPC-CI label gate",
        # Payload and API only, so pull_request_target is safe.
        "on": {
            "pull_request_target": {"types": ["labeled", "unlabeled"]},
            "workflow_run": {
                "workflows": ["CI", FORK_CI_NAME] if m.fork_pull_requests else ["CI"],
                "types": ["completed"],
            },
        },
        "permissions": {"statuses": "write", "actions": "read", "pull-requests": "read"},
        "concurrency": {
            "group": "pr-label-hpc-ci-${{ github.event.pull_request.number || github.event.workflow_run.head_sha }}",
        },
        "jobs": {
            "gate": {
                "if": (
                    "github.event_name == 'workflow_run' && github.event.workflow_run.event != 'push' "
                    "&& github.event.workflow_run.event != 'schedule' "
                    f"|| contains({hpc_labels}, github.event.label.name)"
                ),
                "runs-on": SLIM_RUNNER,
                "steps": [{"uses": "ecmwf/ci-infrastructure/actions/hpc-label-decision@main", "with": with_}],
            }
        },
    }
    return _render_doc(m, doc)


def render_sync_branch_workflow(m: Manifest) -> str:
    """On a sync branch's pull request opening, reopening or closing, rewrite the list in all of them."""
    on_sync_branch = " || ".join(f"startsWith(github.head_ref, '{p}')" for p in SYNC_BRANCH_PREFIXES)
    doc: dict[str, Any] = {
        "name": "[PR] Sync-branch pull requests",
        # Payload only, so pull_request_target is safe. Not `edited`: the job's own edits would re-trigger it.
        "on": {"pull_request_target": {"types": ["opened", "reopened", "closed"]}},
        "permissions": {},
        "jobs": {
            "list": {
                "if": f"({on_sync_branch}) && github.event.pull_request.head.repo.full_name == github.repository",
                "runs-on": SLIM_RUNNER,
                "steps": [
                    {
                        "uses": "ecmwf/ci-infrastructure/actions/sync-branch-prs@main",
                        "with": {
                            "client-id": "${{ vars.CI_SYNCED_PR_LINKS_APP_CLIENT_ID }}",
                            "app-private-key": "${{ secrets.CI_SYNCED_PR_LINKS_APP_PRIVATE_KEY }}",
                        },
                    }
                ],
            }
        },
    }
    return _render_doc(m, doc)


def render_retry_nightly_workflow(m: Manifest) -> str:
    """Re-run the failed jobs of a scheduled CI run, up to NIGHTLY_RETRIES times."""
    doc: dict[str, Any] = {
        "name": "[Nightly] Retry failed CI",
        "on": {"workflow_run": {"workflows": ["CI"], "types": ["completed"]}},
        "permissions": {"contents": "read"},
        "jobs": {
            "retry": {
                "if": (
                    "github.event.workflow_run.event == 'schedule' "
                    "&& github.event.workflow_run.conclusion == 'failure' "
                    f"&& github.event.workflow_run.run_attempt <= {NIGHTLY_RETRIES}"
                ),
                "runs-on": SLIM_RUNNER,
                "steps": [
                    {
                        "uses": "ecmwf/ci-infrastructure/actions/retry-scheduled-run@main",
                        "with": {
                            "client-id": "${{ vars.CI_DISPATCHER_APP_CLIENT_ID }}",
                            "app-private-key": "${{ secrets.CI_DISPATCHER_APP_PRIVATE_KEY }}",
                        },
                    }
                ],
            }
        },
    }
    return _render_doc(m, doc)


def _regen_command(manifest_path: str) -> str:
    parts: list[str] = ["ci-infrastructure-generate"]
    if manifest_path != ".ci/manifest.toml":
        parts += ["--manifest-path", manifest_path]
    return shlex.join(parts)


def _drift_message(changed: Sequence[Change], manifest_path: str, *, fatal: bool) -> str:
    stale = "\n".join(c.render() for c in changed)
    tail = (
        ""
        if fatal
        else "\nThis is a warning. Set fail-on-drift on the validate-generated-workflows\n"
        "action (or pass --fail-on-drift) to make it a failure.\n"
    )
    return (
        "generated files are out of date:\n"
        f"{stale}\n"
        "\n"
        "To regenerate, run from this repo (drops --check, writes in place):\n"
        "\n"
        "  gh auth login        # only needed if 'gh' isn't already authenticated\n"
        f"  {_regen_command(manifest_path)}\n"
        "\n"
        "ci-infrastructure-generate is installed by `pip install ci-infrastructure`\n"
        "(https://github.com/ecmwf/ci-infrastructure); inside a job the composite\n"
        'actions expose it as "$CI_INFRASTRUCTURE_PYTHON" -m ci_infrastructure.generate_downstream_ci.\n'
        "Then commit the regenerated files alongside your manifest changes.\n" + tail
    )


def _report(changed: Sequence[Change], check: bool, manifest_path: str, *, fail_on_drift: bool) -> None:
    """Drift is a warning by default: one repo regenerated without its sibling must not block every consumer."""
    if not check:
        for c in changed:
            print(f"{c.action} {c.path}")
        return
    if not changed:
        return
    message = _drift_message(changed, manifest_path, fatal=fail_on_drift)
    if fail_on_drift:
        raise CIError(message)
    # A workflow command only covers its first line.
    head, _, rest = message.partition("\n")
    print(f"::warning::{head}", file=sys.stderr)
    if rest:
        print(rest, file=sys.stderr)


if __name__ == "__main__":
    main()
