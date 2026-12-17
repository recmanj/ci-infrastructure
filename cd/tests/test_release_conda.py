# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""publish-conda: the shared channel through conda-index-lock.yml, once, and only the tested bytes."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from cd_infrastructure import ReleaseError, conda, nexus

URL = "https://nexus-test.ecmwf.int/repository/conda-ecmwf-public"
NAME = "pkg-2.5.0rc1-habc_0.conda"
BYTES = b"conda-bytes"
DIGEST = hashlib.sha256(BYTES).hexdigest()


class Channel:
    """The Nexus channel, and the lock workflow that fills it."""

    def __init__(self, conclusion: str = "success", *, stores: bytes | None = BYTES, title: str = "{id}") -> None:
        self.files: dict[str, bytes] = {}
        self.conclusion, self.stores, self.title = conclusion, stores, title
        self.dispatched: list[dict[str, Any]] = []

    def put(self, body: bytes, *, indexed: bool = True) -> None:
        self.files[f"linux-64/{NAME}"] = body
        entry = {NAME: {"sha256": hashlib.sha256(body).hexdigest()}} if indexed else {}
        self.files["linux-64/repodata.json"] = json.dumps({"packages": {}, "packages.conda": entry}).encode()

    def http(self, method: str, url: str, **_: Any) -> nexus.Response:
        assert method == "GET"
        body = self.files.get(url.removeprefix(URL + "/"))
        return nexus.Response(404) if body is None else nexus.Response(200, body)

    def api(self, method: str, path: str, data: dict[str, Any] | None = None) -> Any:
        if method == "POST":
            assert data is not None
            self.dispatched.append(data)
            return None
        run = {"id": 7, "html_url": "https://run/7", "display_title": "", "status": "queued", "conclusion": None}
        run["display_title"] = self.title.format(id=self.dispatched[-1]["inputs"]["dispatch_id"])
        if path.endswith("/runs/7"):
            if self.stores is not None and self.conclusion == "success":
                self.put(self.stores)
            return {**run, "status": "completed", "conclusion": self.conclusion}
        return {"workflow_runs": [{**run, "display_title": "another"}, run]}


def _package(root: Path) -> Path:
    (root / "linux-64").mkdir(parents=True)
    (root / "linux-64" / NAME).write_bytes(BYTES)
    (root / "SHA256SUMS").write_text(f"{DIGEST}  linux-64/{NAME}\n")
    return root


def _publish(tmp_path: Path, channel: Channel, **tested: Any) -> dict[str, Any]:
    return conda.publish(
        _package(tmp_path / "package"),
        base_url=URL,
        tested={"filename": NAME, "sha256": DIGEST, **tested},
        auth="user:token",
        api=channel.api,
        artifact="release-key",
        repository="o/pkg",
        run_id="42",
        http=channel.http,
        sleep=lambda s: None,
    )


def test_the_package_goes_through_the_index_lock(tmp_path: Path) -> None:
    channel = Channel()
    receipt = _publish(tmp_path, channel)
    [sent] = channel.dispatched
    assert sent["ref"] == "main"
    inputs = sent["inputs"]
    assert inputs["expected_sha256"] == DIGEST
    assert (inputs["package_artifact_name"], inputs["caller_run_id"], inputs["caller_repo"]) == (
        "release-key",
        "42",
        "o/pkg",
    )
    assert (receipt["action"], receipt["sha256"], receipt["index_run"]) == ("uploaded", DIGEST, "https://run/7")
    assert receipt["url"] == f"{URL}/linux-64/{NAME}"
    assert "token" not in json.dumps(receipt)


@pytest.mark.parametrize("indexed", [True, False])
def test_a_package_the_channel_has_gets_its_index_written_again(tmp_path: Path, indexed: bool) -> None:
    channel = Channel()
    channel.put(BYTES, indexed=indexed)
    assert _publish(tmp_path, channel)["action"] == "already-present"
    assert len(channel.dispatched) == 1


def test_a_package_stored_but_not_indexed_afterwards_fails(tmp_path: Path) -> None:
    channel = Channel(stores=None)
    channel.put(BYTES, indexed=False)
    with pytest.raises(ReleaseError, match="not in the channel's index"):
        _publish(tmp_path, channel)


def test_other_bytes_under_the_name_are_refused(tmp_path: Path) -> None:
    channel = Channel()
    channel.put(b"other")
    with pytest.raises(ReleaseError, match="holds other bytes"):
        _publish(tmp_path, channel)
    assert channel.dispatched == []


@pytest.mark.parametrize(
    ("channel", "match"),
    [
        (Channel("failure"), "ended with failure"),
        (Channel(stores=None), "not in the channel's index"),
        (Channel(stores=b"other"), "holds other bytes"),
        (Channel(title="no id"), "no run has"),
    ],
    ids=["run-failed", "not-there", "other-bytes", "run-not-found"],
)
def test_a_lock_run_that_did_not_publish_fails(tmp_path: Path, channel: Channel, match: str) -> None:
    with pytest.raises(ReleaseError, match=match):
        _publish(tmp_path, channel)


def test_only_the_tested_bytes_are_sent(tmp_path: Path) -> None:
    channel = Channel()
    with pytest.raises(ReleaseError, match="not what the install test passed"):
        _publish(tmp_path, channel, sha256="0" * 64)
    assert channel.dispatched == []


@pytest.mark.parametrize(
    "sums",
    ["", f"{DIGEST}  ../{NAME}\n", f"{DIGEST}  win-64/{NAME}\n", f"{'0' * 64}  linux-64/{NAME}\n"],
    ids=["none", "outside", "another-subdir", "another-digest"],
)
def test_the_artifact_is_one_checked_package(tmp_path: Path, sums: str) -> None:
    package = _package(tmp_path)
    (package / "SHA256SUMS").write_text(sums)
    with pytest.raises(ReleaseError):
        conda.packed(package)


def test_a_package_sha256sums_does_not_list_is_refused(tmp_path: Path) -> None:
    package = _package(tmp_path)
    (package / "linux-64" / "other-1.0-0.conda").write_bytes(b"untested")
    with pytest.raises(ReleaseError, match="does not list"):
        conda.packed(package)


def test_the_artifact_is_the_job_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: dict[str, Any] = {}
    monkeypatch.setattr(conda, "publish", lambda *_, **kwargs: sent.update(kwargs) or {"url": "u"})
    for name, value in {
        "NEXUS_AUTH": "u:t",
        "LOCK_DISPATCH_TOKEN": "t",
        "GITHUB_REPOSITORY": "o/pkg",
        "GITHUB_RUN_ID": "42",
    }.items():
        monkeypatch.setenv(name, value)
    itest = tmp_path / "itest.json"
    itest.write_text(json.dumps({"result": "passed", "sha": "s", "job_key": "key"}))
    args = ["--nexus-url", URL, "--package-dir", str(tmp_path), "--itest", str(itest), "--leg-id", "l", "--sha", "s"]
    result = CliRunner().invoke(conda.main, [*args, "--job-key", "key", "--receipt-dir", str(tmp_path / "r")])
    assert result.exit_code == 0, result.output
    assert (sent["artifact"], sent["run_id"]) == ("release-key", "42")
