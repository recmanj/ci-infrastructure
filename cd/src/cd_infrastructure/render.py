# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""``cd-infrastructure-render``: the script a release leg runs, as the release gate would hand it over."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import click
from ci_infrastructure import job_names
from ci_infrastructure._errors import CIError
from ci_infrastructure._github_api import EXECUTION_RUNNER, Execution
from ci_infrastructure.generate_downstream_ci import Manifest
from ci_infrastructure.render_job import wrap

from . import ReleaseError, jobscript, legs, version
from .detect import ReleaseEvent
from .manifest import is_release_kind


def job_title(m: Manifest, kind: str, leg: Mapping[str, Any]) -> str:
    """As in the Actions UI; a leg's own package goes last, whatever else tells the legs apart."""
    bare = [{k: v for k, v in x.items() if k != "package-name"} for x in (leg, *m.matrices[kind].legs)]
    suffix = job_names.name_suffix(bare[0], bare[1:], m.compiler_inputs)
    if "package-name" in leg:
        suffix += f", {leg['package-name']}"
    return f"{m.package_name}/{kind} ({suffix})"


def _titled(m: Manifest) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (job_title(m, kind, leg), kind, dict(leg))
        for kind, mk in m.matrices.items()
        if is_release_kind(kind)
        for leg in mk.legs
    ]


def select_leg(m: Manifest, wanted: str) -> tuple[str, dict[str, Any]]:
    """By full title, or without the ``<package>/`` prefix."""
    titled = _titled(m)
    hits = [(k, leg) for title, k, leg in titled if wanted in (title, title.removeprefix(f"{m.package_name}/"))]
    if len(hits) > 1:
        raise CIError(f"{len(hits)} legs are titled {wanted!r} in {m.path}: their titles must differ")
    if hits:
        return hits[0]
    raise CIError(f"no release leg titled {wanted!r} in {m.path}; one of:\n  " + "\n  ".join(t for t, _, _ in titled))


def recipe(job_script: Path, leg: Mapping[str, Any], *, execution: Execution, artifact_name: str = "") -> str:
    try:
        return jobscript.render_job_template(
            template_source=job_script.read_text(),
            template_name=str(job_script),
            leg=leg,
            execution=execution,
            artifact_name=artifact_name,
            search_path=job_script.parent,
        )
    except jobscript.JobTemplateError as exc:
        raise CIError(str(exc)) from exc


def _head_sha(repo_root: Path) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "0" * 40
    return out or "0" * 40


def from_manifest(
    manifest: Path, leg_title: str, mode: str, tag: str | None, sha: str | None, hpc_root: str | None
) -> tuple[Path, dict[str, Any], Execution, str]:
    try:
        rm = legs.load(manifest)
        kind, leg = select_leg(rm.m, leg_title)
        project_version = version.read_project_version(rm.m.repo_root, bundle=rm.raw.release.bundle)
        parts = rm.raw.release.version_parts
        if mode == version.MODE_REHEARSAL:
            if tag:
                raise CIError("--release rehearsal takes no --tag")
            v = version.rehearsal_version(project_version, parts=parts)
        else:
            if not tag:
                raise CIError(f"--release {mode} needs --tag")
            v = version.parse_tag(tag, prefix=rm.raw.release.tag_prefix, parts=parts)
            if v.mode != mode:
                raise CIError(f"tag {tag!r} is a {v.mode}, not a {mode}")
            version.check_tag_matches_version(v, project_version)
        commit = sha or _head_sha(rm.m.repo_root)
        ctx = legs.release_context(
            rm,
            kind,
            leg,
            ReleaseEvent(version=v, sha=commit, head_sha=commit),
            hpc_root=hpc_root or legs.DEFAULT_HPC_ROOT,
        )
    except ReleaseError as exc:
        raise CIError(str(exc)) from exc
    spec = str(leg.get("job-script") or "")
    title = f"{job_title(rm.m, kind, leg)} [{mode}{' ' + tag if tag else ''}]"
    return rm.m.repo_root / spec.removeprefix("./"), {**leg, "_release": ctx}, rm.m.matrices[kind].execution, title


@click.command(help=__doc__)
@click.option("--manifest", type=click.Path(path_type=Path), default=Path(".ci/release.toml"), show_default=True)
@click.option("--leg", "leg_title", help="Title of a [matrix.release-*] leg of --manifest.")
@click.option("--list", "list_legs", is_flag=True, help="List the release legs of --manifest and exit.")
@click.option("--matrix-leg", "matrix_leg", help="The leg as JSON, as the gate hands it over, instead of --leg.")
@click.option("--job-script", type=click.Path(path_type=Path, exists=True, dir_okay=False), help="With --matrix-leg.")
@click.option(
    "--release",
    "release_mode",
    type=click.Choice(["rehearsal", "prerelease", "release"]),
    help="With --leg: the kind of release.",
)
@click.option("--tag", help="The release tag, with --release prerelease|release, e.g. 2.5.0-rc1.")
@click.option("--sha", help="The commit; default: HEAD of the manifest's repo.")
@click.option("--hpc-root", default=None, help="Where an hpc-module leg installs [default: $SCRATCH/cd-v3-dry-run].")
@click.option("-o", "--output", type=click.Path(path_type=Path), help="Write here (executable) instead of stdout.")
def main(
    manifest: Path,
    leg_title: str | None,
    list_legs: bool,
    matrix_leg: str | None,
    job_script: Path | None,
    release_mode: str | None,
    tag: str | None,
    sha: str | None,
    hpc_root: str | None,
    output: Path | None,
) -> None:
    if list_legs:
        click.echo("\n".join(title for title, _, _ in _titled(legs.load(manifest).m)))
        return
    execution: Execution = EXECUTION_RUNNER
    if matrix_leg is not None:
        if job_script is None or leg_title or release_mode or tag or sha or hpc_root:
            raise click.UsageError("--matrix-leg goes with --job-script only")
        leg, title = json.loads(matrix_leg), ""
    elif leg_title is not None and release_mode is not None:
        job_script, leg, execution, title = from_manifest(manifest, leg_title, release_mode, tag, sha, hpc_root)
    else:
        raise click.UsageError("needs --leg and --release, or --matrix-leg and --job-script")
    text = wrap(recipe(job_script, leg, execution=execution), leg=leg, execution=execution, title=title)
    if output is None:
        click.echo(text, nl=False)
        return
    output.write_text(text)
    output.chmod(0o755)


if __name__ == "__main__":
    main()
