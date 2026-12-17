# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Hold a CD v3 release workflow (`.github/workflows/cd-v3.yml`) to the shape that keeps credentials safe.

Experimental; see docs/configuring/releases.rst. The release gate runs the same check on the
workflow file of the commit it releases, so the rules hold in CI, not only in pre-commit.

A publish job is one that runs a publish action (upload-nexus, publish-conda, hpc-promote,
hpc-sync-tag); only
it holds a publish credential. It needs no GitHub environment.

- I1: runs on tag pushes, pushes of `cd-rehearsal/` branches (rehearsals), `pull_request: [labeled]`,
  `workflow_dispatch` or `schedule` only.
- I2: workflow permissions at most `contents: read`.
- I3: a `concurrency` group on the ref, never cancelled in progress.
- I4: no `secrets: inherit`, no workflow `env`, nothing of the CI caches (AWS_*, ARTIFACT_S3_*, SCCACHE_*);
  build-on-hpc only with `publish: archive`, which never touches the artifact store.
- I5: a secret outside the CI allowlist only in a publish job; in the release gate's job also a
  test Nexus URL secret (`NEXUS_TEST_REPO_URL_*`, a URL, not a credential), and the test Nexus
  credential `NEXUS_TEST_REPO_UPLOAD_TOKEN` only as the release-gate step's `env: NEXUS_AUTH`
  (it authenticates the probe: the repositories are private). Outside a publish job, `secrets`
  only by a literal name.
- I6: a publish job runs no `run:` step, checks out nothing, builds nothing; uses only
  artifact transfer and the publish actions; on an ECMWF runner, in an ECCR container; sets no
  `env` that changes process startup (LD_*, BASH_ENV, PATH, PYTHON*, GIT_*, ...), in the job, a
  step or `container.env`, and no `container.options`, `container.volumes` or `services`; downloads only
  this run's artifacts (no `run-id`, `repository`, `github-token`). `environment:` is ignored.
- I7: a publish job needs every build and test job, and runs exactly
  `if: ${{ !cancelled() && needs.gate.outputs.publish == 'true' && !contains(needs.*.result, 'failure') }}`.
  Its `name`, if any, does not use `matrix`: GitHub cannot evaluate it for a skipped job.
- I8: no `${{ }}` inside a `run:` script; pass values through `env`.
- I9: one ref for every ci-infrastructure action, a commit SHA unless allowed (`--allow-ref`);
  every other action pinned by commit SHA.
- I10: every job but `ci-approval` needs it directly; every job but those two needs `gate` directly.
- I11: the release gate's job, which holds the Nexus credential, is held to the publish job's
  hardening where it fits: no `run:` step; only actions/checkout (with `persist-credentials: false`)
  and release-gate; on an ECMWF runner, in an ECCR container if any; no `env` that changes process
  startup (job, step or `container.env`), no `container.options`, `container.volumes` or `services`.
  Builds and tests stay in other jobs, which never see the credential.
- I12: the deployer's image (`private-ci-images-atos-deployer/`, which can write the production
  module tree) is the container of a publish job only; its pull secret is no CI secret, so I5
  keeps that out of every other job too.
- I13: each output of the release gate's job is the release-gate step's output of that name.
- I14: bundle-sources and bundle-unpack take `projects: ${{ needs.gate.outputs.bundle }}`, the commits the
  gate resolved; where they are used, build-on-hpc builds what the job's bundle-unpack step unpacked.
- Every `actions/upload-artifact` sets `overwrite: true`, so re-running a job can replace its upload.

Imports only click and yaml (and the stdlib-only release.detect), so the pre-commit hook needs nothing else.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, Final

import click
import yaml

from .release.detect import REHEARSAL_BRANCH_PREFIX

GATE_JOB: Final = "ci-approval"
RELEASE_GATE_JOB: Final = "gate"
#: Not a build or test job: it summarises, and runs after the publish jobs.
RECORD_JOB: Final = "record"

CI_INFRA: Final = "ecmwf/ci-infrastructure/"
APPROVAL_ACTION: Final = "ecmwf/ci-infrastructure/actions/require-ci-approval"
RELEASE_GATE_ACTION: Final = "ecmwf/ci-infrastructure/actions/release-gate"
BUNDLE_ACTIONS: Final = tuple(f"ecmwf/ci-infrastructure/actions/{a}" for a in ("bundle-sources", "bundle-unpack"))
BUNDLE_UNPACK: Final = "ecmwf/ci-infrastructure/actions/bundle-unpack"
BUNDLE_PROJECTS: Final = "needs.gate.outputs.bundle"
UPLOAD_ARTIFACT: Final = "actions/upload-artifact"
DOWNLOAD_ARTIFACT: Final = "actions/download-artifact"
CHECKOUT: Final = "actions/checkout"

#: What a publish job may run.
PUBLISH_JOB_ACTIONS: Final = (
    UPLOAD_ARTIFACT,
    DOWNLOAD_ARTIFACT,
    "ecmwf/ci-infrastructure/actions/upload-nexus",
    "ecmwf/ci-infrastructure/actions/publish-conda",
    "ecmwf/ci-infrastructure/actions/hpc-promote",
    "ecmwf/ci-infrastructure/actions/hpc-sync-tag",
)
#: Running one of these makes a job a publish job.
PUBLISH_ACTIONS: Final = PUBLISH_JOB_ACTIONS[2:]
#: Build the release; never next to a publish credential.
BUILD_ACTIONS: Final = (
    "ecmwf/ci-infrastructure/actions/run-job-script",
    "ecmwf/ci-infrastructure/actions/build-on-hpc",
    "ecmwf/ci-infrastructure/actions/release-source-deps",
)
BUILD_ON_HPC: Final = "ecmwf/ci-infrastructure/actions/build-on-hpc"
#: build-on-hpc's publish mode of a release: the job's archive, never the CI artifact store.
BUILD_ON_HPC_PUBLISH: Final = "archive"

#: `env` names a publish job may not set: they change how its processes start.
_STARTUP_ENV: Final = re.compile(
    r"^(BASH_ENV|ENV|LD_[A-Z0-9_]+|PATH|NODE_OPTIONS|NODE_PATH|PYTHON[A-Z0-9_]*|GIT_[A-Z0-9_]*"
    r"|PERL5OPT|PERL5LIB|PERLLIB|RUBYOPT|RUBYLIB)$",
    re.I,
)
#: download-artifact inputs that fetch from another run or repository; refused in a publish job.
_FOREIGN_DOWNLOAD_INPUTS: Final = ("run-id", "repository", "github-token")

PUBLISH_JOB_IF: Final = "!cancelled() && needs.gate.outputs.publish == 'true' && !contains(needs.*.result, 'failure')"

#: Secrets any job may name: the CI's own, not a publish credential.
SECRET_ALLOWLIST: Final = (
    re.compile(r"^GITHUB_TOKEN$"),
    re.compile(r"^HPC_CI_SSH_USER$"),
    re.compile(r"^ECCR_PULL_ROBOT_[A-Z0-9_]+$"),
    re.compile(r"^ECCR_PULL_ATOS_CITESTER_[A-Z0-9_]+$"),
    re.compile(r"^CI_PERMISSIONS_APP_[A-Z0-9_]+$"),
)
#: Secrets the release gate's job may name besides: test Nexus repository URLs (as v2 keeps them), not credentials.
GATE_SECRET_ALLOWLIST: Final = (re.compile(r"^NEXUS_TEST_REPO_URL_[A-Z0-9_]+$"),)
#: The credential the release gate's Nexus probe authenticates with, only as its step's `env` NEXUS_AUTH.
GATE_PROBE_SECRET: Final = "NEXUS_TEST_REPO_UPLOAD_TOKEN"
GATE_PROBE_ENV: Final = "NEXUS_AUTH"
#: What the release gate's job may run.
RELEASE_GATE_JOB_ACTIONS: Final = (CHECKOUT, RELEASE_GATE_ACTION)
_CACHE_NAMES: Final = re.compile(r"\b(AWS_[A-Z0-9_]*|ARTIFACT_S3_[A-Z0-9_]*|SCCACHE_[A-Z0-9_]*)")
_SECRET_REF: Final = re.compile(r"secrets\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)|secrets\[\s*'([^']+)'\s*\]")
_SECRETS_TOKEN: Final = re.compile(r"\bsecrets\b")
_MATRIX_REF: Final = re.compile(r"\$\{\{[^}]*\bmatrix\b")
_SHA_RE: Final = re.compile(r"^[0-9a-f]{40}$")
_ECMWF_RUNNER: Final = re.compile(r"^(arc-runner-[a-z0-9-]+|hpc-submit|hpc)$")
_TRUSTED_REGISTRY: Final = "eccr.ecmwf.int/"
#: Images that log in to the HPC as the deployer, who can write the production module tree.
DEPLOYER_IMAGES: Final = "eccr.ecmwf.int/private-ci-images-atos-deployer/"

_ALLOWED_TRIGGERS: Final = frozenset({"push", "pull_request", "workflow_dispatch", "schedule"})


def _strip_expr(s: str) -> str:
    s = s.strip()
    if s.startswith("${{") and s.endswith("}}"):
        s = s[3:-2].strip()
    return " ".join(s.split())


def _triggers(doc: dict[Any, Any]) -> Any:
    # YAML 1.1 reads a bare `on` key as True.
    return doc.get("on", doc.get(True))


def _needs(job: dict[str, Any]) -> list[str]:
    raw = job.get("needs")
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        return [n for n in raw if isinstance(n, str)]
    return []


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for s in job.get("steps") or [] if isinstance(s, dict)]


def _uses(step: dict[str, Any]) -> str:
    return str(step.get("uses") or "")


def _action(uses: str) -> str:
    return uses.split("@", 1)[0]


def _strings(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield str(k)
            yield from _strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from _strings(v)


def _is_publish_job(job: dict[str, Any]) -> bool:
    return any(_action(_uses(s)) in PUBLISH_ACTIONS for s in _steps(job))


def _is_release_gate_job(job: dict[str, Any]) -> bool:
    return any(_action(_uses(s)) == RELEASE_GATE_ACTION for s in _steps(job))


def _check_triggers(doc: dict[Any, Any]) -> list[str]:
    on = _triggers(doc)
    if isinstance(on, str):
        on = {on: None}
    elif isinstance(on, list):
        on = {t: None for t in on}
    if not isinstance(on, dict) or not on:
        return ["I1: the workflow needs explicit `on:` triggers"]
    out = []
    for name, body in on.items():
        if name not in _ALLOWED_TRIGGERS:
            out.append(
                f"I1: trigger {name!r} is not allowed (tag or {REHEARSAL_BRANCH_PREFIX} branch push, "
                "pull_request labeled, workflow_dispatch, schedule)"
            )
            continue
        body = body or {}
        if name == "push":
            if not _push_ok(body):
                out.append(
                    f"I1: `push` names `tags` (releases) and/or `branches` under {REHEARSAL_BRANCH_PREFIX} "
                    "(rehearsals), nothing else (no paths, no -ignore)"
                )
        elif name == "pull_request" and (not isinstance(body, dict) or body.get("types") != ["labeled"]):
            out.append("I1: `pull_request` must be `types: [labeled]` only")
    return out


def _push_ok(body: Any) -> bool:
    if not isinstance(body, dict) or set(body) - {"tags", "branches"}:
        return False
    if not body.get("tags") and not body.get("branches"):
        return False
    branches = body.get("branches")
    if branches is None:
        return True
    return isinstance(branches, list) and all(
        isinstance(b, str) and b.startswith(REHEARSAL_BRANCH_PREFIX) and len(b) > len(REHEARSAL_BRANCH_PREFIX)
        for b in branches
    )


def _check_permissions(doc: dict[Any, Any]) -> list[str]:
    perms = doc.get("permissions")
    if not isinstance(perms, dict) or any(k != "contents" or v != "read" for k, v in perms.items()):
        return [f"I2: workflow permissions must be at most `contents: read`, got {perms!r}"]
    return []


def _check_concurrency(doc: dict[Any, Any]) -> list[str]:
    c = doc.get("concurrency")
    if not isinstance(c, dict) or "github.ref" not in str(c.get("group", "")):
        return ["I3: a `concurrency` group on the ref (`github.ref`) is required"]
    if c.get("cancel-in-progress") is not False:
        return ["I3: `cancel-in-progress: false` is required: a half-published release must not be cancelled"]
    return []


def _check_inherit_env_caches(doc: dict[Any, Any], jobs: dict[str, dict[str, Any]]) -> list[str]:
    out = []
    if "env" in doc:
        out.append("I4: no workflow-level `env`: it reaches every job")
    for name, job in jobs.items():
        if job.get("secrets") == "inherit":
            out.append(f"I4: job {name!r}: no `secrets: inherit`")
    hits = sorted({m.group(1) for s in _strings(doc) for m in _CACHE_NAMES.finditer(s)})
    if hits:
        out.append(f"I4: no CI cache or artifact store in a release: {hits}")
    for name, job in jobs.items():
        for i, step in enumerate(_steps(job)):
            publish = (step.get("with") or {}).get("publish") if isinstance(step.get("with"), dict) else None
            if _action(_uses(step)) == BUILD_ON_HPC and publish != BUILD_ON_HPC_PUBLISH:
                out.append(
                    f"I4: job {name!r} step {i + 1}: build-on-hpc must set `publish: {BUILD_ON_HPC_PUBLISH}` "
                    "(the release archive; any other mode uses the CI artifact store)"
                )
    return out


def _secrets_of(job: dict[str, Any]) -> set[str]:
    return {m.group(1) or m.group(2) for s in _strings(job) for m in _SECRET_REF.finditer(s)}


def _without_probe_auth(job: dict[str, Any]) -> tuple[dict[str, Any], list[Any]]:
    """The job without its release-gate steps' `env: NEXUS_AUTH`, and those values."""
    steps, values = [], []
    for step in job.get("steps") or []:
        env = step.get("env") if isinstance(step, dict) else None
        if isinstance(env, dict) and GATE_PROBE_ENV in env and _action(_uses(step)) == RELEASE_GATE_ACTION:
            values.append(env[GATE_PROBE_ENV])
            step = {**step, "env": {k: v for k, v in env.items() if k != GATE_PROBE_ENV}}
        steps.append(step)
    return {**job, "steps": steps}, values


def _check_secrets(jobs: dict[str, dict[str, Any]]) -> list[str]:
    out = []
    for name, job in jobs.items():
        if _is_publish_job(job):
            continue
        gate = _is_release_gate_job(job)
        allowed = SECRET_ALLOWLIST + (GATE_SECRET_ALLOWLIST if gate else ())
        rest, probe_auth = _without_probe_auth(job) if gate else (job, [])
        if bad := sorted(_secrets_of({"env": probe_auth}) - {GATE_PROBE_SECRET}):
            out.append(
                f"I5: job {name!r}: the release gate's `{GATE_PROBE_ENV}` may name only {GATE_PROBE_SECRET}, not {bad}"
            )
        extra = sorted(s for s in _secrets_of(rest) if not any(p.match(s) for p in allowed))
        if extra:
            hint = (
                f" ({GATE_PROBE_SECRET} only as the release-gate step's `env: {GATE_PROBE_ENV}`)"
                if gate and GATE_PROBE_SECRET in extra
                else ""
            )
            out.append(f"I5: job {name!r} names secrets {extra} but is not a publish job{hint}")
        # Anything that reads `secrets` other than by a literal name (toJSON(secrets), secrets[inputs.x])
        # could expose any secret, so it is refused outside a publish job.
        dynamic = sorted({s for s in _strings(job) if len(_SECRETS_TOKEN.findall(s)) > len(_SECRET_REF.findall(s))})
        if dynamic:
            out.append(f"I5: job {name!r} reads `secrets` without a literal name: {dynamic}")
    return out


def _check_publish_jobs(jobs: dict[str, dict[str, Any]]) -> list[str]:
    out = []
    publish_jobs = {n for n, j in jobs.items() if _is_publish_job(j)}
    after_publish = _jobs_after(jobs, publish_jobs)
    build_jobs = [n for n in jobs if n not in publish_jobs and n not in after_publish and n != RECORD_JOB]
    for name, job in jobs.items():
        if name not in publish_jobs:
            continue
        out += _startup_env(f"publish job {name!r}", job.get("env"))
        for i, step in enumerate(_steps(job)):
            uses = _uses(step)
            if "run" in step:
                out.append(f"I6: publish job {name!r} has a `run:` step; use an action")
            elif _action(uses) not in PUBLISH_JOB_ACTIONS:
                out.append(f"I6: publish job {name!r} uses {uses!r}; allowed: {list(PUBLISH_JOB_ACTIONS)}")
            out += _startup_env(f"publish job {name!r} step {i + 1}", step.get("env"))
            with_ = step.get("with")
            if _action(uses) == DOWNLOAD_ARTIFACT and isinstance(with_, dict):
                if foreign := sorted(k for k in with_ if str(k) in _FOREIGN_DOWNLOAD_INPUTS):
                    out.append(
                        f"I6: publish job {name!r} step {i + 1}: download-artifact {foreign} fetches from "
                        "another run or repository; download only this run's artifacts"
                    )
        runs_on = job.get("runs-on")
        if not (isinstance(runs_on, str) and _ECMWF_RUNNER.fullmatch(runs_on)):
            out.append(f"I6: publish job {name!r} runs-on {runs_on!r}; use an arc-runner-*, hpc or hpc-submit runner")
        container = job.get("container")
        if container is not None:
            image = container.get("image") if isinstance(container, dict) else container
            creds = container.get("credentials") if isinstance(container, dict) else None
            if not (isinstance(image, str) and image.startswith(_TRUSTED_REGISTRY)) or not creds:
                out.append(
                    f"I6: publish job {name!r}: a container must come from {_TRUSTED_REGISTRY}, with credentials"
                )
            out += _container_startup(f"publish job {name!r}", container)
        if "services" in job:
            out.append(f"I6: publish job {name!r} has `services`: a sibling container can reach its credential")
        missing = sorted(set(build_jobs) - set(_needs(job)) - {name})
        if missing:
            out.append(f"I7: publish job {name!r} must need every build and test job; missing {missing}")
        if _strip_expr(str(job.get("if", ""))) != PUBLISH_JOB_IF:
            out.append(f"I7: publish job {name!r} must run `if: ${{{{ {PUBLISH_JOB_IF} }}}}`")
        if _MATRIX_REF.search(str(job.get("name", ""))):
            out.append(
                f"I7: publish job {name!r}: its `name` uses `matrix`, which a skipped job shows unevaluated; "
                "use a static name"
            )
    return out


def _check_deployer_image(jobs: dict[str, dict[str, Any]]) -> list[str]:
    out = []
    for name, job in jobs.items():
        container = job.get("container")
        image = container.get("image") if isinstance(container, dict) else container
        if isinstance(image, str) and image.startswith(DEPLOYER_IMAGES) and not _is_publish_job(job):
            out.append(f"I12: job {name!r} runs in the deployer's image {image!r} but is not a publish job")
    return out


def _check_release_gate_job(jobs: dict[str, dict[str, Any]]) -> list[str]:
    """I11: the release gate's job holds the Nexus credential: harden it like a publish job, where it fits."""
    out = []
    for name, job in jobs.items():
        if not _is_release_gate_job(job) or _is_publish_job(job):
            continue
        where = f"release gate job {name!r}"
        out += [p.replace("I6:", "I11:", 1) for p in _startup_env(where, job.get("env"))]
        for i, step in enumerate(_steps(job)):
            uses = _uses(step)
            if "run" in step:
                out.append(f"I11: {where} has a `run:` step; it holds the Nexus credential")
            elif _action(uses) not in RELEASE_GATE_JOB_ACTIONS:
                out.append(f"I11: {where} uses {uses!r}; allowed: {list(RELEASE_GATE_JOB_ACTIONS)}")
            elif _action(uses) == CHECKOUT and (step.get("with") or {}).get("persist-credentials") not in (
                False,
                "false",
            ):
                out.append(f"I11: {where} step {i + 1}: actions/checkout must set `persist-credentials: false`")
            out += [p.replace("I6:", "I11:", 1) for p in _startup_env(f"{where} step {i + 1}", step.get("env"))]
        runs_on = job.get("runs-on")
        if not (isinstance(runs_on, str) and _ECMWF_RUNNER.fullmatch(runs_on)):
            out.append(f"I11: {where} runs-on {runs_on!r}; use an arc-runner-*, hpc or hpc-submit runner")
        container = job.get("container")
        if container is not None:
            image = container.get("image") if isinstance(container, dict) else container
            if not (isinstance(image, str) and image.startswith(_TRUSTED_REGISTRY)):
                out.append(f"I11: {where}: a container must come from {_TRUSTED_REGISTRY}")
            out += [p.replace("I6:", "I11:", 1) for p in _container_startup(where, container)]
        if "services" in job:
            out.append(f"I11: {where} has `services`: a sibling container can reach its credential")
    return out


def _container_startup(where: str, container: Any) -> list[str]:
    """A publish or release gate job's container: its `env` reaches every process of the job like the job's
    `env`, and `options` (`--env`, `--volume`, `--entrypoint`, ...) or `volumes` can change how they start
    (or plant files over the image's), so neither is allowed."""
    if not isinstance(container, dict):
        return []
    out = _startup_env(f"{where} container", container.get("env"))
    if bad := sorted(k for k in ("options", "volumes") if k in container):
        out.append(f"I6: {where}: the container sets {bad}, which can change how processes start")
    return out


def _startup_env(where: str, env: Any) -> list[str]:
    """A publish or release gate job's `env` may not change how its processes start (LD_PRELOAD, BASH_ENV, ...)."""
    if env is None:
        return []
    if not isinstance(env, dict):
        return [f"I6: {where}: `env` must be a literal mapping, got {env!r}"]
    if bad := sorted(str(k) for k in env if _STARTUP_ENV.fullmatch(str(k))):
        return [f"I6: {where}: `env` sets {bad}, which change how processes start"]
    return []


def _jobs_after(jobs: dict[str, dict[str, Any]], roots: set[str]) -> set[str]:
    """Jobs that (transitively) need one of `roots`."""
    after: set[str] = set()
    changed = True
    while changed:
        changed = False
        for name, job in jobs.items():
            if name not in after and name not in roots and set(_needs(job)) & (roots | after):
                after.add(name)
                changed = True
    return after


def _check_run_expressions(jobs: dict[str, dict[str, Any]]) -> list[str]:
    out = []
    for name, job in jobs.items():
        for i, step in enumerate(_steps(job)):
            if "${{" in str(step.get("run", "")):
                out.append(f"I8: job {name!r} step {i + 1}: `${{{{ }}}}` inside `run:`; pass it through `env:`")
    return out


def _check_refs(jobs: dict[str, dict[str, Any]], allow_refs: Sequence[str]) -> list[str]:
    out = []
    infra_refs: set[str] = set()
    for name, job in jobs.items():
        for step in _steps(job):
            uses = _uses(step)
            if not uses or uses.startswith(("./", "docker://")):
                continue
            action, _, ref = uses.partition("@")
            if action.startswith(CI_INFRA):
                infra_refs.add(ref)
                if not _SHA_RE.fullmatch(ref) and ref not in allow_refs:
                    out.append(f"I9: job {name!r}: {uses} must be pinned to a commit SHA")
            elif not _SHA_RE.fullmatch(ref):
                out.append(f"I9: job {name!r}: {uses} must be pinned to a commit SHA")
    if len(infra_refs) > 1:
        out.append(f"I9: every ci-infrastructure action must use one ref, got {sorted(infra_refs)}")
    return out


def _check_needs(jobs: dict[str, dict[str, Any]]) -> list[str]:
    out = []
    if GATE_JOB not in jobs or not any(_action(_uses(s)) == APPROVAL_ACTION for s in _steps(jobs[GATE_JOB])):
        out.append(f"I10: job {GATE_JOB!r} must run {APPROVAL_ACTION}")
    if RELEASE_GATE_JOB not in jobs:
        out.append(f"I10: job {RELEASE_GATE_JOB!r} (the release gate) is missing")
    for name, job in jobs.items():
        needs = set(_needs(job))
        if name != GATE_JOB and GATE_JOB not in needs:
            out.append(f"I10: job {name!r} must list {GATE_JOB!r} in `needs:` directly")
        if name not in (GATE_JOB, RELEASE_GATE_JOB) and RELEASE_GATE_JOB not in needs:
            out.append(f"I10: job {name!r} must list {RELEASE_GATE_JOB!r} in `needs:` directly")
    return out


def _check_gate_outputs(jobs: dict[str, dict[str, Any]]) -> list[str]:
    """I13: what the release gate's job hands on is what the gate said."""
    out = []
    for name, job in jobs.items():
        ids = [s.get("id") for s in _steps(job) if _action(_uses(s)) == RELEASE_GATE_ACTION]
        if not ids:
            continue
        for key, value in (job.get("outputs") or {}).items():
            if _strip_expr(str(value)) != f"steps.{ids[0]}.outputs.{key}":
                out.append(f"I13: job {name!r}: output {key!r} must be `${{{{ steps.{ids[0]}.outputs.{key} }}}}`")
    return out


def _check_bundle(jobs: dict[str, dict[str, Any]]) -> list[str]:
    """I14: every HPC build of a bundle is of the commits the gate resolved."""
    out = []
    is_bundle = any(_action(_uses(s)) in BUNDLE_ACTIONS for job in jobs.values() for s in _steps(job))
    for name, job in jobs.items():
        unpacked = [
            f"steps.{s.get('id')}.outputs.source-dir" for s in _steps(job) if _action(_uses(s)) == BUNDLE_UNPACK
        ]
        for i, step in enumerate(_steps(job)):
            where, given = f"I14: job {name!r} step {i + 1}", step.get("with") or {}
            if _action(_uses(step)) in BUNDLE_ACTIONS and _strip_expr(str(given.get("projects"))) != BUNDLE_PROJECTS:
                out.append(f"{where}: {_action(_uses(step))} takes `projects: ${{{{ {BUNDLE_PROJECTS} }}}}`")
            if is_bundle and _action(_uses(step)) == BUILD_ON_HPC:
                if _strip_expr(str(given.get("source-dir"))) not in unpacked:
                    out.append(f"{where}: build-on-hpc takes `source-dir` from the job's bundle-unpack step")
    return out


def _check_uploads(jobs: dict[str, dict[str, Any]]) -> list[str]:
    out = []
    for name, job in jobs.items():
        for step in _steps(job):
            if _action(_uses(step)) == UPLOAD_ARTIFACT and (step.get("with") or {}).get("overwrite") not in (
                True,
                "true",
            ):
                out.append(f"job {name!r}: {UPLOAD_ARTIFACT} must set `overwrite: true` (a re-run uploads again)")
    return out


def check_text(text: str, *, allow_refs: Sequence[str] = (), name: str = "<workflow>") -> list[str]:
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return [f"{name}: cannot parse: {str(exc).splitlines()[0]}"]
    if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), dict) or not doc["jobs"]:
        return [f"{name}: not a workflow with jobs"]
    jobs = {str(k): (v if isinstance(v, dict) else {}) for k, v in doc["jobs"].items()}
    problems = [
        *_check_triggers(doc),
        *_check_permissions(doc),
        *_check_concurrency(doc),
        *_check_inherit_env_caches(doc, jobs),
        *_check_secrets(jobs),
        *_check_publish_jobs(jobs),
        *_check_release_gate_job(jobs),
        *_check_deployer_image(jobs),
        *_check_run_expressions(jobs),
        *_check_refs(jobs, allow_refs),
        *_check_needs(jobs),
        *_check_gate_outputs(jobs),
        *_check_bundle(jobs),
        *_check_uploads(jobs),
    ]
    return [f"{name}: {p}" for p in problems]


def check(workflow: Path, *, allow_refs: Sequence[str] = ()) -> list[str]:
    return check_text(workflow.read_text(encoding="utf-8"), allow_refs=allow_refs, name=str(workflow))


@click.command(help=__doc__)
@click.option(
    "--allow-ref",
    "allow_refs",
    multiple=True,
    help="A ci-infrastructure ref accepted besides a commit SHA, e.g. feature/cd-v3 during the experiment.",
)
@click.argument("workflows", nargs=-1, type=click.Path(exists=True, dir_okay=False, path_type=Path))
def main(allow_refs: tuple[str, ...], workflows: tuple[Path, ...]) -> None:
    problems = [p for w in workflows for p in check(w, allow_refs=allow_refs)]
    for p in problems:
        click.echo(p, err=True)
    if problems:
        sys.exit(1)


if __name__ == "__main__":
    main()
