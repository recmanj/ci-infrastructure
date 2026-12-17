# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Publish one conda package to the Nexus conda channel, at most once.

Every ECMWF repo shares the channel's index, so one workflow writes it, one run at a time: v2's
``conda-index-lock.yml`` in ecmwf/reusable-workflows. It is dispatched with the name of this run's artifact and the
sha256 the install test passed, and under its lock uploads that one file and the new index. It refuses an artifact
that holds anything else, and other bytes under a name the channel has.

It is dispatched for a package that is there already too: an earlier run may have stored it and failed before the
index, or the cache the next index is made from, was written.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any, Final, Protocol

import click
from ci_infrastructure._github_api import _gh

from . import ReleaseError, nexus

LOCK_REPO: Final = "ecmwf/reusable-workflows"
LOCK_WORKFLOW: Final = "conda-index-lock.yml"
#: v2's own callers dispatch it at the tag v2, which may lag behind: without the token's mask and expected_sha256.
LOCK_REF: Final = "main"
#: Dispatches conda-index-lock.yml; taken out of the environment, as the Nexus credential.
DISPATCH_TOKEN_ENV: Final = "LOCK_DISPATCH_TOKEN"

_PATH_RE: Final = re.compile(r"^(?:linux-64|linux-aarch64|noarch)/[A-Za-z0-9_][A-Za-z0-9._+!-]*\.(?:conda|tar\.bz2)$")


class GitHub(Protocol):
    def __call__(self, method: str, path: str, data: dict[str, Any] | None = None) -> Any: ...


def github(token: str) -> GitHub:
    def call(method: str, path: str, data: dict[str, Any] | None = None) -> Any:
        args = ["gh", "api", "-X", method, path, *(["--input", "-"] if data is not None else [])]
        rc, out, err = _gh(args, token, json.dumps(data) if data is not None else None)
        if rc != 0:
            raise ReleaseError(f"GitHub {method} {path}: {err.strip()}")
        return json.loads(out) if out.strip() else None

    return call


def packed(package_dir: Path) -> tuple[str, str]:
    """``<subdir>/<file>`` and its sha256, from the SHA256SUMS build-conda wrote, checked against the file."""
    lines = (package_dir / "SHA256SUMS").read_text().splitlines()
    digest, _, path = lines[0].partition("  ") if len(lines) == 1 else ("", "", "")
    if not _PATH_RE.fullmatch(path):
        raise ReleaseError(f"{package_dir}/SHA256SUMS does not name exactly one conda package: {lines}")
    if others := sorted(
        str(p.relative_to(package_dir))
        for p in package_dir.rglob("*")
        if p.name.endswith((".conda", ".tar.bz2")) and p != package_dir / path
    ):
        raise ReleaseError(f"{package_dir} holds packages SHA256SUMS does not list: {others}")
    if nexus.sha256_file(package_dir / path) != digest:
        raise ReleaseError(f"{path} is not the file SHA256SUMS lists")
    return path, digest


def _get(http: nexus.Http, url: str, auth: str, sleep: Callable[[float], None]) -> nexus.Response:
    resp = nexus._with_retries(lambda: http("GET", url, auth=auth), f"GET {url}", sleep)
    if resp.status not in (200, 404):
        raise ReleaseError(f"GET {url}: HTTP {resp.status or 'no response'}")
    return resp


def is_stored(base_url: str, path: str, digest: str, *, auth: str, http: nexus.Http, sleep: Any) -> bool:
    """Whether the channel holds these bytes; other bytes under the name are refused."""
    stored = _get(http, f"{base_url}/{path}", auth, sleep)
    if stored.status == 404:
        return False
    if (there := hashlib.sha256(stored.body).hexdigest()) != digest:
        raise ReleaseError(f"{base_url}/{path} holds other bytes (sha256 {there}, ours {digest}): bump rc")
    return True


def is_indexed(base_url: str, path: str, digest: str, *, auth: str, http: nexus.Http, sleep: Any) -> bool:
    subdir, name = PurePosixPath(path).parts
    index = _get(http, f"{base_url}/{subdir}/repodata.json", auth, sleep)
    if index.status == 404:
        return False
    try:
        repodata = json.loads(index.body)
        entry = {**repodata.get("packages", {}), **repodata.get("packages.conda", {})}.get(name)
    except (ValueError, AttributeError, TypeError) as exc:
        raise ReleaseError(f"{base_url}/{subdir}/repodata.json is not a conda index: {exc}") from exc
    return isinstance(entry, dict) and entry.get("sha256") == digest


def run_index_lock(
    api: GitHub,
    *,
    inputs: dict[str, str],
    sleep: Callable[[float], None] = time.sleep,
    poll_seconds: int = 15,
    find_attempts: int = 20,
    max_polls: int = 240,
) -> str:
    """Dispatch conda-index-lock.yml and wait for its run, whose title has the dispatch id; returns its URL."""
    workflow = f"repos/{LOCK_REPO}/actions/workflows/{LOCK_WORKFLOW}"
    api("POST", f"{workflow}/dispatches", {"ref": LOCK_REF, "inputs": inputs})
    run: dict[str, Any] | None = None
    for _ in range(find_attempts):
        sleep(poll_seconds)
        listed = api("GET", f"{workflow}/runs?event=workflow_dispatch&per_page=100")
        run = next(
            (r for r in listed["workflow_runs"] if inputs["dispatch_id"] in (r.get("display_title") or "")), None
        )
        if run is not None:
            break
    if run is None:
        raise ReleaseError(f"{LOCK_WORKFLOW} was dispatched, but no run has {inputs['dispatch_id']} in its title")
    print(f"{LOCK_WORKFLOW}: {run['html_url']}")
    for _ in range(max_polls):
        if run["status"] == "completed":
            if run["conclusion"] != "success":
                raise ReleaseError(f"{LOCK_WORKFLOW} ended with {run['conclusion']}: {run['html_url']}")
            return str(run["html_url"])
        sleep(poll_seconds)
        run = api("GET", f"repos/{LOCK_REPO}/actions/runs/{run['id']}")
    raise ReleaseError(f"{LOCK_WORKFLOW} has not finished: {run['html_url']}; re-run this job once it has")


def publish(
    package_dir: Path,
    *,
    base_url: str,
    tested: dict[str, Any],
    auth: str,
    api: GitHub,
    artifact: str,
    repository: str,
    run_id: str,
    http: nexus.Http = nexus.urllib_http,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    path, digest = packed(package_dir)
    name = PurePosixPath(path).name
    if (tested.get("filename"), tested.get("sha256")) != (name, digest):
        raise ReleaseError(f"{name} ({digest}) is not what the install test passed: {tested.get('filename')}")
    url = f"{base_url}/{path}"
    stored = is_stored(base_url, path, digest, auth=auth, http=http, sleep=sleep)
    lock_run = run_index_lock(
        api,
        inputs={
            "nexus_url": base_url,
            "nexus_token": auth,
            "package_artifact_name": artifact,
            "caller_run_id": run_id,
            "caller_repo": repository,
            "expected_sha256": digest,
            "dispatch_id": f"{repository.replace('/', '-')}-{run_id}-{uuid.uuid4().hex[:12]}",
        },
        sleep=sleep,
    )
    if not (
        is_stored(base_url, path, digest, auth=auth, http=http, sleep=sleep)
        and is_indexed(base_url, path, digest, auth=auth, http=http, sleep=sleep)
    ):
        raise ReleaseError(f"{lock_run} succeeded, but {url} is not in the channel's index")
    print(f"{'found' if stored else 'uploaded'} {url} ({digest}), and its index is up to date")
    return {**nexus._receipt(url, digest, "already-present" if stored else "uploaded", name), "index_run": lock_run}


@click.command("publish-conda")
@click.option("--nexus-url", required=True, help="The conda channel's repository URL.")
@click.option("--package-dir", type=click.Path(path_type=Path), required=True, help="The build's artifact.")
@click.option("--itest", type=click.Path(path_type=Path), required=True, help="The install test's receipt.")
@click.option("--leg-id", required=True)
@click.option("--sha", required=True, help="The commit released (_release.sha); the install test must be of it.")
@click.option("--job-key", required=True, help="The leg's _release.job_key; the install test must be of it.")
@click.option("--receipt-dir", type=click.Path(path_type=Path), required=True)
@click.option("--allow-production", is_flag=True)
def main(
    nexus_url: str,
    package_dir: Path,
    itest: Path,
    leg_id: str,
    sha: str,
    job_key: str,
    receipt_dir: Path,
    allow_production: bool,
) -> None:
    """Publish the leg's conda package through conda-index-lock.yml and write receipt-<leg>.json."""
    auth = nexus.take_auth()
    token = os.environ.pop(DISPATCH_TOKEN_ENV, "").strip()
    if not auth or not token:
        raise ReleaseError(f"set ${nexus.AUTH_ENV} (user:token) and ${DISPATCH_TOKEN_ENV} in the step's env")
    tested = json.loads(itest.read_text())
    if tested.get("result") != "passed" or (tested.get("sha"), tested.get("job_key")) != (sha, job_key):
        raise ReleaseError(f"{itest} is not a passed install test of commit {sha!r}, job {job_key!r}")
    receipt = publish(
        package_dir,
        base_url=nexus.check_url(nexus_url, allow_production=allow_production),
        tested=tested,
        auth=auth,
        api=github(token),
        # What the jobs of cd/samples/cd.yml name it; itest and package-dir are checked against this job key.
        artifact=f"release-{job_key}",
        repository=os.environ["GITHUB_REPOSITORY"],
        run_id=os.environ["GITHUB_RUN_ID"],
    )
    receipt["leg_id"] = leg_id
    receipt_dir.mkdir(parents=True, exist_ok=True)
    (receipt_dir / f"receipt-{leg_id}.json").write_text(json.dumps(receipt, indent=2) + "\n")
