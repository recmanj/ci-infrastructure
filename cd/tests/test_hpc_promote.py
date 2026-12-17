# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""hpc-promote, with this machine as the cluster: once, atomically, never over another tree."""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
import time
from pathlib import Path
from typing import Any

import pytest
from ci_infrastructure._errors import CIError
from test_hpc_release_archive import LocalConn, hpc_leg

from cd_infrastructure import legs
from cd_infrastructure.hpc import promote, release_lock, release_tree


@pytest.fixture(autouse=True)
def zstd(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a real zstd, a "compressed" archive is the plain tar."""
    if REAL_ZSTD:
        return
    bin_dir = tmp_path_factory.mktemp("bin")
    stub = bin_dir / "zstd"
    stub.write_text(
        "#!/bin/bash\n"
        'out=""; dc=0; file=""\n'
        "while [ $# -gt 0 ]; do\n"
        '  case "$1" in -o) out="$2"; shift ;; -dc) dc=1 ;; -q|-T0) ;; *) file="$1" ;; esac\n'
        "  shift\n"
        "done\n"
        'if [ "$dc" = 1 ]; then cat "$file"; else cat > "$out"; fi\n'
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")


#: Looked up before the stub goes on PATH.
REAL_ZSTD = shutil.which("zstd")


def _compress(plain: bytes) -> bytes:
    if REAL_ZSTD:
        return subprocess.run([REAL_ZSTD, "-q", "-c"], input=plain, capture_output=True, check=True).stdout
    return plain


def _tar(files: dict[str, bytes], modes: dict[str, int] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        dirs = sorted({str(Path(n).parent) for n in files} - {"."})
        for d in ["."] + [f"./{d}" for d in dirs]:
            info = tarfile.TarInfo(d)
            info.type, info.mode = tarfile.DIRTYPE, 0o755
            tar.addfile(info)
        for name, data in files.items():
            info = tarfile.TarInfo(f"./{name}")
            info.size, info.mode = len(data), (modes or {}).get(name, 0o755)
            tar.addfile(info, io.BytesIO(data))
    return _compress(buf.getvalue())


def build_dir(directory: Path, ctx: dict[str, Any], files: dict[str, bytes] | None = None, **tar_kw: Any) -> str:
    """The release-<job_key> artifact as build-on-hpc hands it over; the archive's digest."""
    directory.mkdir(parents=True, exist_ok=True)
    archive = directory / ctx["filename"]
    archive.write_bytes(_tar(files or {"bin/pkg-version": b"#!/bin/sh\necho 2.5.0\n"}, **tar_kw))
    digest = release_tree.sha256_file(archive)
    (directory / "SHA256SUMS").write_text(f"{digest}  {ctx['filename']}\n")
    itest = {"result": "passed", "sha256": digest, "job_key": ctx["job_key"], "sha": ctx["sha"]}
    (directory / f"itest-{ctx['leg_id']}.json").write_text(json.dumps(itest))
    (directory / "build-meta.json").write_text(json.dumps({"release": {"job_key": ctx["job_key"]}}))
    (directory / "build.log").write_text("the job's log\n")
    return digest


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh-output"))
    for k, v in {"GITHUB_RUN_ID": "77", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": "o/pkg"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    leg = hpc_leg(tmp_path)
    ctx = leg["_release"]
    return {
        "leg": leg,
        "ctx": ctx,
        "prefix": Path(ctx["prefix"]),
        "locks": tmp_path / "locks",
        "build": tmp_path / "release",
        "receipts": tmp_path / "receipts",
    }


def _promote(s: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return promote.run_promote(
        LocalConn(),
        matrix_leg=json.dumps(s["leg"]),
        archive_dir=s["build"],
        lock_root=str(s["locks"]),
        receipt_dir=s["receipts"],
        **kw,
    )


def _writable(root: Path) -> list[str]:
    return [str(p) for p in [root, *root.rglob("*")] if p.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)]


def _make_writable(root: Path) -> None:
    for p in [root, *root.rglob("*")]:
        p.chmod(p.stat().st_mode | stat.S_IWUSR)


@pytest.fixture(autouse=True)
def _cleanup_read_only(tmp_path: Path) -> Any:
    yield
    if tmp_path.exists():
        _make_writable(tmp_path)


def test_promote_installs_the_tested_bytes_read_only(setup: dict[str, Any]) -> None:
    digest = build_dir(setup["build"], setup["ctx"])
    receipt = _promote(setup)
    prefix: Path = setup["prefix"]
    assert (receipt["action"], receipt["sha256"], receipt["prefix"]) == ("promoted", digest, str(prefix))
    assert (prefix / "bin" / "pkg-version").read_text() == "#!/bin/sh\necho 2.5.0\n"
    installed = json.loads((prefix / ".release.json").read_text())
    assert installed["sha256"] == digest and installed["job_key"] == setup["ctx"]["job_key"]
    assert installed["run"]["run_url"] == "https://github.com/o/pkg/actions/runs/77"
    assert (prefix / "build.log").read_text() == "the job's log\n"
    assert _writable(prefix) == []
    # Nothing left behind: no incoming dir, lock or staged archive.
    assert not list(prefix.parent.glob(".*incoming*"))
    assert not (setup["locks"] / "promote" / "pkg").exists()
    assert not list((setup["locks"] / "staging").iterdir())
    written = json.loads((setup["receipts"] / f"receipt-{setup['ctx']['leg_id']}.json").read_text())
    assert written == receipt
    assert f"receipt={setup['receipts']}/receipt-{setup['ctx']['leg_id']}.json" in (
        Path(os.environ["GITHUB_OUTPUT"]).read_text()
    )


def test_everyone_can_read_a_promoted_tree_whatever_the_umask(setup: dict[str, Any], tmp_path: Path) -> None:
    build_dir(setup["build"], setup["ctx"])
    old = os.umask(0o077)
    try:
        _promote(setup)
    finally:
        os.umask(old)
    created = [p for p in setup["prefix"].parents if p.is_relative_to(tmp_path / "root")]
    for p in [*created, setup["prefix"], *setup["prefix"].rglob("*")]:
        want = 0o555 if p.is_dir() else 0o444
        assert p.stat().st_mode & want == want, p


def test_a_closed_directory_above_the_module_is_named(
    setup: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    build_dir(setup["build"], setup["ctx"])
    (tmp_path / "root").mkdir(mode=0o700)
    _promote(setup)
    [warning] = [line for line in capsys.readouterr().out.splitlines() if "not everyone can reach" in line]
    assert str(tmp_path / "root") in warning and "/pkg" not in warning.split(": ", 1)[1]


def test_a_closed_directory_behind_a_link_is_named(
    setup: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    build_dir(setup["build"], setup["ctx"])
    (tmp_path / "closed" / "open").mkdir(parents=True)
    (tmp_path / "closed").chmod(0o700)
    (tmp_path / "root").symlink_to(tmp_path / "closed" / "open")
    for _ in range(2):  # installed, then found installed
        _promote(setup)
        [warning] = [line for line in capsys.readouterr().out.splitlines() if "not everyone can reach" in line]
        assert str(tmp_path / "closed") in warning


def test_a_prefix_the_build_did_not_configure_for_is_warned_about(
    setup: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """Build and promote run as different users: a root under $SCRATCH expands differently for each."""
    build_dir(setup["build"], setup["ctx"])
    receipt = setup["build"] / f"itest-{setup['ctx']['leg_id']}.json"
    itest = json.loads(receipt.read_text())
    receipt.write_text(json.dumps({**itest, "prefix": str(setup["prefix"])}))
    _promote(setup)
    assert "the build configured" not in capsys.readouterr().out
    _make_writable(setup["prefix"].parent)
    shutil.rmtree(setup["prefix"])
    receipt.write_text(json.dumps({**itest, "prefix": "/scratch/citester/elsewhere"}))
    assert _promote(setup)["action"] == "promoted"
    assert "install-tested for /scratch/citester/elsewhere" in capsys.readouterr().out


def test_promoting_the_same_bytes_again_is_a_no_op(setup: dict[str, Any]) -> None:
    build_dir(setup["build"], setup["ctx"])
    _promote(setup)
    before = (setup["prefix"] / ".release.json").read_text()
    assert _promote(setup)["action"] == "already-present"
    assert (setup["prefix"] / ".release.json").read_text() == before


def test_other_bytes_of_the_same_release_are_refused(setup: dict[str, Any]) -> None:
    """A rebuild is never byte-identical (tar mtimes): an installed tree is never replaced."""
    build_dir(setup["build"], setup["ctx"])
    _promote(setup)
    shutil.rmtree(setup["build"])
    build_dir(setup["build"], setup["ctx"], {"bin/pkg-version": b"rebuilt\n"})
    with pytest.raises(CIError, match="from other bytes .*never replaced"):
        _promote(setup)
    assert (setup["prefix"] / "bin" / "pkg-version").read_text() == "#!/bin/sh\necho 2.5.0\n"


def test_another_release_at_the_prefix_is_refused(setup: dict[str, Any]) -> None:
    prefix: Path = setup["prefix"]
    prefix.mkdir(parents=True)
    (prefix / ".release.json").write_text(json.dumps({**release_tree.identity(setup["ctx"]), "sha": "f" * 40}))
    build_dir(setup["build"], setup["ctx"])
    with pytest.raises(CIError, match="holds another release"):
        _promote(setup)


def test_a_build_skipped_as_published_is_only_checked(setup: dict[str, Any]) -> None:
    build_dir(setup["build"], setup["ctx"])
    digest = _promote(setup)["sha256"]
    shutil.rmtree(setup["build"])
    installed = json.loads((setup["prefix"] / ".release.json").read_text())
    release_tree.write_already_published(setup["build"], installed)
    receipt = _promote(setup)
    assert (receipt["action"], receipt["sha256"]) == ("already-published", digest)


def test_a_build_skipped_as_published_refuses_a_prefix_changed_since(setup: dict[str, Any]) -> None:
    build_dir(setup["build"], setup["ctx"])
    _promote(setup)
    shutil.rmtree(setup["build"])
    installed = json.loads((setup["prefix"] / ".release.json").read_text())
    release_tree.write_already_published(setup["build"], {**installed, "sha256": "e" * 64})
    with pytest.raises(CIError, match="changed since the build job looked"):
        _promote(setup)


def test_a_build_skipped_as_published_needs_the_tree(setup: dict[str, Any]) -> None:
    release_tree.write_already_published(setup["build"], {**release_tree.identity(setup["ctx"]), "sha256": "d" * 64})
    with pytest.raises(CIError, match="is empty now: re-run all"):
        _promote(setup)


def test_what_an_interrupted_promote_left_is_removed(setup: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    prefix: Path = setup["prefix"]
    leftover = prefix.parent / f".{prefix.name}.incoming.66-1"
    (leftover / "bin").mkdir(parents=True)
    (leftover / "bin" / "half").write_text("x")
    for p in (leftover / "bin" / "half", leftover / "bin", leftover):
        p.chmod(0o555)
    build_dir(setup["build"], setup["ctx"])
    assert _promote(setup)["action"] == "promoted"
    assert not leftover.exists()
    assert "removing what an interrupted promote left" in capsys.readouterr().out


def test_the_kill_switch_stops_promote(setup: dict[str, Any]) -> None:
    setup["locks"].mkdir(parents=True)
    (setup["locks"] / "DISABLED").write_text("incident 42\n")
    build_dir(setup["build"], setup["ctx"])
    with pytest.raises(CIError, match="CD is disabled on this HPC: .*incident 42"):
        _promote(setup)
    assert not setup["prefix"].exists()


def _hand_made_lock(lock: Path, *, age_minutes: float) -> None:
    lock.mkdir(parents=True)
    (lock / "owner").write_text('{"run_id":"1-1","run_url":"https://github.com/o/pkg/actions/runs/1"}\n')
    old = time.time() - age_minutes * 60
    os.utime(lock / "owner", (old, old))
    os.utime(lock, (old, old))


def test_s3a_a_held_promote_lock_times_out_naming_its_holder(
    setup: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    _hand_made_lock(setup["locks"] / "promote" / "pkg", age_minutes=0)
    build_dir(setup["build"], setup["ctx"])
    with pytest.raises(CIError, match="waiting for the promote lock .*actions/runs/1"):
        _promote(setup, timeout=0)
    assert not setup["prefix"].exists()


def test_s3b_a_stale_promote_lock_is_broken(setup: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    _hand_made_lock(setup["locks"] / "promote" / "pkg", age_minutes=10)
    build_dir(setup["build"], setup["ctx"])
    assert _promote(setup, stale_minutes=5)["action"] == "promoted"
    assert "broke the stale lock" in capsys.readouterr().out


def test_an_unsafe_archive_is_refused_before_the_cluster_is_touched(setup: dict[str, Any]) -> None:
    build_dir(setup["build"], setup["ctx"], {"bin/su": b"x"}, modes={"bin/su": 0o4755})
    with pytest.raises(CIError, match="setuid"):
        _promote(setup)
    assert not setup["locks"].exists() and not setup["prefix"].exists()


def test_a_tampered_build_is_refused(setup: dict[str, Any]) -> None:
    build_dir(setup["build"], setup["ctx"])
    (setup["build"] / setup["ctx"]["filename"]).write_bytes(_tar({"bin/evil": b"x"}))
    with pytest.raises(CIError, match="is not the .* the build wrote"):
        _promote(setup)


def test_a_rehearsal_is_never_promoted(setup: dict[str, Any]) -> None:
    setup["leg"]["_release"] = {**setup["ctx"], "mode": "rehearsal"}
    with pytest.raises(CIError, match="never promoted"):
        _promote(setup)


def test_the_production_tree_is_refused(setup: dict[str, Any]) -> None:
    setup["leg"]["_release"] = {**setup["ctx"], "prefix": "/usr/local/apps/pkg/2.5.0-rc1/GNU/8.5"}
    build_dir(setup["build"], setup["leg"]["_release"])
    with pytest.raises(CIError, match="allow-production"):
        _promote(setup)


def test_a_symlink_into_the_production_tree_is_refused(
    setup: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prefix reads as a dry-run root; a directory above it is a link into the production tree."""
    production = tmp_path / "apps"
    production.mkdir()
    monkeypatch.setattr(promote, "production_roots", lambda: (str(production),))
    setup["prefix"].parents[2].mkdir(parents=True)
    setup["prefix"].parents[1].symlink_to(production, target_is_directory=True)
    build_dir(setup["build"], setup["ctx"])
    with pytest.raises(CIError, match="under the production root .*refused without allow-production"):
        _promote(setup)
    assert list(production.iterdir()) == []
    # The production root may be a link itself: both sides are resolved.
    link = tmp_path / "apps-link"
    link.symlink_to(production, target_is_directory=True)
    monkeypatch.setattr(promote, "production_roots", lambda: (str(link),))
    with pytest.raises(CIError, match="under the production root"):
        _promote(setup)
    assert list(production.iterdir()) == []


def test_a_symlink_made_while_promote_waits_for_its_lock_is_refused(
    setup: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    production = tmp_path / "apps"
    production.mkdir()
    monkeypatch.setattr(promote, "production_roots", lambda: (str(production),))
    build_dir(setup["build"], setup["ctx"])
    real, calls, locked = promote.check_no_production_alias, [], []

    def check_then_swap(conn: Any, prefix: str) -> None:
        locked.append((setup["locks"] / "promote" / "pkg").is_dir())
        real(conn, prefix)
        calls.append(prefix)
        if len(calls) == 1:  # after the check before the lock, before the one under it
            setup["prefix"].parents[2].mkdir(parents=True)
            setup["prefix"].parents[1].symlink_to(production, target_is_directory=True)

    monkeypatch.setattr(promote, "check_no_production_alias", check_then_swap)
    with pytest.raises(CIError, match="under the production root"):
        _promote(setup)
    assert len(calls) == 1 and list(production.iterdir()) == []
    assert locked == [False, True]


def test_allow_production_promotes_into_the_production_tree(
    setup: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    production = tmp_path / "apps"
    for module in (promote, legs):
        monkeypatch.setattr(module, "production_roots", lambda: (str(production),))
    prefix = production / "pkg" / "2.5.0-rc1" / "GNU" / "8.5"
    setup["leg"]["_release"] = {**setup["ctx"], "prefix": str(prefix)}
    build_dir(setup["build"], setup["leg"]["_release"])
    with pytest.raises(CIError, match="refused without allow-production"):
        _promote(setup)
    assert not production.exists()
    assert _promote(setup, allow_production=True)["action"] == "promoted"
    assert (prefix / "bin" / "pkg-version").is_file()


def test_the_default_lock_root_is_in_home(
    setup: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    build_dir(setup["build"], setup["ctx"])
    seen: list[str] = []
    real = release_lock.remote_lock

    def spy(conn: Any, **kw: Any) -> Any:
        seen.append(kw["lock_dir"])
        return real(conn, **kw)

    monkeypatch.setattr(release_lock, "remote_lock", spy)
    promote.run_promote(
        LocalConn(),
        matrix_leg=json.dumps(setup["leg"]),
        archive_dir=setup["build"],
        lock_root=release_lock.DEFAULT_LOCK_ROOT,
        receipt_dir=setup["receipts"],
    )
    assert seen == [f"{tmp_path}/home/.cd-locks/promote/pkg"]


@pytest.mark.parametrize("raw", ["", "~", "~/locks", "$HOME/.cd-locks", "/abs/locks", "$SCRATCH/l"])
def test_lock_roots(raw: str) -> None:
    assert promote.check_lock_root(raw).startswith(("$HOME", "/", "$SCRATCH"))


@pytest.mark.parametrize("raw", ["relative", "$HOME/../x", "$FOO/x", "/a b", "/x;rm"])
def test_bad_lock_roots(raw: str) -> None:
    with pytest.raises(CIError, match="lock root"):
        promote.check_lock_root(raw)


@pytest.mark.parametrize("name", [".release.json", "build.log"])
def test_an_archive_carrying_a_sidecar_name_is_refused(setup: dict[str, Any], name: str) -> None:
    """promote writes these two beside the tree; the archive may not put anything there first."""
    build_dir(setup["build"], setup["ctx"], {name: b"{}", "bin/x": b"x"})
    with pytest.raises(CIError, match=f"'./{name}': a reserved name"):
        _promote(setup)
    assert not setup["locks"].exists() and not setup["prefix"].exists()


def test_a_sidecar_is_never_written_through_a_link(tmp_path: Path) -> None:
    """Belt and braces behind the archive check: a link (even dangling) at the sidecar path stops promote."""
    incoming, outside = tmp_path / "incoming", tmp_path / "outside"
    incoming.mkdir()
    (incoming / "build.log").symlink_to(outside)
    src = tmp_path / "log"
    src.write_text("the job's log\n")
    (tmp_path / "staging").mkdir()
    staged = tmp_path / "staging" / "k.build.log"
    with pytest.raises(CIError, match="exists already: the archive carries it"):
        promote._place_sidecar(LocalConn(), src, staged=str(staged), dest=str(incoming / "build.log"))
    assert not outside.exists() and not staged.exists()
    promote._place_sidecar(LocalConn(), src, staged=str(staged), dest=str(incoming / "other.log"))
    assert (incoming / "other.log").read_text() == "the job's log\n" and not staged.exists()
    (incoming / "build.log").unlink()  # dangling: the read-only cleanup would trip on it


def test_a_symlinked_release_json_is_never_read(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    (tmp_path / "elsewhere.json").write_text("{}")
    (prefix / ".release.json").symlink_to(tmp_path / "elsewhere.json")
    with pytest.raises(CIError, match="is a symlink"):
        release_tree.read_release_json(LocalConn(), str(prefix))


class _FailingConn(LocalConn):
    """ssh itself fails (255) for every command, as when the cluster is unreachable."""

    def execute(self, command: Any, stdout: Any = None, stderr: Any = None, dryrun: bool = False) -> Any:
        return subprocess.Popen(
            ["bash", "-c", "echo 'ssh: connect to host hpc-login: Connection timed out' >&2; exit 255"],
            stdout=stdout,
            stderr=stderr,
        )


def test_an_unreadable_kill_switch_stops_promote(tmp_path: Path) -> None:
    """Exit 255 is not proof that DISABLED is absent: stop, naming why."""
    with pytest.raises(CIError, match=r"Cannot tell whether CD is disabled .*exit 255.*Connection timed out"):
        promote.check_kill_switch(_FailingConn(), str(tmp_path / "locks"))


def test_the_kill_switch_passes_only_on_a_clean_absent(tmp_path: Path) -> None:
    promote.check_kill_switch(LocalConn(), str(tmp_path / "locks"))
    (tmp_path / "locks").mkdir()
    (tmp_path / "locks" / "DISABLED").symlink_to(tmp_path / "nowhere")
    with pytest.raises(CIError, match="CD is disabled on this HPC"):
        promote.check_kill_switch(LocalConn(), str(tmp_path / "locks"))
    (tmp_path / "locks" / "DISABLED").unlink()  # dangling: the read-only cleanup would trip on it


def _nightly(setup: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, night: str) -> Path:
    """The leg as a nightly of ``night``, its $SCRATCH here; the directory of every nightly."""
    monkeypatch.setenv("SCRATCH", str(tmp_path / "scratch"))
    ctx = {
        **setup["ctx"],
        "mode": "nightly",
        "pkg_version": night,
        "prefix": f"$SCRATCH/cd-v3-nightly/pkg/{night}/GNU/8.5",
        "module": {"name": "pkg", "version": night, "tag": ""},
    }
    setup["ctx"] = setup["leg"]["_release"] = ctx
    build_dir(setup["build"], ctx)
    return tmp_path / "scratch" / "cd-v3-nightly" / "pkg"


def test_a_nightly_leaves_the_newest_seven(
    setup: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nights = _nightly(setup, tmp_path, monkeypatch, "nightly-20261215")
    for day in range(5, 15):
        (nights / f"nightly-202612{day:02}" / "GNU" / "8.5").mkdir(parents=True)
    # promote leaves its trees read-only.
    (nights / "nightly-20261205" / "GNU" / "8.5").chmod(0o555)
    # Nothing but a nightly's own directory goes: not a release, a look-alike, a file or a link's target.
    for other in ("2.5.0-rc1", "nightly-2026120", "nightly-20261201-mine"):
        (nights / other).mkdir()
    (nights / "nightly-20261202").write_text("a file")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (nights / "nightly-20261203").symlink_to(elsewhere, target_is_directory=True)
    assert _promote(setup)["action"] == "promoted"
    assert sorted(p.name for p in nights.iterdir()) == sorted(
        [f"nightly-202612{day:02}" for day in range(9, 16)]
        + ["2.5.0-rc1", "nightly-2026120", "nightly-20261201-mine", "nightly-20261202", "nightly-20261203"]
    )
    assert elsewhere.is_dir()


@pytest.mark.parametrize("allow_production", [False, True])
@pytest.mark.parametrize("link", ["package", "root"])
def test_a_nightly_directory_reached_through_a_link_is_not_touched(
    setup: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link: str, allow_production: bool
) -> None:
    """Another tree, production included: nothing is installed there, and nothing removed."""
    nights = _nightly(setup, tmp_path, monkeypatch, "nightly-20261215")
    target = tmp_path / "elsewhere"
    theirs = [target / ("pkg" if link == "root" else "") / f"nightly-202601{day:02}" for day in range(1, 12)]
    for path in theirs:
        path.mkdir(parents=True)
    at = nights if link == "package" else nights.parent
    at.parent.mkdir(parents=True)
    at.symlink_to(target, target_is_directory=True)
    before = sorted(str(p) for p in target.rglob("*"))
    with pytest.raises(CIError, match="through a link: nothing is installed or removed"):
        _promote(setup, allow_production=allow_production)
    assert sorted(str(p) for p in target.rglob("*")) == before


@pytest.mark.parametrize("at", ["", "GNU", "GNU/8.5"])
def test_a_link_below_the_package_is_not_followed_either(
    setup: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: str
) -> None:
    """The night linked to an older one: installed there, then removed with it, and called promoted."""
    nights = _nightly(setup, tmp_path, monkeypatch, "nightly-20261215")
    for day in range(1, 9):
        (nights / f"nightly-202612{day:02}" / "GNU").mkdir(parents=True)
    link = nights / "nightly-20261215" / at
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(nights / "nightly-20261201", target_is_directory=True)
    with pytest.raises(CIError, match="through a link: nothing is installed or removed"):
        _promote(setup)
    assert len([p for p in nights.iterdir() if p.is_dir() and not p.is_symlink()]) == (8 if at == "" else 9)


def test_a_name_with_a_newline_is_no_nightly(
    setup: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nights = _nightly(setup, tmp_path, monkeypatch, "nightly-20261215")
    for day in range(9, 15):
        (nights / f"nightly-202612{day:02}").mkdir(parents=True)
    (nights / "notes\nnightly-20261220").mkdir()
    _promote(setup)
    assert (nights / "nightly-20261209").is_dir() and len(list(nights.iterdir())) == 8


def test_one_version_holds_one_state_of_a_bundle(
    setup: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate ran again after a branch moved: the leg that had failed is not added to the first run's."""
    nights = _nightly(setup, tmp_path, monkeypatch, "nightly-20261215")

    def leg(compiler: str, bundle_id: str) -> dict[str, Any]:
        head = setup["ctx"]["prefix"].rsplit("/", 1)[0]
        ctx = {**setup["ctx"], "leg_id": f"hpc-{compiler}", "job_key": f"k-{compiler}-{bundle_id}"}
        ctx |= {"prefix": f"{head}/{compiler}", "bundle_id": bundle_id}
        setup["ctx"] = setup["leg"]["_release"] = ctx
        shutil.rmtree(setup["build"])
        build_dir(setup["build"], ctx)
        return _promote(setup)

    assert leg("8.5", "aaaaaaaa")["action"] == "promoted"
    with pytest.raises(CIError, match=r"has leg hpc-8.5 from other commits .*\(aaaaaaaa, ours bbbbbbbb\)"):
        leg("15.2", "bbbbbbbb")
    assert not (nights / "nightly-20261215" / "GNU" / "15.2").exists()
    assert leg("15.2", "aaaaaaaa")["action"] == "promoted"
    assert leg("15.2", "aaaaaaaa")["action"] == "already-present"


def test_scratch_itself_may_be_a_link(setup: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "scratch").symlink_to(tmp_path / "real", target_is_directory=True)
    _nightly(setup, tmp_path, monkeypatch, "nightly-20261215")
    assert _promote(setup)["action"] == "promoted"


def test_a_nightly_older_than_the_ones_kept_is_not_installed(
    setup: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It would be removed at once, with a receipt that says promoted."""
    nights = _nightly(setup, tmp_path, monkeypatch, "nightly-20261201")
    for day in range(2, 9):
        (nights / f"nightly-202612{day:02}").mkdir(parents=True)
    with pytest.raises(CIError, match="nightly-20261201 is older than the newest 7 nightlies"):
        _promote(setup)
    assert len(list(nights.iterdir())) == 7
    (nights / "nightly-20261208").rmdir()
    assert _promote(setup)["action"] == "promoted"
    assert (nights / "nightly-20261201").is_dir()


def test_a_release_removes_no_nightly(setup: dict[str, Any]) -> None:
    old = [setup["prefix"].parents[2] / f"nightly-202601{day:02}" for day in range(1, 12)]
    for path in old:
        path.mkdir(parents=True)
    build_dir(setup["build"], setup["ctx"])
    _promote(setup)
    assert all(path.is_dir() for path in old)


def test_old_nightlies_that_cannot_be_removed_do_not_fail_the_promote(
    setup: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    nights = _nightly(setup, tmp_path, monkeypatch, "nightly-20261215")
    for day in range(1, 8):
        (nights / f"nightly-202612{day:02}").mkdir(parents=True)
    real = promote._run

    def run(conn: Any, script: str, what: str) -> str:
        if what.startswith("Removing the old nightly"):
            raise CIError("no")
        return real(conn, script, what)

    monkeypatch.setattr(promote, "_run", run)
    assert _promote(setup)["action"] == "promoted"
    assert "::warning::no" in capsys.readouterr().out


def test_a_nightly_of_a_site_of_its_own_is_cleaned_there() -> None:
    ctx: dict[str, Any] = {"pkg_version": "nightly-20261215", "module": {"name": "pkg"}}
    for site in ("", "-ag-batch"):
        spec = f"{site}/pkg/nightly-20261215/GNU/15.2"
        ctx["prefix"] = f"$SCRATCH/cd-v3-nightly{spec}"
        assert promote.nightly_package_dir(ctx, f"/s/cd-v3-nightly{spec}") == f"/s/cd-v3-nightly{site}/pkg"


@pytest.mark.parametrize(
    ("version", "spec", "prefix"),
    [
        ("2.5.0-rc1", "$SCRATCH/cd-v3-nightly/pkg/2.5.0-rc1", "/s/cd-v3-nightly/pkg/2.5.0-rc1"),
        ("nightly-20261215", "/usr/local/apps/pkg/nightly-20261215", "/usr/local/apps/pkg/nightly-20261215"),
        ("nightly-20261215", "$SCRATCH/cd-v3-nightly/pkg/nightly-20261215/a", "/s/pkg/nightly-20261215/b"),
        ("nightly-20261215", "$SCRATCH/cd-v3-nightly/pkg/nightly-20261215", "/s/other/nightly-20261215"),
        ("nightly-20261215", "$SCRATCH/cd-v3-nightly/pkg/nightly-20261215x", "/s/pkg/nightly-20261215x"),
        ("nightly-20261215", "$SCRATCH/cd-v3-nightly/x/pkg/nightly-20261215", "/s/x/pkg/nightly-20261215"),
    ],
)
def test_only_a_nightlys_own_directory_is_ever_cleaned(version: str, spec: str, prefix: str) -> None:
    ctx = {"pkg_version": version, "prefix": spec, "module": {"name": "pkg"}}
    with pytest.raises(CIError, match="is not a nightly"):
        promote.nightly_package_dir(ctx, prefix)
