# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""The HPC build of a release, around ci-infrastructure's build-on-hpc.

``prepare`` looks at the leg's prefix on the cluster and renders the job script; build-on-hpc runs that script
for pass or fail (``publish: false``: no artifact store); ``fetch`` takes the job's archive and its sidecars,
never unpacked, and checks them against the install test the job ran on them.
"""

from __future__ import annotations

import hashlib
import shlex
import shutil
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any, Final

from ci_infrastructure._errors import CIError
from ci_infrastructure._github_api import EXECUTION_HPC_ATOS, write_outputs
from ci_infrastructure.hpc.orchestrate import RemotePaths
from ci_infrastructure.hpc.site import resolve_remote_path

from .. import ReleaseError, render
from ..legs import check_install_prefix
from . import release_tree

JOB_SCRIPT: Final = "release-job.sh"


def on_cluster(conn: Any, ctx: dict[str, Any], *, work_dir: str, allow_production: bool) -> dict[str, Any]:
    """The context with its prefix expanded on the cluster (``$SCRATCH/...``): the job script gets an absolute
    path and needs no variable of the login shell. Refuses a production prefix unless ``allow_production``,
    and one in the CI work dir, which the nightly gc sweeps."""
    prefix = resolve_remote_path(conn, str(ctx["prefix"]))
    try:
        check_install_prefix(prefix, allow_production=allow_production)
    except ReleaseError as exc:
        raise CIError(f"the release prefix {ctx['prefix']} is {prefix} on the cluster: {exc}") from exc
    work = PurePosixPath(work_dir)
    if PurePosixPath(prefix) == work or work in PurePosixPath(prefix).parents:
        raise CIError(
            f"the release prefix {ctx['prefix']} is {prefix} on the cluster, inside the CI work dir {work}: "
            "the nightly gc sweeps it"
        )
    if prefix != ctx["prefix"]:
        print(f"prepare: release prefix {ctx['prefix']} -> {prefix}")
    return {**ctx, "prefix": prefix, "prefix_sh": shlex.quote(prefix), "work_dir": str(work)}


def _build_id(script: str, cmake_prefix_path: str) -> str:
    """What this build is made of besides the commit, which the job key names: the script (prefix, modules,
    flags, the CI work dir) and the commits of the source deps."""
    h = hashlib.sha256(script.encode())
    for path in cmake_prefix_path.replace(";", ":").split(":"):
        if path:
            head = subprocess.run(["git", "-C", path, "rev-parse", "HEAD"], capture_output=True, text=True, check=True)
            h.update(f"\n{Path(path).name} {head.stdout.strip()}".encode())
    return h.hexdigest()


def _job_name(ctx: dict[str, Any], build_id: str) -> str:
    """What submit-wait knows the build by: its SLURM job, staged files and install dir are of these inputs only,
    so a re-run with others joins no job and finds no files an earlier attempt left."""
    return f"{ctx['job_key']}-{build_id[:12]}"


def prepare(
    conn: Any,
    *,
    job_script: Path,
    leg: dict[str, Any],
    remote_work_dir: str,
    script_dir: Path,
    archive_dir: Path,
    cmake_prefix_path: str = "",
    allow_production: bool = False,
) -> None:
    ctx = release_tree.release_context(leg)
    if (leg.get("_resolved") or {}).get("packages"):
        raise CIError("a release builds one package; a kind that publishes several is refused")

    def rendered(ctx: dict[str, Any]) -> str:
        key = str(ctx["job_key"])
        return render.recipe(job_script, {**leg, "_release": ctx}, execution=EXECUTION_HPC_ATOS, artifact_name=key)

    shutil.rmtree(archive_dir, ignore_errors=True)
    archive_dir.mkdir(parents=True)
    ctx = on_cluster(conn, ctx, work_dir=resolve_remote_path(conn, remote_work_dir), allow_production=allow_production)
    recipe = rendered(ctx)  # first: a recipe a release refuses is refused whatever is installed
    if ctx["mode"] != "rehearsal":
        state, installed = release_tree.probe_prefix(conn, ctx["prefix"], ctx)
        if state == release_tree.STATE_ALREADY_PUBLISHED and installed is not None:
            print(
                f"::notice::{ctx['prefix']} holds this release already (sha256 {installed.get('sha256')}): "
                "not rebuilt; promote records it"
            )
            release_tree.write_already_published(archive_dir, installed)
            write_outputs({"release-state": state, "archive-sha256": str(installed.get("sha256") or "")})
            return
    script_dir.mkdir(parents=True, exist_ok=True)
    script = script_dir / JOB_SCRIPT
    build_id = _build_id(recipe, cmake_prefix_path)
    script.write_text(rendered({**ctx, "build_id": build_id}))
    write_outputs(
        {
            "release-state": release_tree.STATE_BUILD,
            "job-script": str(script),
            "build-id": build_id,
            "artifact-name": _job_name(ctx, build_id),
        }
    )


def fetch(conn: Any, *, leg: dict[str, Any], remote_work_dir: str, archive_dir: Path, build_id: str) -> None:
    ctx = release_tree.release_context(leg)
    paths = RemotePaths.derive(resolve_remote_path(conn, remote_work_dir), _job_name(ctx, build_id))
    build = release_tree.fetch_archive(conn, remote_install_dir=paths.install, local_dir=archive_dir, ctx=ctx)
    itest = release_tree.load_itest(archive_dir, ctx)
    if itest.get("build_id") != build_id:
        raise CIError(
            f"the build of {ctx['job_key']} says it is {itest.get('build_id')!r}, not {build_id}: not of this run's "
            "script and source deps"
        )
    try:
        conn.getfile(paths.output, archive_dir / release_tree.BUILD_LOG)
    except Exception as exc:
        print(f"::warning::could not fetch the job log {paths.output}: {exc}")
    print(f"fetch: {build.archive} (sha256 {build.sha256}), its install test passed in the job")
    write_outputs({"archive-sha256": build.sha256})
