# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""What every action must keep to, so that pinning one to a commit pins all of it."""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

ACTIONS: Final = Path(__file__).resolve().parents[1] / "actions"
ROOT: Final = ACTIONS.parent
OURS: Final = "ecmwf/ci-infrastructure/cd/actions/"
CIS: Final = "ecmwf/ci-infrastructure/actions/"
PATHS: Final = sorted(ACTIONS.glob("*/action.yml"))


def _steps(path: Path) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = yaml.safe_load(path.read_text())["runs"]["steps"]
    return steps


@pytest.mark.parametrize("path", PATHS, ids=lambda p: p.parent.name)
def test_no_action_calls_another_of_ours_by_ref(path: Path) -> None:
    assert not [s["uses"] for s in _steps(path) if "/cd/actions/" in s.get("uses", "")]


@pytest.mark.parametrize("path", PATHS, ids=lambda p: p.parent.name)
def test_an_action_installs_the_package_before_it_uses_it(path: Path) -> None:
    runs = [s.get("run", "") for s in _steps(path)]
    uses = [i for i, r in enumerate(runs) if "$CD_INFRASTRUCTURE_PYTHON" in r]
    assert not uses or any("ensure-python.sh" in r for r in runs[: uses[0]])
    for r in runs:
        assert "$CD_INFRASTRUCTURE_PYTHON" not in r or '"$CD_INFRASTRUCTURE_PYTHON" -I' in r


@pytest.mark.parametrize("moved", [False, True], ids=["where-github-says", "mounted-elsewhere"])
def test_the_install_step_finds_its_own_checkout(tmp_path: Path, moved: bool) -> None:
    checkout = tmp_path / "work" / "_actions" / "o" / "r" / "sha" / "cd" / "actions"
    (checkout / "x").mkdir(parents=True)
    (checkout / "ensure-python.sh").write_text("echo found\n")
    says = Path("/elsewhere/_actions/o/r/sha/cd/actions/x") if moved else checkout / "x"
    [run] = [s["run"] for s in _steps(ACTIONS / "release-gate" / "action.yml") if "ensure-python" in s.get("run", "")]
    env = {**os.environ, "GITHUB_ACTION_PATH": str(says), "RUNNER_WORKSPACE": str(tmp_path / "work" / "repo")}
    assert subprocess.run(["bash", "-ec", run], env=env, capture_output=True, text=True).stdout == "found\n"


def _calls() -> list[tuple[str, dict[str, Any]]]:
    """Every step that uses an action of ours or of ci-infrastructure: in our actions and in the samples."""
    out = [(p.parent.name, s) for p in PATHS for s in _steps(p)]
    for sample in sorted((ROOT / "samples").glob("*.yml")):
        for name, job in yaml.safe_load(sample.read_text())["jobs"].items():
            out += [(f"{sample.name}: {name}", s) for s in job["steps"]]
    return [(where, s) for where, s in out if s.get("uses", "").startswith((OURS, CIS))]


def test_every_input_given_to_an_action_is_one_it_has() -> None:
    """GitHub only warns about an input an action does not have. ci-infrastructure's actions are the ones beside us."""
    for where, step in _calls():
        action = step["uses"].partition("@")[0]
        base, name = (
            (ACTIONS, action.removeprefix(OURS))
            if action.startswith(OURS)
            else (ROOT.parent / "actions", action.removeprefix(CIS))
        )
        inputs = yaml.safe_load((base / name / "action.yml").read_text()).get("inputs") or {}
        given = set(step.get("with") or {})
        assert given <= set(inputs), f"{where}: {name} has no input {sorted(given - set(inputs))}"
        required = {k for k, v in inputs.items() if v.get("required") and "default" not in v}
        assert required <= given, f"{where}: {name} needs {sorted(required - given)}"


def test_the_installer_takes_nothing_from_the_job(tmp_path: Path) -> None:
    """Not its Python, its credentials, its index, nor the uv or pip settings of the checkout being released."""
    stub, log, checkout = tmp_path / "bin", tmp_path / "log", tmp_path / "checkout"
    stub.mkdir()
    (tmp_path / "t").mkdir()
    checkout.mkdir()
    (stub / "uv").write_text(f'#!/bin/bash\n{{ echo "$PWD $*"; env; }} >> {log}\n')
    (stub / "uv").chmod(0o755)
    kept = {"UV_PYTHON_INSTALL_DIR": "/opt/uv/python", "PIP_CERT": "/etc/ca.pem"}
    planted = {"CD_INFRASTRUCTURE_PYTHON": "/evil/python", "UV_INDEX_URL": "evil", "PIP_INDEX_URL": "evil"}
    planted |= {"NEXUS_AUTH": "hunter2", "GH_TOKEN": "hunter2", "AWS_SECRET_ACCESS_KEY": "hunter2"}
    env = {"PATH": f"{stub}:/usr/bin:/bin", "HOME": str(tmp_path), "RUNNER_TEMP": str(tmp_path / "t")}
    env |= {"GITHUB_ENV": str(tmp_path / "env"), **planted, **kept}
    subprocess.run(["bash", str(ACTIONS / "ensure-python.sh")], env=env, cwd=checkout, check=True)
    assert (tmp_path / "env").read_text().startswith(f"CD_INFRASTRUCTURE_PYTHON={tmp_path}/t/cd-infrastructure.")
    said = "\n".join(line for line in log.read_text().splitlines() if not line.startswith("OLDPWD="))
    assert "evil" not in said and "hunter2" not in said and str(checkout) not in said
    assert (
        "UV_NO_CONFIG=1" in said and all(f"{k}={v}" in said for k, v in kept.items()) and "/source pip install" in said
    )


def test_what_is_installed_is_what_pyproject_names() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    pinned = (ROOT / "requirements.txt").read_text()
    urls = [d.split(" @ ")[1] for d in project["dependencies"] if " @ " in d]
    assert len(urls) == 2 and all(u in pinned and re.search(r"@[0-9a-f]{40}$", u) for u in urls)
    lines = [line for line in pinned.splitlines() if line and not line.startswith("#")]
    assert all("==" in line or " @ " in line for line in lines)


def test_the_repositorys_script_gets_no_credentials(tmp_path: Path) -> None:
    [run] = [
        s["run"] for s in _steps(ACTIONS / "run-release-script" / "action.yml") if s.get("name") == "Run the job script"
    ]
    script = tmp_path / "job.sh"
    script.write_text("env\n")
    names = ["GIT_TOKEN", "GH_TOKEN", "AWS_ACCESS_KEY_ID", "AWS_SESSION_TOKEN", "AWS_SHARED_CREDENTIALS_FILE"]
    for given in (names, []):
        env = {"PATH": os.environ["PATH"], "SCRIPT": str(script), "GITHUB_WORKSPACE": "/src"}
        env |= dict.fromkeys(given, "hunter2")
        out = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", run], env=env, capture_output=True, text=True, check=True
        )
        assert "CI_SOURCE_DIR=/src" in out.stdout and "hunter2" not in out.stdout


def test_the_installer_leaves_the_checkout_alone_and_takes_no_stale_build(tmp_path: Path) -> None:
    (tmp_path / "bin").mkdir()
    (tmp_path / "t").mkdir()
    uv = tmp_path / "bin" / "uv"
    uv.write_text(f"#!/bin/bash\nls >> {tmp_path}/seen\ntouch build-artefact\n")
    uv.chmod(0o755)
    env = {"PATH": f"{uv.parent}:/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path / "t"), "GITHUB_ENV": str(tmp_path / "e")}
    subprocess.run(["bash", str(ACTIONS / "ensure-python.sh")], env=env, check=True)
    assert not (ROOT / "build-artefact").exists()
    assert set((tmp_path / "seen").read_text().split()) == {
        "pyproject.toml",
        "requirements.txt",
        "src",
        "build-artefact",
    }
