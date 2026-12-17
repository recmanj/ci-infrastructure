# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""The HPC side of a release: build, promote, sync and tag."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import click
from ci_infrastructure.hpc.site import ensure_batch_site, load_site

from . import build, promote, release_lock, sync_tag


def _site_options(command: Callable[..., Any]) -> Callable[..., Any]:
    for option in (
        click.option("--troika-user", "troika_user", default=None, help="Remote/scheduler user for troika"),
        click.option("--troika-config", "troika_config", default=None, help="Path to troika config"),
        click.option("--site", "site_name", required=True, help="Troika site name"),
    ):
        command = option(command)
    return command


@click.group(help=__doc__)
def main() -> None:
    pass


@main.command("prepare", help="Look at the release's prefix on the cluster and render its job script.")
@_site_options
@click.option("--job-script", "job_script", required=True, type=click.Path(path_type=Path, exists=True))
@click.option("--matrix-leg", "matrix_leg", required=True, help="The hpc-module release leg as JSON (with _release).")
@click.option("--remote-work-dir", "remote_work_dir", required=True, help="CI's work dir on the cluster.")
@click.option("--script-dir", "script_dir", required=True, type=click.Path(path_type=Path))
@click.option("--archive-dir", "archive_dir", required=True, type=click.Path(path_type=Path))
@click.option("--cmake-prefix-path", "cmake_prefix_path", default="", help="The source deps' checkouts.")
@click.option("--allow-production", "allow_production", is_flag=True, default=False)
def prepare_cmd(
    site_name: str,
    troika_config: str | None,
    troika_user: str | None,
    job_script: Path,
    matrix_leg: str,
    remote_work_dir: str,
    script_dir: Path,
    archive_dir: Path,
    cmake_prefix_path: str,
    allow_production: bool,
) -> None:
    site = load_site(site_name, config_path=troika_config, user=troika_user)
    ensure_batch_site(site, site_name)
    build.prepare(
        site._connection,
        job_script=job_script,
        leg=json.loads(matrix_leg),
        remote_work_dir=remote_work_dir,
        script_dir=script_dir,
        archive_dir=archive_dir,
        cmake_prefix_path=cmake_prefix_path,
        allow_production=allow_production,
    )


@main.command("fetch", help="Fetch the archive the release job wrote, and check it against its install test.")
@_site_options
@click.option("--matrix-leg", "matrix_leg", required=True, help="As given to prepare.")
@click.option("--remote-work-dir", "remote_work_dir", required=True, help="As given to prepare.")
@click.option("--archive-dir", "archive_dir", required=True, type=click.Path(path_type=Path))
@click.option("--build-id", "build_id", required=True, help="prepare's output.")
def fetch_cmd(
    site_name: str,
    troika_config: str | None,
    troika_user: str | None,
    matrix_leg: str,
    remote_work_dir: str,
    archive_dir: Path,
    build_id: str,
) -> None:
    site = load_site(site_name, config_path=troika_config, user=troika_user)
    build.fetch(
        site._connection,
        leg=json.loads(matrix_leg),
        remote_work_dir=remote_work_dir,
        archive_dir=archive_dir,
        build_id=build_id,
    )


def _lock_options(command: Callable[..., Any]) -> Callable[..., Any]:
    for option in reversed(
        [
            click.option(
                "--lock-root",
                "lock_root",
                default=release_lock.DEFAULT_LOCK_ROOT,
                show_default=True,
                help="Cluster dir of the release locks and the DISABLED kill switch; expanded on the cluster.",
            ),
            click.option(
                "--lock-timeout", "lock_timeout", type=int, default=release_lock.DEFAULT_LOCK_TIMEOUT, show_default=True
            ),
            click.option(
                "--lock-stale-minutes",
                "lock_stale_minutes",
                type=int,
                default=release_lock.DEFAULT_LOCK_STALE_MINUTES,
                show_default=True,
                help="A lock unchanged this long (its holder's heartbeat stopped) is broken.",
            ),
        ]
    ):
        command = option(command)
    return command


@main.command("promote", help="Promote a release's HPC build (build-release-on-hpc) into its prefix.")
@_site_options
@click.option("--matrix-leg", "matrix_leg", required=True, help="The hpc-module release leg as JSON (with _release).")
@click.option("--archive-dir", "archive_dir", required=True, help="The build's release-<job_key> artifact, downloaded.")
@click.option("--receipt-dir", "receipt_dir", required=True, help="Where to write receipt-<leg_id>.json.")
@click.option(
    "--allow-production",
    "allow_production",
    is_flag=True,
    default=False,
    help="Allow a prefix under /usr/local/apps (the gate allowed production).",
)
@_lock_options
def promote_cmd(
    site_name: str,
    troika_config: str | None,
    troika_user: str | None,
    matrix_leg: str,
    archive_dir: str,
    receipt_dir: str,
    allow_production: bool,
    lock_root: str,
    lock_timeout: int,
    lock_stale_minutes: int,
) -> None:

    site = load_site(site_name, config_path=troika_config, user=troika_user)
    promote.run_promote(
        site._connection,
        matrix_leg=matrix_leg,
        archive_dir=Path(archive_dir),
        lock_root=lock_root,
        receipt_dir=Path(receipt_dir),
        timeout=lock_timeout,
        stale_minutes=lock_stale_minutes,
        allow_production=allow_production,
    )


@main.command("sync-tag", help="Sync and tag a release's HPC modules: a dry run (lock, check, print the commands).")
@click.option("--troika-config", "troika_config", default=None, help="Path to troika config (default: packaged)")
@click.option("--troika-user", "troika_user", default=None, help="Remote/scheduler user for troika")
@click.option("--legs", "legs_json", required=True, help="The release gate's json output.")
@click.option("--kind", default="release-hpc", show_default=True, help="The release kind of the HPC legs.")
@click.option(
    "--hold-seconds",
    "hold_seconds",
    type=int,
    default=0,
    show_default=True,
    help="Hold the modulemgr lock this much longer: for lock contention tests.",
)
@_lock_options
def sync_tag_cmd(
    troika_config: str | None,
    troika_user: str | None,
    legs_json: str,
    kind: str,
    hold_seconds: int,
    lock_root: str,
    lock_timeout: int,
    lock_stale_minutes: int,
) -> None:

    sync_tag.run_sync_tag(
        lambda name: load_site(name, config_path=troika_config, user=troika_user)._connection,
        legs_json=legs_json,
        kind=kind,
        lock_root=lock_root,
        timeout=lock_timeout,
        stale_minutes=lock_stale_minutes,
        hold_seconds=hold_seconds,
    )


if __name__ == "__main__":
    main()
