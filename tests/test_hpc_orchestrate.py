# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""HPC orchestration: reattach, the wait state machine, the sentinel pipeline and job-script rendering."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any, Final

import pytest
from click.testing import CliRunner
from conftest import FakeProc

from ci_infrastructure._errors import CIError
from ci_infrastructure.hpc import jobscript
from ci_infrastructure.hpc import orchestrate as orch
from ci_infrastructure.hpc.orchestrate import (
    GC_SUBDIRS,
    RemotePaths,
    Verdict,
    _echo_remote_output,
    _remote_sentinel_waiter,
    _require_nested_remote_path,
    _StatusReporter,
    drop_staging,
    find_active_job_by_name,
    format_job_status,
    last_stage,
    plan_remote_prefixes,
    query_job_status,
    report_quota,
    run_gc,
    submit_or_reattach,
    wait_for_job,
)
from ci_infrastructure.hpc.site import resolve_remote_path


class SqueueConnection:
    """`squeue` answers with `stdout`/`returncode`; every other command succeeds."""

    def __init__(self, stdout: bytes = b"", returncode: int = 0) -> None:
        self._squeue = FakeProc(stdout=stdout, returncode=returncode)

    def execute(self, command: Sequence[str], **_: object) -> FakeProc:
        return self._squeue if command and command[0] == "squeue" else FakeProc()


class LocalShell:
    """A troika site and connection in one, running commands locally."""

    def __init__(self, env: dict[str, str] | None = None) -> None:
        self._connection = self
        self.env = env or {}

    def execute(
        self, command: Sequence[str], stdout: int | None = None, stderr: int | None = None
    ) -> subprocess.Popen[bytes]:
        return subprocess.Popen(command, stdout=stdout, stderr=stderr, env={**os.environ, **self.env})


@pytest.mark.parametrize(
    ("spec", "remote", "locals_"),
    [
        ("", "", []),
        ("/run/a:/run/b;/run/c", "$CI_DEPS_DIR/a:$CI_DEPS_DIR/b:$CI_DEPS_DIR/c", ["/run/a", "/run/b", "/run/c"]),
        # a collision or an unsafe name falls back to the index
        ("/x/a:/y/a", "$CI_DEPS_DIR/0:$CI_DEPS_DIR/1", ["/x/a", "/y/a"]),
        ("/x/a b:/y/c", "$CI_DEPS_DIR/0:$CI_DEPS_DIR/1", ["/x/a b", "/y/c"]),
    ],
)
def test_plan_remote_prefixes_maps_local_dirs_to_cluster_deps(spec: str, remote: str, locals_: list[str]) -> None:
    assert plan_remote_prefixes(spec) == (remote, locals_)


def test_remote_paths_derive_layout_under_the_work_dir() -> None:
    paths = RemotePaths.derive("/ec/res4/scratch/me/ci", "art-abc-Release")
    assert paths.output == "/ec/res4/scratch/me/ci/hpc-jobs/art-abc-Release.out"
    assert paths.install == "/ec/res4/scratch/me/ci/install/art-abc-Release"
    assert paths.staging == "/ec/res4/scratch/me/ci/staging/art-abc-Release"


@pytest.mark.parametrize("spec", ["$SCRATCH/ci", "/ec/res4/scratch/me/ci"], ids=["variable", "literal"])
def test_resolve_remote_path(spec: str) -> None:
    conn = LocalShell({"SCRATCH": "/ec/res4/scratch/me"})
    assert resolve_remote_path(conn, spec) == "/ec/res4/scratch/me/ci"


@pytest.mark.parametrize("spec", ["$NOSCRATCH", "relative/ci"])
def test_resolve_remote_path_rejects_a_non_absolute_result(spec: str) -> None:
    with pytest.raises(CIError, match="not an absolute path"):
        resolve_remote_path(LocalShell(), spec)


@pytest.mark.parametrize("spec", ["$(touch /tmp/pwned)", "/tmp/x;rm -rf /", '/tmp/"; id; "', "/tmp/`id`"])
def test_resolve_remote_path_rejects_shell_metacharacters(spec: str) -> None:
    with pytest.raises(CIError, match="not allowed"):
        resolve_remote_path(LocalShell(), spec)


@pytest.mark.parametrize("remote_dir", ["/transfer-e2e-32144742771", "/scratch", "/", "//", "/tmp"])
def test_a_top_level_remote_dir_is_refused(remote_dir: str) -> None:
    with pytest.raises(CIError, match="HPC_CI_REMOTE_WORK_DIR"):
        _require_nested_remote_path("push-tree", remote_dir, remote_dir)


def test_a_nested_remote_dir_is_accepted() -> None:
    _require_nested_remote_path("push-tree", "/scratch/transfer-e2e-1", "/scratch/transfer-e2e-1")


@pytest.mark.parametrize(
    ("stdout", "returncode", "expected"),
    [(b"777\n", 0, 777), (b"", 0, None), (b"", 1, None), (b"902\n811\n", 0, 811)],
    ids=["one", "none", "squeue-error", "lowest-of-racers"],
)
def test_find_active_job_by_name(stdout: bytes, returncode: int, expected: int | None) -> None:
    conn = SqueueConnection(stdout, returncode)
    assert find_active_job_by_name(conn, job_name="ci-art", user=None) == expected


class _NoSubmitSite:
    def __init__(self) -> None:
        self._connection = SqueueConnection(b"777\n")

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"reattach must not call site.{name}")


def test_reattach_submits_and_ships_nothing(tmp_path: Path) -> None:
    shipped: list[str] = []
    jid, action = submit_or_reattach(
        site=_NoSubmitSite(),
        script_path=tmp_path / "job.sh",
        user=None,
        output="/scratch/out",
        job_name="ci-art",
        after_submit=lambda: shipped.append("x"),
    )
    assert (jid, action) == (777, "reattached")
    assert shipped == []


@pytest.mark.parametrize("verdict", ["SUCCESS", "FAILURE"])
def test_wait_returns_the_sentinel_verdict(verdict: Verdict) -> None:
    assert wait_for_job(sentinel_waiter=lambda _s: verdict, state_getter=lambda: "RUNNING") == verdict


@pytest.mark.parametrize("state", ["RUNNING", None], ids=["still-queued", "late-sentinel"])
def test_wait_succeeds_after_one_timed_out_window(state: str | None) -> None:
    calls: list[float] = []

    def waiter(seconds: float) -> Verdict | None:
        calls.append(seconds)
        return None if len(calls) == 1 else "SUCCESS"

    assert wait_for_job(sentinel_waiter=waiter, state_getter=lambda: state, guard_interval=1) == "SUCCESS"
    assert len(calls) == 2


def test_wait_declares_vanished_when_job_gone_without_sentinel() -> None:
    assert wait_for_job(sentinel_waiter=lambda _s: None, state_getter=lambda: None, guard_interval=1) == "VANISHED"


def test_wait_times_out() -> None:
    assert wait_for_job(sentinel_waiter=lambda _s: None, state_getter=lambda: "RUNNING", timeout=0) == "TIMEOUT"


def test_sentinel_waiter_does_not_report_success_for_a_missing_output(tmp_path: Path) -> None:
    wait = _remote_sentinel_waiter(LocalShell(), str(tmp_path / "not-created-yet.out"), 4242)
    assert wait(1.0) != "SUCCESS"


def test_sentinel_waiter_keeps_waiting_on_an_empty_output(tmp_path: Path) -> None:
    output = tmp_path / "job.out"
    output.touch()
    assert _remote_sentinel_waiter(LocalShell(), str(output), 4242)(1.0) is None


@pytest.mark.parametrize(
    ("sentinel", "expected"),
    [(jobscript.SENTINEL_SUCCESS, "SUCCESS"), (jobscript.SENTINEL_FAILURE, "FAILURE")],
)
def test_sentinel_waiter_reads_the_verdict_from_the_output(tmp_path: Path, sentinel: str, expected: str) -> None:
    output = tmp_path / "job.out"
    output.write_text(f"configuring...\nbuilding...\n{sentinel} 4242\n")
    assert _remote_sentinel_waiter(LocalShell(), str(output), 4242)(5.0) == expected


def test_sentinel_waiter_ignores_a_sentinel_from_another_job(tmp_path: Path) -> None:
    output = tmp_path / "job.out"
    output.write_text(f"{jobscript.SENTINEL_FAILURE} 1111\n")
    assert _remote_sentinel_waiter(LocalShell(), str(output), 2222)(1.0) is None


def test_last_stage_names_the_last_marker(tmp_path: Path) -> None:
    output = tmp_path / "job.out"
    output.write_text("ci-stage: configure\nci-stage: build\nci-stage: test\n1 test failed\nFinished: FAILURE 4242\n")
    assert last_stage(LocalShell(), str(output)) == "test"


def test_last_stage_is_none_without_a_marker_or_output(tmp_path: Path) -> None:
    output = tmp_path / "job.out"
    output.write_text("Finished: FAILURE 4242\n")
    assert last_stage(LocalShell(), str(output)) is None
    assert last_stage(LocalShell(), str(tmp_path / "missing.out")) is None


_REPO_BUILD: Final = """#!/bin/bash
#SBATCH --partition=compute
#SBATCH --time=00:30:00
module load prgenv/gnu cmake

cmake -B build -S . -DCMAKE_INSTALL_PREFIX="$CI_INSTALL_PREFIX"
cmake --build build --target install
ctest --test-dir build
"""


def _script(**kw: Any) -> str:
    args: dict[str, Any] = {
        "repo_script": _REPO_BUILD,
        "output_path": "/scratch/ci/art.out",
        "cmake_prefix_path": "/scratch/install/dep",
        "install_path": "/scratch/install/art",
        **kw,
    }
    return jobscript.render_job_script(**args)


def test_render_preserves_sbatch_and_injects_output() -> None:
    script = _script()
    lines = script.splitlines()
    assert lines[0] == "#!/bin/bash"
    assert "#SBATCH --partition=compute" in lines
    assert "#SBATCH --output=/scratch/ci/art.out" in script
    assert "#SBATCH --error=/scratch/ci/art.out" in script
    first_cmd = next(i for i, ln in enumerate(lines) if ln.startswith("cmake "))
    output_directive = next(i for i, ln in enumerate(lines) if ln.startswith("#SBATCH --output="))
    assert output_directive < first_cmd


def test_render_stamps_job_name_and_run_id_comment() -> None:
    script = _script(
        job_name="ci-pymath-abc-hpc-atos-gnu-py3.11-Release", staging_dir="/scratch/staging/art", run_id="99-1"
    )
    assert "#SBATCH --job-name=ci-pymath-abc-hpc-atos-gnu-py3.11-Release" in script
    assert "#SBATCH --comment=99-1" in script


def test_job_name_for_namespaces_the_artifact() -> None:
    assert jobscript.job_name_for("pymath-abc-Release") == "ci-pymath-abc-Release"


def test_render_injects_env_and_sentinels() -> None:
    script = _script(env={"OMP_NUM_THREADS": "8"})
    assert 'export CMAKE_PREFIX_PATH="/scratch/install/dep' in script
    assert 'export CI_INSTALL_PREFIX="/scratch/install/art"' in script
    assert 'export OMP_NUM_THREADS="8"' in script
    assert "trap _ci_on_err ERR" in script
    assert script.rstrip().endswith(f'echo "{jobscript.SENTINEL_SUCCESS} {jobscript.SENTINEL_JOB_ID}"')
    assert jobscript.SENTINEL_FAILURE in script


def test_render_reports_the_node_and_its_other_jobs(tmp_path: Path) -> None:
    script = _script(staging_dir="/scratch/staging/art", run_id="99-1")
    lines = script.splitlines()
    node_i = lines.index('echo "ci: node ${SLURMD_NODENAME:-?} job ${SLURM_JOB_ID:-?}"')
    assert (
        lines.index("trap _ci_on_err ERR")
        < node_i
        < next(i for i, ln in enumerate(lines) if ln.startswith("_ci_marker="))
    )
    block = tmp_path / "node.sh"
    block.write_text("set -euo pipefail\n" + "\n".join(jobscript._node_block()) + "\necho done\n")
    env = {"PATH": "/usr/bin:/bin", "SLURMD_NODENAME": "ac6-169"}
    proc = subprocess.run(["bash", str(block)], env=env, capture_output=True, text=True)
    assert proc.returncode == 0
    assert proc.stdout.splitlines()[-1] == "done"


def test_render_waits_for_marker_and_unpacks_when_staging_given() -> None:
    script = _script(staging_dir="/scratch/staging/art", run_id="99-1", marker_wait_timeout=1200)
    lines = script.splitlines()
    assert '_ci_marker="/scratch/staging/art/TRANSFER_COMPLETED"' in script
    assert "TRANSFER_COMPLETED_99-1" not in script
    assert "$(date +%s) + 1200" in script
    assert f'echo "{jobscript.SENTINEL_FAILURE} {jobscript.SENTINEL_JOB_ID}"' in script
    assert 'export CI_SOURCE_DIR="${TMPDIR:-/tmp}/ci-src-99-1"' in script
    assert 'zstd -dc "/scratch/staging/art/source.tar.zst" | tar -xf - -C "$CI_SOURCE_DIR"' in script
    cd_i = next(i for i, ln in enumerate(lines) if ln == 'cd "$CI_SOURCE_DIR"')
    first_cmd = next(i for i, ln in enumerate(lines) if ln.startswith("cmake "))
    assert cd_i < first_cmd
    trap_i = next(i for i, ln in enumerate(lines) if ln == "trap _ci_on_err ERR")
    marker_i = next(i for i, ln in enumerate(lines) if ln.startswith("_ci_marker="))
    assert trap_i < marker_i


def test_render_points_the_dep_paths_at_where_the_job_unpacks_them() -> None:
    script = _script(
        staging_dir="/s/staging/art",
        run_id="9-1",
        cmake_prefix_path="$CI_DEPS_DIR/eckit",
        ships_deps=True,
    )
    lines = script.splitlines()
    deps_i = lines.index('export CI_DEPS_DIR="${TMPDIR:-/tmp}/ci-deps-9-1"')
    assert deps_i < lines.index(
        'export CMAKE_PREFIX_PATH="$CI_DEPS_DIR/eckit${CMAKE_PREFIX_PATH:+:$CMAKE_PREFIX_PATH}"'
    )
    assert 'zstd -dc "/s/staging/art/deps.tar.zst" | tar -xf - -C "$CI_DEPS_DIR"' in lines
    assert "CI_DEPS_DIR" not in _script(staging_dir="/s/staging/art", run_id="9-1")


def test_render_starts_sccache_after_the_marker_and_reports_it_last() -> None:
    script = _script(staging_dir="/scratch/staging/art", run_id="99-1", sccache=True)
    lines = script.splitlines()
    unpack_i = next(i for i, ln in enumerate(lines) if ln == 'cd "$CI_SOURCE_DIR"')
    env_i = lines.index('  . "/scratch/staging/art/sccache.env"')
    first_cmd = next(i for i, ln in enumerate(lines) if ln.startswith("cmake "))
    assert unpack_i < env_i < first_cmd
    assert '  export PATH="/scratch/staging/art/tools:$PATH"' in lines
    assert "sccache --show-stats" in lines[-2]
    assert "sccache" not in _script(staging_dir="/scratch/staging/art", run_id="99-1")
    assert "sccache" not in _script(sccache=True)


@pytest.mark.parametrize(("starts", "launcher"), [(True, "sccache"), (False, "")])
@pytest.mark.parametrize("deps", [False, True])
def test_sccache_block_builds_uncached_when_sccache_does_not_start(
    tmp_path: Path, starts: bool, launcher: str, deps: bool
) -> None:
    staging = tmp_path / "staging"
    (staging / "tools").mkdir(parents=True)
    fake = staging / "tools" / "sccache"
    fake.write_text(f"#!/bin/sh\nexit {0 if starts else 2}\n")
    fake.chmod(0o755)
    (staging / "sccache.env").write_text(
        jobscript.sccache_env_file({"SCCACHE_BUCKET": "b", "AWS_ACCESS_KEY_ID": "k", "AWS_SECRET_ACCESS_KEY": "s"})
    )
    block = "\n".join(jobscript._sccache_block(str(staging)))
    out = subprocess.run(
        [
            "bash",
            "-euc",
            f'{block}\necho "$SCCACHE_BUCKET|${{CMAKE_CXX_COMPILER_LAUNCHER:-}}|$SCCACHE_BASEDIRS|'
            '${AWS_ACCESS_KEY_ID:-}${AWS_SECRET_ACCESS_KEY:-}"',
        ],
        capture_output=True,
        text=True,
        check=True,
        env={
            "PATH": "/usr/bin:/bin",
            "TMPDIR": str(tmp_path),
            "CI_SOURCE_DIR": f"{tmp_path}/ci-src-9-1",
            **({"CI_DEPS_DIR": f"{tmp_path}/ci-deps-9-1"} if deps else {}),
        },
    ).stdout
    deps_dir = f"{tmp_path}/ci-deps-9-1:" if deps else ""
    assert out.splitlines()[-1] == f"b|{launcher}|{tmp_path}/ci-src-9-1:{deps_dir}{tmp_path}:{staging}|"
    assert not (staging / "sccache.env").exists()


def test_sccache_env_file_quotes_values_and_skips_the_unset() -> None:
    env = {"SCCACHE_BUCKET": "b", "AWS_SECRET_ACCESS_KEY": "a'b $c", "SCCACHE_REGION": "", "HOME": "/h"}
    assert jobscript.sccache_env_file(env) == ("export SCCACHE_BUCKET=b\nexport AWS_SECRET_ACCESS_KEY='a'\"'\"'b $c'\n")


def test_render_omits_marker_wait_without_staging() -> None:
    script = _script()
    assert "CI_SOURCE_DIR" not in script
    assert "TRANSFER_COMPLETED" not in script


def test_render_without_shebang_still_starts_with_one() -> None:
    script = _script(repo_script="#SBATCH --time=00:10:00\necho hi\n")
    assert script.startswith("#!/bin/bash\n")
    assert "#SBATCH --time=00:10:00" in script


def test_jobscript_exports_ld_library_path_of_the_deps() -> None:
    script = _script(cmake_prefix_path="/s/deps/a:/s/deps/b")
    dirs = "/s/deps/a/lib64:/s/deps/a/lib:/s/deps/b/lib64:/s/deps/b/lib"
    assert f'export LD_LIBRARY_PATH="{dirs}${{LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}}"' in script
    assert "LD_LIBRARY_PATH" not in _script(cmake_prefix_path="")


def test_jobscript_exports_the_install_archive_path() -> None:
    assert 'export CI_INSTALL_ARCHIVE="/scratch/install/art.install.tar.zst"' in _script()
    assert jobscript.install_archive_path("/scratch/install/art") == "/scratch/install/art.install.tar.zst"


def test_gc_sweeps_every_tree_a_build_creates() -> None:
    build_dirs = {str(PurePosixPath(p).parent) for p in RemotePaths.derive("/scratch/ci", "art")}
    swept = {f"/scratch/ci/{sub}" for sub in GC_SUBDIRS}
    assert build_dirs <= swept, f"unswept build trees: {sorted(build_dirs - swept)}"
    # transfer-e2e holds smoke-test-hpc.yml's per-run trees, left behind on failure on purpose.
    assert swept - build_dirs == {"/scratch/ci/transfer-e2e"}


class _LocalConn:
    """Runs the remote command here, as troika's ssh connection would there."""

    def execute(self, argv: Sequence[str], dryrun: bool = False, **kwargs: Any) -> subprocess.Popen[bytes]:
        return subprocess.Popen(argv, **kwargs)


def _aged_tree(root: Path, old: float = 10 * 86400) -> None:
    for sub in ("staging", "install"):
        for name in ("old-a", "old-b", "fresh"):
            entry = root / sub / name
            entry.mkdir(parents=True)
            (entry / "f").write_text("x")
            if name.startswith("old"):
                past = entry.stat().st_mtime - old
                os.utime(entry, (past, past))


@pytest.mark.parametrize("dryrun", [True, False])
def test_gc_counts_what_it_removes(tmp_path: Path, capsys: pytest.CaptureFixture[str], dryrun: bool) -> None:
    _aged_tree(tmp_path)
    run_gc(_LocalConn(), remote_work_dir=str(tmp_path), older_than_days=7, dryrun=dryrun)
    out = capsys.readouterr().out
    verb = "would remove" if dryrun else "removed"
    assert f"gc: {tmp_path}/staging: {verb} 2 entries" in out
    assert f"gc: {tmp_path}/hpc-jobs: {verb} 0 entries" in out
    left = sorted(p.name for p in (tmp_path / "staging").iterdir())
    assert left == (["fresh", "old-a", "old-b"] if dryrun else ["fresh"])


def test_gc_one_day_removes_what_is_older_than_24_hours(tmp_path: Path) -> None:
    _aged_tree(tmp_path, old=1.5 * 86400)
    run_gc(_LocalConn(), remote_work_dir=str(tmp_path), older_than_days=1)
    assert sorted(p.name for p in (tmp_path / "staging").iterdir()) == ["fresh"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads unreadable directories")
def test_gc_fails_when_find_fails(tmp_path: Path) -> None:
    _aged_tree(tmp_path)
    (tmp_path / "staging").chmod(0)
    try:
        with pytest.raises(CIError, match="GC of .*/staging failed"):
            run_gc(_LocalConn(), remote_work_dir=str(tmp_path), older_than_days=7)
    finally:
        (tmp_path / "staging").chmod(0o755)


def test_drop_staging_removes_the_tree_and_releases_the_lock(tmp_path: Path) -> None:
    paths = RemotePaths.derive(str(tmp_path), "art")
    (Path(paths.staging) / "deps").mkdir(parents=True)
    Path(f"{paths.staging}.push.tar.zst").write_text("x")
    drop_staging(_LocalConn(), paths, run_id="1-1")
    assert sorted(p.name for p in tmp_path.rglob("*")) == ["locks", "staging"]


def test_drop_staging_only_warns_on_failure(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    class _Fails(_LocalConn):
        def execute(self, argv: Sequence[str], dryrun: bool = False, **kwargs: Any) -> subprocess.Popen[bytes]:
            return subprocess.Popen(["false"] if argv[0] == "rm" else argv, **kwargs)

    paths = RemotePaths.derive(str(tmp_path), "art")
    Path(paths.staging).mkdir(parents=True)
    drop_staging(_Fails(), paths, run_id="1-1")
    assert "::warning::submit-wait: could not remove" in capsys.readouterr().out
    assert Path(paths.staging).is_dir()


def test_report_quota_never_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    report_quota(_LocalConn(), str(tmp_path))
    assert capsys.readouterr().out.strip()


def test_echo_remote_output_swallows_read_errors(capsys: pytest.CaptureFixture[str]) -> None:
    class _Boom:
        def execute(self, *args: object, **kwargs: object) -> object:
            raise RuntimeError("connection dropped")

    _echo_remote_output(_Boom(), "/scratch/ci/hpc-jobs/pkg.out")
    assert "could not read job output" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("leg", "wanted"),
    [
        ({"cxx-compiler": "nvc++", "sccache": False}, False),
        ({"sccache": True}, True),
        ({"cxx-compiler": "g++-8"}, True),
        ({}, True),
    ],
)
def test_a_leg_opts_out_of_sccache(leg: dict[str, Any], wanted: bool) -> None:
    assert orch.sccache_wanted(json.dumps(leg) if leg else "") is wanted


@pytest.mark.parametrize("bad", ["a/b", "run;Gres=gres/ssdtmp:20G;", "a b", "x$(id)"])
def test_submit_wait_rejects_an_unsafe_run_id(tmp_path: Path, bad: str) -> None:
    result = CliRunner().invoke(
        orch.submit_wait,
        [
            *("--site", "hpc-batch", "--job-script", str(tmp_path / "build.sh"), "--artifact-name", "art"),
            *("--remote-work-dir", "/scratch/ci", "--local-install-path", str(tmp_path / "install")),
            *("--tar-dir", str(tmp_path / "tars"), "--run-id", bad),
        ],
    )
    assert result.exit_code != 0
    assert "not a safe path segment" in result.output


def test_every_cli_command_dispatches_through_the_group() -> None:
    """The composite actions call these names verbatim."""
    expected = {
        "submit-wait",
        "cancel",
        "gc",
        "fetch-tree",
        "push-tree",
        "remove-tree",
        "render",
        "promote",
        "sync-tag",
    }
    assert set(orch.main.commands) == expected
    runner = CliRunner()
    for name in sorted(expected):
        result = runner.invoke(orch.main, [name, "--help"])
        assert result.exit_code == 0, f"{name}: {result.output}"


@pytest.mark.parametrize(
    ("stdout", "returncode", "expected"),
    [
        (b"PENDING|Priority|2026-10-02T13:45:00\n", 0, ("PENDING", "Priority", "2026-10-02T13:45:00")),
        (b"", 0, None),
        (b"", 1, None),
        (b"garbage\n", 0, None),
    ],
    ids=["pending", "gone", "squeue-error", "unparsable"],
)
def test_query_job_status(stdout: bytes, returncode: int, expected: tuple[str, str, str] | None) -> None:
    assert query_job_status(SqueueConnection(stdout, returncode), 7) == expected


def test_query_job_status_never_raises() -> None:
    class Broken:
        def execute(self, *_a: object, **_k: object) -> FakeProc:
            raise OSError("ssh is down")

    assert query_job_status(Broken(), 7) is None


@pytest.mark.parametrize(
    ("status", "waited", "line"),
    [
        (
            ("PENDING", "Priority", "2026-10-02T13:45:00"),
            754,
            "job 7 PENDING (Priority), est. start 13:45, waiting 12m",
        ),
        (("PENDING", "None", "N/A"), 30, "job 7 PENDING waiting 0m"),
        (("RUNNING", "None", "2026-10-02T13:47:12"), 900, "job 7 RUNNING since 13:47"),
        (("COMPLETING", "None", "2026-10-02T13:47:12"), 60, "job 7 COMPLETING est. start 13:47, waiting 1m"),
    ],
    ids=["pending", "no-reason-no-start", "running", "completing"],
)
def test_format_job_status(status: tuple[str, str, str], waited: float, line: str) -> None:
    assert format_job_status(7, status, waited) == f"submit-wait: {line}"


def test_status_reporter_repeats_while_queued_and_reports_running_once(capsys: pytest.CaptureFixture[str]) -> None:
    answers = iter([b"PENDING|Priority|N/A\n", b"PENDING|Priority|N/A\n", b"RUNNING|None|N/A\n", b"RUNNING|None|N/A\n"])

    class Queue:
        def execute(self, *_a: object, **_k: object) -> FakeProc:
            return FakeProc(stdout=next(answers))

    report = _StatusReporter(Queue(), 7, clock=lambda: 0.0)
    for _ in range(4):
        report()
    assert capsys.readouterr().out.splitlines() == [
        "submit-wait: job 7 PENDING (Priority), waiting 0m",
        "submit-wait: job 7 PENDING (Priority), waiting 0m",
        "submit-wait: job 7 RUNNING",
    ]


def test_wait_for_job_ticks_each_interval() -> None:
    ticks: list[int] = []
    verdicts: list[Verdict | None] = [None, None, "SUCCESS"]
    verdict = wait_for_job(
        sentinel_waiter=lambda _s: verdicts.pop(0),
        state_getter=lambda: "RUNNING",
        guard_interval=1,
        on_tick=lambda: ticks.append(1),
    )
    assert (verdict, len(ticks)) == ("SUCCESS", 3)


def test_wait_for_job_ticks_more_often_than_it_checks_the_queue() -> None:
    ticks: list[int] = []
    checks: list[int] = []
    verdicts: list[Verdict | None] = [None, None, None, "SUCCESS"]

    def state() -> str:
        checks.append(1)
        return "RUNNING"

    verdict = wait_for_job(
        sentinel_waiter=lambda _s: verdicts.pop(0),
        state_getter=state,
        guard_interval=1000,
        on_tick=lambda: ticks.append(1),
        tick_interval=30,
    )
    assert (verdict, len(ticks), len(checks)) == ("SUCCESS", 4, 0)


def test_jobscript_puts_the_declared_dirs_on_path() -> None:
    script = _script(path_dirs=["/s/deps/eccodes/bin", "/s/deps/x/libexec"])
    assert 'export PATH="/s/deps/eccodes/bin:/s/deps/x/libexec:$PATH"' in script
    assert "export PATH=" not in _script()


def test_declared_path_dirs_follow_their_dep_onto_the_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUNNER_TEMP", "/r")
    leg = (
        '{"_resolved": {"deps": ['
        '{"install-path": "$RUNNER_TEMP/install/eccodes", "add-to-path": ["bin"]},'
        '{"install-path": "$RUNNER_TEMP/install/eckit", "add-to-path": []}]}}'
    )
    on_cluster = {"/r/install/eccodes": "/s/deps/eccodes", "/r/install/eckit": "/s/deps/eckit"}
    assert orch.deps_path_dirs(leg, on_cluster) == ["/s/deps/eccodes/bin"]
    assert orch.deps_path_dirs("", on_cluster) == []


def test_jobscript_sets_the_declared_env() -> None:
    script = _script(dep_env={"PLUGINS_MANIFEST_PATH": "/s/deps/orca/share/plugins"})
    assert 'export PLUGINS_MANIFEST_PATH="/s/deps/orca/share/plugins"' in script
    assert "PLUGINS_MANIFEST_PATH" not in _script()


def test_declared_env_follows_its_dep_onto_the_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUNNER_TEMP", "/r")
    leg = (
        '{"_resolved": {"deps": ['
        '{"install-path": "$RUNNER_TEMP/install/orca",'
        ' "set-env": {"PLUGINS_MANIFEST_PATH": "{prefix}/share/plugins"}},'
        '{"install-path": "$RUNNER_TEMP/install/eckit"}]}}'
    )
    on_cluster = {"/r/install/orca": "/s/deps/orca", "/r/install/eckit": "/s/deps/eckit"}
    assert orch.deps_env(leg, on_cluster) == {"PLUGINS_MANIFEST_PATH": "/s/deps/orca/share/plugins"}
    assert orch.deps_env("", on_cluster) == {}


def test_stop_local_submitters_signals_only_this_artifacts_submit_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def proc(pid: int, *argv: str) -> None:
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")

    proc(101, "python", "-m", "ci_infrastructure.hpc", "submit-wait", "--artifact-name", "art")
    proc(102, "python", "-m", "ci_infrastructure.hpc", "submit-wait", "--artifact-name", "art-other")
    proc(103, "python", "-m", "ci_infrastructure.hpc", "cancel", "--artifact-name", "art")
    killed: list[int] = []

    def kill(pid: int, _sig: int) -> None:
        killed.append(pid)
        (tmp_path / str(pid) / "cmdline").unlink()
        (tmp_path / str(pid)).rmdir()

    monkeypatch.setattr(os, "kill", kill)
    orch.stop_local_submitters("art", proc_root=tmp_path, timeout=1)
    assert killed == [101]


def test_cancel_stops_the_submitter_then_cancels_the_job_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(orch, "stop_local_submitters", lambda name: calls.append(("stop", name)))
    monkeypatch.setattr(orch, "load_site", lambda *_a, **_k: type("Site", (), {"_connection": None})())
    monkeypatch.setattr(orch, "resolve_remote_path", lambda _conn, path: path.replace("$SCRATCH", "/scratch"))
    monkeypatch.setattr(orch, "find_active_job_by_name", lambda _conn, job_name, user: 42)

    def cancel_job(**kw: Any) -> tuple[int, None]:
        calls.append(("cancel", kw["jid"], kw["output"]))
        return 0, None

    monkeypatch.setattr(orch, "cancel_job", cancel_job)

    result = CliRunner().invoke(
        orch.main, ["cancel", "--site", "hpc-batch", "--artifact-name", "art", "--remote-work-dir", "$SCRATCH/ci"]
    )
    assert result.exit_code == 0, result.output
    assert calls == [("stop", "art"), ("cancel", 42, "/scratch/ci/hpc-jobs/art.out")]


def test_parse_job_env_keeps_values_verbatim() -> None:
    assert orch.parse_job_env("A=1\n\n  PREFIX=$HPCPERM/x=y  \n") == {"A": "1", "PREFIX": "$HPCPERM/x=y"}
    assert orch.parse_job_env("") == {}


@pytest.mark.parametrize("bad", ["NOEQUALS", "1A=x", "A B=x", "CI_INSTALL_PREFIX=/x", 'A="x"', "A=`id`", "A=x\\y"])
def test_parse_job_env_rejects(bad: str) -> None:
    with pytest.raises(CIError):
        orch.parse_job_env(bad)


def test_submit_wait_exports_env_in_the_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "build.sh").write_text("#!/bin/bash\necho hi\n")
    monkeypatch.setattr(orch, "load_site", lambda *_a, **_kw: SimpleNamespace(_connection=None))
    monkeypatch.setattr(orch, "_resolve_reported", lambda _what, _conn, path: path)
    rendered: list[str] = []

    def stop(script_path: Path, text: str) -> None:
        rendered.append(text)
        raise SystemExit(0)

    monkeypatch.setattr(orch, "write_job_script", stop)
    result = CliRunner().invoke(
        orch.submit_wait,
        [
            *("--site", "hpc-batch", "--job-script", str(tmp_path / "build.sh"), "--artifact-name", "art"),
            *("--remote-work-dir", "/scratch/ci", "--local-install-path", str(tmp_path / "install")),
            *("--tar-dir", str(tmp_path / "tars"), "--dryrun", "--env", "PREFIX=$HPCPERM/apps"),
        ],
    )
    assert result.exit_code == 0, result.output
    assert 'export PREFIX="$HPCPERM/apps"' in rendered[0]
