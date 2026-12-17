# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""build-release-on-hpc: prepare, ci-infrastructure's own submit-wait, fetch; never via the artifact store."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from ci_infrastructure import s3_store
from ci_infrastructure._errors import CIError
from ci_infrastructure.hpc import jobscript, orchestrate
from click.testing import CliRunner, Result
from release_fixtures import HPC_LEG, RPM_LEG, write_release_repo

from cd_infrastructure import legs
from cd_infrastructure.detect import ReleaseEvent
from cd_infrastructure.hpc import __main__ as hpc_cli
from cd_infrastructure.hpc import release_tree
from cd_infrastructure.version import parse_tag

SHA = "0123456789abcdef0123456789abcdef01234567"


class LocalConn:
    """troika's connection, with the cluster being this machine."""

    def __init__(self) -> None:
        self.fetched: list[str] = []

    def execute(self, command: Any, stdout: Any = None, stderr: Any = None, dryrun: bool = False) -> Any:
        return subprocess.Popen([str(c) for c in command], stdout=stdout, stderr=stderr)

    def getfile(self, src: Any, dst: Any, dryrun: bool = False) -> None:
        self.fetched.append(str(src))
        shutil.copyfile(src, dst)

    def sendfile(self, src: Any, dst: Any, dryrun: bool = False) -> None:
        shutil.copyfile(src, dst)


def hpc_leg(tmp_path: Path, tag: str = "2.5.0-rc1") -> dict[str, Any]:
    """The HPC release leg as the gate hands it over, installing under ``<tmp_path>/root``."""
    rm = legs.load(write_release_repo(tmp_path / "repo", leg=RPM_LEG + HPC_LEG))
    event = ReleaseEvent(version=parse_tag(tag), sha=SHA, head_sha=SHA)
    [leg] = legs.expand(rm, ["release-hpc"], event, hpc_root=str(tmp_path / "root"))["release-hpc"]
    return leg


def write_job_output(
    install_dir: Path, ctx: dict[str, Any], *, itest: bool = True, itest_over: dict[str, Any] | None = None
) -> str:
    """What the release job leaves beside CI_INSTALL_ARCHIVE; the archive's digest."""
    archive = Path(jobscript.install_archive_path(str(install_dir)))
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_bytes(b"pretend tar.zst " + ctx["job_key"].encode())
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    Path(f"{archive}.sha256").write_text(digest + "\n")
    Path(f"{archive}.modules").write_text("gcc/8.5.0\n")
    Path(f"{archive}.build-meta.json").write_text(json.dumps({"release": {"job_key": ctx["job_key"]}}))
    if itest:
        receipt = {
            "result": "passed",
            "sha256": digest,
            "job_key": ctx["job_key"],
            "sha": ctx["sha"],
            **(itest_over or {}),
        }
        Path(f"{archive}.itest.json").write_text(json.dumps(receipt))
    return digest


def install(prefix: Path, ctx: dict[str, Any], sha256: str = "d" * 64, **over: Any) -> None:
    prefix.mkdir(parents=True)
    (prefix / release_tree.RELEASE_JSON).write_text(
        json.dumps({**release_tree.identity(ctx), "sha256": sha256, **over})
    )


# --- fetch and check ------------------------------------------------------------------------------------------


def test_fetch_archive_takes_the_archive_and_its_sidecars_unpacked_never(tmp_path: Path) -> None:
    ctx = hpc_leg(tmp_path)["_release"]
    digest = write_job_output(tmp_path / "remote" / "install" / "key", ctx)
    out = tmp_path / "out"
    build = release_tree.fetch_archive(
        LocalConn(), remote_install_dir=str(tmp_path / "remote" / "install" / "key"), local_dir=out, ctx=ctx
    )
    assert (build.state, build.sha256, build.archive) == ("build", digest, out / ctx["filename"])
    assert sorted(p.name for p in out.iterdir()) == sorted(
        [ctx["filename"], "SHA256SUMS", "build-meta.json", "modules.txt", f"itest-{ctx['leg_id']}.json"]
    )
    assert (out / "SHA256SUMS").read_text() == f"{digest}  {ctx['filename']}\n"
    # Byte for byte what the job wrote.
    assert (out / ctx["filename"]).read_bytes().startswith(b"pretend tar.zst")


def test_an_archive_without_its_install_test_is_refused(tmp_path: Path) -> None:
    ctx = hpc_leg(tmp_path)["_release"]
    write_job_output(tmp_path / "remote" / "install" / "key", ctx, itest=False)
    with pytest.raises(CIError, match="no install test receipt"):
        release_tree.fetch_archive(
            LocalConn(),
            remote_install_dir=str(tmp_path / "remote" / "install" / "key"),
            local_dir=tmp_path / "o",
            ctx=ctx,
        )


@pytest.mark.parametrize(
    ("over", "match"),
    [
        ({"sha256": "e" * 64}, "install test passed sha256"),
        ({"result": "failed"}, "did not pass"),
        ({"job_key": "other"}, "install test is of job other"),
        ({"sha": "f" * 40}, "install test is of job"),
    ],
)
def test_an_install_test_of_something_else_is_refused(tmp_path: Path, over: dict[str, str], match: str) -> None:
    ctx = hpc_leg(tmp_path)["_release"]
    write_job_output(tmp_path / "remote" / "install" / "key", ctx, itest_over=over)
    with pytest.raises(CIError, match=match):
        release_tree.fetch_archive(
            LocalConn(),
            remote_install_dir=str(tmp_path / "remote" / "install" / "key"),
            local_dir=tmp_path / "o",
            ctx=ctx,
        )


def test_an_archive_changed_after_the_job_is_refused(tmp_path: Path) -> None:
    ctx = hpc_leg(tmp_path)["_release"]
    write_job_output(tmp_path / "remote" / "install" / "key", ctx)
    out = tmp_path / "o"
    release_tree.fetch_archive(
        LocalConn(), remote_install_dir=str(tmp_path / "remote" / "install" / "key"), local_dir=out, ctx=ctx
    )
    (out / ctx["filename"]).write_bytes(b"other bytes")
    with pytest.raises(CIError, match="is not the .* the build wrote"):
        release_tree.check_local_build(out, ctx)


# --- the prefix on the cluster ---------------------------------------------------------------------------------


def test_probe_prefix(tmp_path: Path) -> None:
    ctx = hpc_leg(tmp_path)["_release"]
    prefix = tmp_path / "root" / "pkg" / "2.5.0-rc1" / "GNU" / "8.5"
    assert release_tree.probe_prefix(LocalConn(), str(prefix), ctx) == ("build", None)
    install(prefix, ctx)
    state, installed = release_tree.probe_prefix(LocalConn(), str(prefix), ctx)
    assert state == "already-published" and installed is not None and installed["sha256"] == "d" * 64


def test_probe_prefix_refuses_another_release_there(tmp_path: Path) -> None:
    ctx = hpc_leg(tmp_path)["_release"]
    prefix = tmp_path / "p"
    install(prefix, ctx, sha="f" * 40)
    with pytest.raises(CIError, match="holds another release .*tag a new rc"):
        release_tree.probe_prefix(LocalConn(), str(prefix), ctx)


def test_a_prefix_without_release_json_is_never_taken_over(tmp_path: Path) -> None:
    ctx = hpc_leg(tmp_path)["_release"]
    (tmp_path / "p" / "bin").mkdir(parents=True)
    with pytest.raises(CIError, match="no readable .release.json"):
        release_tree.probe_prefix(LocalConn(), str(tmp_path / "p"), ctx)


# --- prepare, CI's submit-wait, fetch ------------------------------------------------------------------------------


class _Site:
    def __init__(self) -> None:
        self._connection = LocalConn()


class Build:
    """The three steps of build-release-on-hpc, with this machine as the cluster. submit-wait is
    ci-infrastructure's, called as its build-on-hpc action calls it; only SLURM is a stub."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.leg = hpc_leg(tmp_path)
        self.repo_script = tmp_path / "repo" / ".ci" / "build.sh.j2"
        self.work = tmp_path / "work"
        self.archive_dir = tmp_path / "release"
        self.tmp = tmp_path
        self.out = tmp_path / "gh-output"
        self.script = ""
        self.submitted = 0
        self.joined = ""  # the build_id of a job an earlier attempt started
        monkeypatch.setenv("GITHUB_OUTPUT", str(self.out))

        def no_store(name: str) -> bool:
            raise AssertionError("a release must not touch the artifact store")

        def submit(**kw: Any) -> tuple[int, str]:
            self.submitted += 1
            self.script = Path(kw["script_path"]).read_text()
            found = re.search(r'"build_id": %s,\\n\' \'"([0-9a-f]{64})"\'', self.script)
            assert found
            over = {"build_id": self.joined or found[1]}
            write_job_output(self.work / "install" / self.outputs()["artifact-name"], self.ctx, itest_over=over)
            Path(kw["output"]).parent.mkdir(parents=True, exist_ok=True)
            Path(kw["output"]).write_text("the job's log\n")
            return 7, "submitted"

        monkeypatch.setattr(s3_store, "object_exists", no_store)
        for module in (orchestrate, hpc_cli):
            monkeypatch.setattr(module, "load_site", lambda *a, **k: _Site())
            monkeypatch.setattr(module, "ensure_batch_site", lambda *a: None)
        monkeypatch.setattr(orchestrate, "submit_or_reattach", submit)
        monkeypatch.setattr(orchestrate, "wait_for_job", lambda **kw: "SUCCESS")
        monkeypatch.setattr(orchestrate, "_stream_job_output", lambda *a: None)
        monkeypatch.setattr(orchestrate, "_stop_stream", lambda *a: None)
        monkeypatch.setattr(orchestrate, "_install_cancel_handler", lambda *a: None)

    @property
    def ctx(self) -> dict[str, Any]:
        ctx: dict[str, Any] = self.leg["_release"]
        return ctx

    def outputs(self) -> dict[str, str]:
        return dict(line.split("=", 1) for line in self.out.read_text().splitlines() if "=" in line)

    def prepare(self, *extra: str, work: Path | None = None) -> Result:
        args = ["prepare", "--site", "hpc-batch", "--job-script", str(self.repo_script)]
        args += ["--matrix-leg", json.dumps(self.leg), "--remote-work-dir", str(work or self.work)]
        args += ["--script-dir", str(self.tmp / "script"), "--archive-dir", str(self.archive_dir), *extra]
        return CliRunner().invoke(hpc_cli.main, args)

    def submit_wait(self) -> Result:
        args = ["submit-wait", "--site", "hpc-batch", "--job-script", self.outputs()["job-script"]]
        args += ["--artifact-name", self.outputs()["artifact-name"], "--remote-work-dir", str(self.work)]
        args += ["--local-install-path", str(self.tmp / "local"), "--tar-dir", str(self.tmp / "tars"), "--no-publish"]
        return CliRunner().invoke(orchestrate.main, args)

    def fetch(self) -> Result:
        args = ["fetch", "--site", "hpc-batch", "--matrix-leg", json.dumps(self.leg)]
        args += ["--remote-work-dir", str(self.work), "--archive-dir", str(self.archive_dir)]
        return CliRunner().invoke(hpc_cli.main, [*args, "--build-id", self.outputs()["build-id"]])


@pytest.fixture
def build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Build:
    return Build(tmp_path, monkeypatch)


def test_a_release_is_built_by_cis_submit_wait_and_its_archive_fetched(build: Build) -> None:
    for step in (build.prepare, build.submit_wait, build.fetch):
        result = step()
        assert result.exit_code == 0, result.output
    out = build.outputs()
    assert out["release-state"] == "build"
    assert out["archive-sha256"] == release_tree.sha256_file(build.archive_dir / build.ctx["filename"])
    assert (build.archive_dir / "build.log").read_text() == "the job's log\n"
    assert build.submitted == 1
    lines = build.script.splitlines()
    # The job script names the prefix as expanded on the cluster, and knows the CI work dir,
    # whose trees its install test refuses in a RUNPATH.
    assert f"release_prefix={build.ctx['prefix']}" in lines
    assert f"export CI_WORK_DIR={build.work}" in lines
    # The recipe's #SBATCH lines stay in the script's head, where sbatch reads them.
    body = next(i for i, line in enumerate(lines) if line and not line.startswith("#"))
    assert "#SBATCH --time=01:00:00" in lines[:body]
    assert not [line for line in lines[body:] if line.startswith("#SBATCH")]


@pytest.mark.parametrize("sub", ["", "root"], ids=["holds-the-root", "is-the-root"])
def test_a_prefix_inside_the_work_dir_is_refused(build: Build, tmp_path: Path, sub: str) -> None:
    result = build.prepare(work=tmp_path / sub)
    assert result.exit_code != 0
    assert "inside the CI work dir" in result.output and "the nightly gc sweeps it" in result.output


def test_a_release_installed_already_is_not_built(build: Build) -> None:
    install(Path(build.ctx["prefix"]), build.ctx, sha256="a" * 64)
    result = build.prepare()
    assert result.exit_code == 0, result.output
    out = build.outputs()
    assert (out["release-state"], out["archive-sha256"]) == ("already-published", "a" * 64)
    assert "job-script" not in out
    assert sorted(p.name for p in build.archive_dir.iterdir()) == ["state.json"]
    assert release_tree.check_local_build(build.archive_dir, build.ctx).state == "already-published"


def test_another_release_at_the_prefix_is_refused(build: Build) -> None:
    install(Path(build.ctx["prefix"]), build.ctx, job_key="pkg-2.5.0-rc1-hpc-hpc-atos-gnu-gxx-8-ffffffff")
    result = build.prepare()
    assert result.exit_code != 0
    assert "holds another release" in result.output


def test_a_rehearsal_never_looks_at_the_prefix(build: Build) -> None:
    build.leg["_release"] = {**build.ctx, "mode": "rehearsal"}
    install(Path(build.ctx["prefix"]), build.ctx, sha="f" * 40)
    result = build.prepare()
    assert result.exit_code == 0, result.output
    assert build.outputs()["release-state"] == "build"


def test_only_an_hpc_release_leg_of_one_package_is_built(build: Build) -> None:
    leg = build.leg
    build.leg = {k: v for k, v in leg.items() if k != "_release"}
    assert "hpc-module release leg" in build.prepare().output
    build.leg = {**leg, "_resolved": {"packages": {"a": {}, "b": {}}}}
    assert "publishes several is refused" in build.prepare().output


def test_a_production_prefix_needs_allow_production(build: Build, tmp_path: Path) -> None:
    rm = legs.load(write_release_repo(tmp_path / "prod-repo", leg=RPM_LEG + HPC_LEG))
    event = ReleaseEvent(version=parse_tag("2.5.0-rc1"), sha=SHA, head_sha=SHA)
    [build.leg] = legs.expand(rm, ["release-hpc"], event, hpc_root="/usr/local/apps", allow_production=True)[
        "release-hpc"
    ]
    assert build.ctx["prefix"].startswith("/usr/local/apps/")
    result = build.prepare()
    assert result.exit_code != 0
    assert "refused without allow-production" in result.output
    assert build.prepare("--allow-production").exit_code == 0


def test_a_build_that_says_it_is_another_is_refused(build: Build) -> None:
    build.joined = "0" * 64
    assert build.prepare().exit_code == 0
    assert build.submit_wait().exit_code == 0
    result = build.fetch()
    assert result.exit_code != 0
    assert "not of this run's script and source deps" in result.output


def test_a_rerun_with_other_inputs_shares_nothing_with_the_attempt_before(build: Build, tmp_path: Path) -> None:
    """CI's submit-wait joins a job, and keeps staged files, by the artifact name alone."""
    names = []
    for flag in ("-O2", "-O3"):
        build.leg["c-flags"] = flag
        assert build.prepare().exit_code == 0
        names.append(build.outputs()["artifact-name"])
    assert names[0] != names[1] and all(n.startswith(build.ctx["job_key"] + "-") for n in names)


def test_the_build_id_names_the_script_and_the_source_deps(build: Build, tmp_path: Path) -> None:
    def build_id(*extra: str, work: Path | None = None) -> str:
        assert build.prepare(*extra, work=work).exit_code == 0
        return build.outputs()["build-id"]

    dep = tmp_path / "ecbuild"
    git = ["git", "-C", str(dep), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", str(dep)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "a"], check=True)
    ids = [build_id(), build_id(work=tmp_path / "work2"), build_id("--cmake-prefix-path", str(dep))]
    assert build_id("--cmake-prefix-path", str(dep)) == ids[-1]
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "b"], check=True)
    ids.append(build_id("--cmake-prefix-path", str(dep)))
    assert len(set(ids)) == 4


def test_a_refused_recipe_is_refused_for_a_release_installed_already(build: Build) -> None:
    install(Path(build.ctx["prefix"]), build.ctx)
    build.repo_script.write_text(build.repo_script.read_text() + "{% block verify %}{% endblock %}\n")
    result = build.prepare()
    assert result.exit_code != 0
    assert "release-owned block(s) 'verify'" in result.output


def test_a_recipe_may_read_the_work_dir(build: Build) -> None:
    block = "{% block set_environment %}\\necho {{ release.work_dir }}\\n{% endblock %}\\n"
    build.repo_script.write_text(build.repo_script.read_text() + block.replace("\\n", "\n"))
    assert build.prepare().exit_code == 0
