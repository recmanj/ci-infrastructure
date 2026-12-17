# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Promote an HPC release build into its prefix: unpack the tested archive there, once.

Every step is idempotent, so "Re-run failed jobs" redoes what an interrupted promote left:

1. On the runner: the archive is the bytes the in-job install test passed (``release_tree``), and
   safe to unpack (``release.archive``).
2. ``<lock-root>/DISABLED`` on the cluster stops every promote (the HPC side of the kill switch).
3. Under the lock ``<lock-root>/promote/<package>`` (owner, heartbeat, stale recovery: ``release_lock.remote_lock``):
   - the prefix holds ``.release.json`` of this release with the same digest: nothing to do;
     with another digest, or another release: refused, never overwritten;
   - else: leftovers of an interrupted promote (``<parent>/.<leaf>.incoming.*``) are removed, the
     archive is sent to ``<lock-root>/staging`` and its digest checked there, unpacked into a new
     ``.incoming`` sibling with ``.release.json`` and ``build.log``, made read-only for all, and renamed
     onto the prefix (``mv -T -n``: atomic, never over an existing tree), then read back.
4. A receipt (``receipt-<leg_id>.json``) says what was done.

A build skipped as already published (``state.json``) is only checked against the prefix.
A prefix under ``/usr/local/apps`` is refused unless allow-production (the gate allowed production).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Final

from ci_infrastructure._errors import CIError
from ci_infrastructure._github_api import write_outputs
from ci_infrastructure.hpc import transfer
from ci_infrastructure.hpc.site import resolve_remote_path

from .. import ReleaseError
from ..archive import check_archive
from ..legs import NIGHTLY_HPC_ROOT, check_install_prefix
from ..version import NIGHTLY_RE
from . import release_lock, release_tree
from .release_tree import LocalBuild
from .sites import production_roots

#: How many nightlies of a package stay installed.
NIGHTLIES_KEPT: Final = 7
#: A file of this name in the lock root stops every promote and sync/tag on this HPC.
KILL_SWITCH_FILE: Final = "DISABLED"
INCOMING: Final = ".incoming."

_LOCK_ROOT_RE: Final = re.compile(r"^(?:\$(?:HOME|SCRATCH|PERM|HPCPERM)(?:/[A-Za-z0-9._-]+)*|(?:/[A-Za-z0-9._-]+)+)$")
_RUN_ID_RE: Final = re.compile(r"^[A-Za-z0-9._-]+$")


def check_lock_root(raw: str) -> str:
    """``$HOME/...`` (``~/...`` too), ``$SCRATCH/...``, ``$PERM/...``, ``$HPCPERM/...`` or absolute."""
    root = raw.strip() or release_lock.DEFAULT_LOCK_ROOT
    if root == "~" or root.startswith("~/"):
        root = "$HOME" + root[1:]
    root = root.rstrip("/")
    parts = root.split("/")[1:]
    if not _LOCK_ROOT_RE.fullmatch(root) or any(c in (".", "..") for c in parts):
        raise CIError(
            f"lock root {raw!r} must be $HOME/<dir>... ($SCRATCH, $PERM, $HPCPERM too) or an absolute path, "
            "each component of [A-Za-z0-9._-]"
        )
    return root


def run_id_from_env(env: Mapping[str, str] | None = None) -> str:
    """``<run id>-<attempt>``: names the incoming dir, so two attempts never share one."""
    e = os.environ if env is None else env
    run_id = f"{e.get('GITHUB_RUN_ID', '')}-{e.get('GITHUB_RUN_ATTEMPT', '')}".strip("-") or f"local-{os.getpid()}"
    if not _RUN_ID_RE.fullmatch(run_id):
        raise CIError(f"run id {run_id!r} is not a safe path component")
    return run_id


def _run(conn: Any, script: str, what: str) -> str:
    proc = conn.execute(["bash", "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout, stderr = proc.communicate()
    out = stdout.decode(errors="replace") if isinstance(stdout, bytes) else str(stdout or "")
    if proc.returncode != 0:
        err = stderr.decode(errors="replace").strip() if isinstance(stderr, bytes) else str(stderr or "").strip()
        raise CIError(f"{what} failed (exit {proc.returncode}): {err or out.strip()}")
    return out


def check_kill_switch(conn: Any, lock_root: str) -> None:
    """Raise unless the cluster says, with exit 0, that ``<lock_root>/DISABLED`` is absent.

    Exit 3 is the switch; any other failure (ssh 255, no bash, a filesystem error) is not proof
    that CD is enabled, so it stops the job too.
    """
    switch = f"{lock_root}/{KILL_SWITCH_FILE}"
    q = shlex.quote(switch)
    proc = conn.execute(
        ["bash", "-c", f"if [ -e {q} ] || [ -L {q} ]; then cat {q}; exit 3; fi\nexit 0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout, stderr = proc.communicate()
    out = stdout.decode(errors="replace").strip() if isinstance(stdout, bytes) else str(stdout or "").strip()
    if proc.returncode == 0:
        return
    if proc.returncode == 3:
        raise CIError(f"CD is disabled on this HPC: {switch} exists ({out or 'no reason given'}); remove it to resume")
    err = stderr.decode(errors="replace").strip() if isinstance(stderr, bytes) else str(stderr or "").strip()
    raise CIError(
        f"Cannot tell whether CD is disabled on this HPC: checking for {switch} failed "
        f"(exit {proc.returncode}): {err or out or 'no output'}; nothing was changed"
    )


def receipt(ctx: Mapping[str, Any], *, prefix: str, sha256: str, action: str) -> dict[str, Any]:
    return {
        "url": prefix,
        "prefix": prefix,
        "filename": ctx.get("filename"),
        "sha256": sha256,
        "action": action,
        "leg_id": ctx.get("leg_id"),
        "job_key": ctx.get("job_key"),
        "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def release_json(ctx: Mapping[str, Any], *, prefix: str, sha256: str, run: Mapping[str, str]) -> dict[str, Any]:
    """What ``<prefix>/.release.json`` says: this release, its bytes, and the run that put them there."""
    return {
        **release_tree.identity(ctx),
        "sha256": sha256,
        "mode": ctx.get("mode"),
        "version": ctx.get("version"),
        "pkg_version": ctx.get("pkg_version"),
        "head_sha": ctx.get("head_sha"),
        "filename": ctx.get("filename"),
        "prefix": prefix,
        "prefix_spec": ctx.get("prefix"),
        "bundle_id": ctx.get("bundle_id"),
        "promoted_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "run": dict(run),
    }


def _settle(existing: Mapping[str, Any], ctx: Mapping[str, Any], build: LocalBuild, prefix: str) -> dict[str, Any]:
    """The prefix holds a release already: the same one with the same bytes is done; anything else is refused."""
    if not release_tree.same_release(existing, ctx):
        raise CIError(
            f"{prefix} holds another release ({release_tree.describe(existing)}), not this one "
            f"({release_tree.describe(ctx)}): versions are immutable; tag a new rc"
        )
    installed = str(existing.get("sha256") or "")
    if build.state == release_tree.STATE_ALREADY_PUBLISHED:
        probed = str((build.installed or {}).get("sha256") or "")
        if probed and probed != installed:
            raise CIError(f"{prefix} changed since the build job looked (sha256 {probed}, now {installed}): refusing")
        print(f"{prefix} holds this release (sha256 {installed}); its build was skipped: nothing to do")
        return receipt(ctx, prefix=prefix, sha256=installed, action="already-published")
    if installed != build.sha256:
        raise CIError(
            f"{prefix} holds this release from other bytes (sha256 {installed}, this build {build.sha256}): "
            "an installed tree is never replaced; tag a new rc"
        )
    print(f"{prefix} holds these bytes already (sha256 {installed}): nothing to do")
    return receipt(ctx, prefix=prefix, sha256=installed, action="already-present")


def promote(
    conn: Any,
    *,
    ctx: Mapping[str, Any],
    build: LocalBuild,
    prefix: str,
    lock_root: str,
    run_id: str,
    run: Mapping[str, str],
    timeout: int = release_lock.DEFAULT_LOCK_TIMEOUT,
    stale_minutes: int = release_lock.DEFAULT_LOCK_STALE_MINUTES,
    poll: int = release_lock.LOCK_POLL_SECONDS,
    heartbeat: float = release_lock.LOCK_HEARTBEAT_SECONDS,
    allow_production: bool = False,
) -> dict[str, Any]:
    """Promote ``build`` to ``prefix`` (both resolved on the cluster); the receipt."""
    nightly = ctx.get("mode") == "nightly"
    allow_production = allow_production and not nightly
    check_kill_switch(conn, lock_root)
    package = str(ctx["package_name"])
    with release_lock.remote_lock(
        conn,
        lock_dir=f"{lock_root}/promote/{package}",
        run_id=run_id,
        what="promote",
        subject=f"{package} {ctx.get('pkg_version')}",
        timeout=timeout,
        poll=poll,
        stale_minutes=stale_minutes,
        heartbeat=heartbeat,
    ):
        # Again under the lock: the switch may have been set while we waited.
        check_kill_switch(conn, lock_root)
        # And so may a directory above the prefix have become a link into a production root.
        if not allow_production:
            check_no_production_alias(conn, prefix)
        if nightly:
            check_nightly_is_kept(conn, ctx, prefix)
        check_one_bundle(conn, ctx, prefix)
        existing = release_tree.read_release_json(conn, prefix)
        if existing is not None:
            return _settle(existing, ctx, build, prefix)
        if build.archive is None:
            raise CIError(
                f"the build was skipped as {prefix} held this release, but {prefix} is empty now: re-run all jobs"
            )
        done = _install(conn, ctx=ctx, build=build, prefix=prefix, lock_root=lock_root, run_id=run_id, run=run)
        if nightly:
            remove_old_nightlies(conn, ctx, prefix)
        return done


def nightly_package_dir(ctx: Mapping[str, Any], prefix: str) -> str:
    """The directory holding every nightly of the package: ``prefix`` up to, not including, this night."""
    name, version = str(ctx["module"]["name"]), str(ctx["pkg_version"])
    # `-<site>`: the root of a site synced with no other (release.legs.site_root).
    spec = re.compile(rf"{re.escape(NIGHTLY_HPC_ROOT)}(?:-[A-Za-z0-9_-]+)?/{re.escape(name)}/{version}(?P<tail>/.+)?")
    m = spec.fullmatch(str(ctx["prefix"])) if NIGHTLY_RE.fullmatch(version) else None
    if m is None or not prefix.endswith(m["tail"] or ""):
        raise CIError(f"{ctx['prefix']} is not a nightly's prefix")
    night = PurePosixPath(prefix.removesuffix(m["tail"] or ""))
    if night.name != version or night.parent.name != name:
        raise CIError(f"{night} is not a nightly of {name}")
    return str(night.parent)


def nightlies(conn: Any, ctx: Mapping[str, Any], prefix: str) -> tuple[str, list[str]]:
    """The package's nightly directory and the nightlies in it, newest first: directories, never links.

    Refused when a link leads to the prefix or to anything above it, $SCRATCH aside: promote installs and
    removes there.
    """
    directory = nightly_package_dir(ctx, prefix)
    scratch = resolve_remote_path(conn, NIGHTLY_HPC_ROOT.split("/", 1)[0])
    real = canonical_remote_path(conn, prefix)
    if real != canonical_remote_path(conn, scratch) + prefix.removeprefix(scratch):
        raise CIError(f"the nightly's prefix {prefix} is {real}, through a link: nothing is installed or removed")
    script = (
        f"cd {shlex.quote(directory)} 2>/dev/null || exit 0; find . -mindepth 1 -maxdepth 1 -type d -printf '%f\\0'"
    )
    names = _run(conn, script, f"Listing the nightlies in {directory}").split("\0")
    return directory, sorted((n for n in names if NIGHTLY_RE.fullmatch(n)), reverse=True)


def check_one_bundle(conn: Any, ctx: Mapping[str, Any], prefix: str) -> None:
    """Refuse a leg of a bundle beside legs of the same version built from other commits of its projects.

    A gate that ran again resolves branches again: legs it adds to what its first run installed would make
    one version of two states of the sources.
    """
    ours = ctx.get("bundle_id")
    if not ours:
        return
    version = f"/{ctx['module']['name']}/{ctx['pkg_version']}"
    head, found, tail = prefix.rpartition(version)
    if not found or (tail and not tail.startswith("/")):
        raise CIError(f"{prefix} is not under {version.removeprefix('/')}")
    depth = tail.count("/") + 1
    skip = f"-name '.*{INCOMING}*' -prune"
    find = f"find . -maxdepth {depth} {skip} -o -name {release_tree.RELEASE_JSON} -type f -print0"
    show = "while IFS= read -r -d '' f; do cat \"$f\"; done"
    script = f"cd {shlex.quote(head + version)} 2>/dev/null || exit 0; {find} | {show}"
    text, decoder = _run(conn, script, f"Reading the legs of {head + version}").strip(), json.JSONDecoder()
    while text:
        leg, end = decoder.raw_decode(text)
        if leg.get("bundle_id") != ours:
            raise CIError(
                f"{head + version} has leg {leg.get('leg_id')} from other commits of the bundle's projects "
                f'({leg.get("bundle_id")}, ours {ours}): use "Re-run failed jobs", or release a new version'
            )
        text = text[end:].lstrip()


def check_nightly_is_kept(conn: Any, ctx: Mapping[str, Any], prefix: str, keep: int = NIGHTLIES_KEPT) -> None:
    """Refuse a nightly that would be removed at once: ``keep`` newer ones are installed."""
    directory, names = nightlies(conn, ctx, prefix)
    version = str(ctx["pkg_version"])
    if sum(n > version for n in names) >= keep:
        raise CIError(f"{version} is older than the newest {keep} nightlies in {directory}, which are all that is kept")


def remove_old_nightlies(conn: Any, ctx: Mapping[str, Any], prefix: str, keep: int = NIGHTLIES_KEPT) -> None:
    """Remove all but the newest ``keep`` nightlies of the package, under its lock.

    The module is promoted by now, so a failure here is a warning.
    """
    try:
        directory, names = nightlies(conn, ctx, prefix)
        for name in names[keep:]:
            q = shlex.quote(f"{directory}/{name}")
            _run(conn, f"chmod -R u+w {q} && rm -rf {q}", f"Removing the old nightly {directory}/{name}")
            print(f"promote: removed the old nightly {directory}/{name}")
    except CIError as exc:
        print(f"::warning::{exc}")


def _install(
    conn: Any,
    *,
    ctx: Mapping[str, Any],
    build: LocalBuild,
    prefix: str,
    lock_root: str,
    run_id: str,
    run: Mapping[str, str],
) -> dict[str, Any]:
    assert build.archive is not None
    parent, leaf = str(PurePosixPath(prefix).parent), PurePosixPath(prefix).name
    incoming = f"{parent}/.{leaf}{INCOMING}{run_id}"
    staged = f"{lock_root}/staging/{ctx['job_key']}.tar.zst"
    q_parent, q_incoming, q_staged, q_prefix = (shlex.quote(p) for p in (parent, incoming, staged, prefix))
    pattern = f"{shlex.quote(f'{parent}/.{leaf}{INCOMING}')}*"
    # Leftovers of an interrupted promote of this prefix: read-only trees, so writable first.
    print(
        _run(
            conn,
            "\n".join(
                [
                    f"mkdir -p {shlex.quote(f'{lock_root}/staging')}",
                    # The deploy user's umask may shut everyone else out of the directories it creates.
                    f"(umask a+rx && mkdir -p {q_parent})",
                    f"for d in {pattern}; do",
                    '  [ -e "$d" ] || continue',
                    '  echo "promote: removing what an interrupted promote left: $d"',
                    '  chmod -R u+w "$d" && rm -rf "$d"',
                    "done",
                ]
            ),
            "Cleaning up earlier promotes",
        ),
        end="",
    )
    conn.sendfile(build.archive, staged)
    there = _run(conn, f"sha256sum {q_staged} | cut -d' ' -f1", "Checking the sent archive").strip()
    if there != build.sha256:
        raise CIError(f"the archive arrived as sha256 {there}, sent {build.sha256}")
    _run(
        conn,
        f"mkdir {q_incoming} && zstd -dc {q_staged} | tar -x --no-same-owner -C {q_incoming}",
        f"Unpacking into {incoming}",
    )
    record = release_json(ctx, prefix=prefix, sha256=build.sha256, run=run)
    sidecars: list[tuple[Path, str]] = []
    with tempfile.TemporaryDirectory(prefix="ci-promote-") as tmp:
        local = Path(tmp) / release_tree.RELEASE_JSON
        local.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
        sidecars.append((local, release_tree.RELEASE_JSON))
        if build.build_log is not None:
            sidecars.append((build.build_log, release_tree.BUILD_LOG))
        for src, name in sidecars:
            _place_sidecar(conn, src, staged=f"{lock_root}/staging/{ctx['job_key']}.{name}", dest=f"{incoming}/{name}")
    _run(
        conn,
        "\n".join(
            [
                f"chmod -R a+rX,a-w {q_incoming}",
                # Same parent: an atomic rename, which -n and -T keep from ever landing on or in an existing tree.
                f"mv -T -n {q_incoming} {q_prefix} || true",
                f'if [ -e {q_incoming} ]; then echo "{prefix} appeared meanwhile; left {incoming}" >&2; exit 1; fi',
                f"rm -f {q_staged}",
            ]
        ),
        f"Moving {incoming} onto {prefix}",
    )
    installed = release_tree.read_release_json(conn, prefix)
    if installed is None or installed.get("sha256") != build.sha256 or not release_tree.same_release(installed, ctx):
        raise CIError(f"{prefix}/{release_tree.RELEASE_JSON} does not read back as this release: {installed}")
    print(f"promoted {ctx.get('filename')} (sha256 {build.sha256}) to {prefix}")
    return receipt(ctx, prefix=prefix, sha256=build.sha256, action="promoted")


def _warn_unreachable(conn: Any, prefix: str) -> None:
    """Directories that were there already keep their modes; one others cannot enter hides the module."""
    closed = _run(
        conn,
        # As written, and with the links on the way resolved.
        f"p={shlex.quote(prefix)}\n"
        'for d in "$p" "$(realpath "$p")"; do\n'
        '  while [ "$d" != / ]; do\n'
        '    d=$(dirname "$d")\n'
        '    case "$(stat -L -c %A "$d")" in *[xt]) ;; *) echo "$d" ;; esac\n'
        "  done\n"
        "done | sort -u",
        "Checking who can reach the module",
    ).split()
    if closed:
        print(f"::warning::not everyone can reach {prefix}: {', '.join(closed)} cannot be entered by others")


def _place_sidecar(conn: Any, src: Path, *, staged: str, dest: str) -> None:
    """Send ``src`` to ``staged`` (ours, under the lock root), then move it to ``dest`` only while
    nothing (not even a dangling symlink) is there: never written through a link the archive made."""
    q_staged, q_dest = shlex.quote(staged), shlex.quote(dest)
    _run(conn, f"rm -f {q_staged}", f"Clearing {staged}")
    conn.sendfile(src, staged)
    _run(
        conn,
        "\n".join(
            [
                f"if [ -e {q_dest} ] || [ -L {q_dest} ]; then",
                f'  echo "{dest} exists already: the archive carries it; refusing to write through it" >&2',
                f"  rm -f {q_staged}; exit 1",
                "fi",
                f"mv -T -n {q_staged} {q_dest}",
                f'if [ -e {q_staged} ]; then rm -f {q_staged}; echo "{dest} appeared meanwhile" >&2; exit 1; fi',
            ]
        ),
        f"Writing {dest}",
    )


def canonical_remote_path(conn: Any, path: str) -> str:
    """``path`` on the cluster with every symlink resolved; its tail need not exist yet."""
    proc = conn.execute(["realpath", "-m", "--", path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    stdout, _stderr = proc.communicate()
    resolved = transfer.output_text(stdout).strip()
    if proc.returncode != 0 or not resolved.startswith("/"):
        raise CIError(f"could not resolve {path} on the cluster (realpath -m, exit {proc.returncode})")
    return resolved


def check_no_production_alias(conn: Any, prefix: str) -> None:
    """Refuse a prefix that reaches a production root through a symlink: the text of it does not show."""
    real = canonical_remote_path(conn, prefix)
    for root in production_roots():
        real_root = canonical_remote_path(conn, root)
        if real == real_root or real.startswith(real_root + "/"):
            raise CIError(
                f"the release prefix {prefix} is {real} on the cluster, under the production root {root}: "
                "refused without allow-production"
            )


def _warn_if_tested_elsewhere(archive_dir: Path, ctx: Mapping[str, Any], prefix: str) -> None:
    """The build configured for the prefix as its user expands it; under $SCRATCH that is another user's tree."""
    try:
        itest = json.loads((archive_dir / release_tree.itest_name(str(ctx["leg_id"]))).read_text())
    except (OSError, ValueError):
        return
    built_for = itest.get("prefix") if isinstance(itest, dict) else None
    if isinstance(built_for, str) and built_for and built_for != prefix:
        print(
            f"::warning::{ctx['prefix']} is {prefix} for this user, but the build configured and install-tested "
            f"for {built_for}: files that name their own prefix (pkg-config, compiled-in paths) point there"
        )


def run_promote(
    conn: Any,
    *,
    matrix_leg: str,
    archive_dir: Path,
    lock_root: str,
    receipt_dir: Path,
    timeout: int = release_lock.DEFAULT_LOCK_TIMEOUT,
    stale_minutes: int = release_lock.DEFAULT_LOCK_STALE_MINUTES,
    poll: int = release_lock.LOCK_POLL_SECONDS,
    env: Mapping[str, str] | None = None,
    allow_production: bool = False,
) -> dict[str, Any]:
    """The CLI's work: check the build on the runner, resolve the paths on the cluster, promote, write the receipt."""
    e = os.environ if env is None else env
    ctx = release_tree.release_context(matrix_leg)
    if ctx.get("mode") == "rehearsal":
        raise CIError("a rehearsal is never promoted")
    build = release_tree.check_local_build(archive_dir, ctx)
    if build.archive is not None:
        try:
            members = check_archive(build.archive, reserved=(release_tree.RELEASE_JSON, release_tree.BUILD_LOG))
        except ReleaseError as exc:
            raise CIError(str(exc)) from exc
        print(f"{build.archive.name}: {members} members, safe to unpack; sha256 {build.sha256}, install-tested")
    # A nightly has no business in a production tree, whatever the job allows.
    allow_production = allow_production and ctx.get("mode") != "nightly"
    prefix = resolve_remote_path(conn, str(ctx["prefix"]))
    root = resolve_remote_path(conn, check_lock_root(lock_root))
    if build.archive is not None:
        _warn_if_tested_elsewhere(archive_dir, ctx, prefix)
    try:
        check_install_prefix(prefix, allow_production=allow_production)
    except ReleaseError as exc:
        raise CIError(f"the release prefix {ctx['prefix']} is {prefix} on the cluster: {exc}") from exc
    if not allow_production:
        check_no_production_alias(conn, prefix)
    server, repo = e.get("GITHUB_SERVER_URL", ""), e.get("GITHUB_REPOSITORY", "")
    run = {
        "repository": repo,
        "run_url": f"{server}/{repo}/actions/runs/{e.get('GITHUB_RUN_ID', '')}" if server and repo else "",
        "attempt": e.get("GITHUB_RUN_ATTEMPT", ""),
    }
    result = promote(
        conn,
        ctx=ctx,
        build=build,
        prefix=prefix,
        lock_root=root,
        run_id=run_id_from_env(e),
        run=run,
        allow_production=allow_production,
        timeout=timeout,
        stale_minutes=stale_minutes,
        poll=poll,
    )
    _warn_unreachable(conn, prefix)
    receipt_dir.mkdir(parents=True, exist_ok=True)
    path = receipt_dir / f"receipt-{ctx['leg_id']}.json"
    path.write_text(json.dumps(result, indent=2) + "\n")
    write_outputs({"receipt": str(path)})
    return result
