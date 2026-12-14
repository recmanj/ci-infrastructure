# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""upload-nexus against a local fake Nexus: at most once, only tested bytes, test hosts only."""

from __future__ import annotations

import hashlib
import http.server
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from ci_infrastructure.release import ReleaseError, nexus

FILENAME = "pkg-2.5.0~rc1-1.x86_64.rpm"
DEB_FILENAME = "pkg_2.5.0~rc1-1_amd64.deb"
#: Where the fake apt repository files a POSTed deb, as Nexus does from the package's control data.
DEB_POOL = f"/pool/p/pkg/{DEB_FILENAME}"
#: Bytes that start as a package of each kind does.
RPM_BYTES = b"\xed\xab\xee\xdb rpm-bytes"
DEB_BYTES = b"!<arch>\ndebian-binary deb-bytes"


class _FakeNexus(http.server.BaseHTTPRequestHandler):
    files: dict[str, bytes] = {}
    fail_next: list[int] = []
    requests: list[tuple[str, str, str | None]] = []
    content_types: list[str | None] = []
    redirect_to: list[str] = []
    cut_short: list[bool] = []
    lose_answers: list[bool] = []

    def log_message(self, *args: Any) -> None:
        pass

    def _reply(self, status: int, body: bytes = b"", **headers: str) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _handle(self) -> None:
        self.requests.append((self.command, self.path, self.headers.get("Authorization")))
        if self.redirect_to:
            self._reply(302, Location=self.redirect_to.pop(0))
            return
        if self.cut_short and self.cut_short.pop(0):
            # Stored, if it is an upload; then an answer that ends partway through its body.
            if self.command in ("PUT", "POST"):
                sent = self.rfile.read(int(self.headers["Content-Length"]))
                self.files[self.path if self.command == "PUT" else self.path.rstrip("/") + DEB_POOL] = sent
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"abc")
            self.close_connection = True
            return
        if self.fail_next:
            self._reply(self.fail_next.pop(0))
            return
        if self.command in ("GET", "HEAD"):
            body = self.files.get(self.path)
            if body is None:
                self._reply(404)
            elif body.startswith(b"<html"):
                self._reply(200, body, Content_Type="text/html;charset=utf-8")
            else:
                self._reply(200, body)
        elif self.command == "PUT":
            self.content_types.append(self.headers.get("Content-Type"))
            self.files[self.path] = self.rfile.read(int(self.headers["Content-Length"]))
            self._reply(201)
        elif self.command == "POST":
            self.content_types.append(self.headers.get("Content-Type"))
            body = self.rfile.read(int(self.headers["Content-Length"]))
            # Nexus takes an apt upload at the repository URL with its trailing slash only.
            if not self.path.endswith("/"):
                self._reply(400)
                return
            pool = self.path.rstrip("/") + DEB_POOL
            if pool in self.files:  # redeployment is off: a stored version is refused
                self._reply(400)
                return
            self.files[pool] = body
            # lose_answers: the file is stored, the client sees a gateway error.
            self._reply(502 if self.lose_answers and self.lose_answers.pop(0) else 200)

    do_GET = do_HEAD = do_PUT = do_POST = _handle


@pytest.fixture
def fake() -> Iterator[tuple[str, type[_FakeNexus]]]:
    _FakeNexus.files, _FakeNexus.fail_next, _FakeNexus.requests, _FakeNexus.content_types = {}, [], [], []
    _FakeNexus.redirect_to, _FakeNexus.lose_answers, _FakeNexus.cut_short = [], [], []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeNexus)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/repository/rpm", _FakeNexus
    server.shutdown()


def _package(tmp_path: Path, content: bytes = RPM_BYTES) -> tuple[Path, str]:
    path = tmp_path / FILENAME
    path.write_bytes(content)
    return path, hashlib.sha256(content).hexdigest()


def _upload(path: Path, base: str, digest: str) -> dict[str, Any]:
    return nexus.upload(
        path, base_url=base, expected_filename=FILENAME, tested_sha256=digest, auth="u:secret", sleep=lambda s: None
    )


def test_absent_is_uploaded_and_verified(tmp_path: Path, fake: tuple[str, type[_FakeNexus]]) -> None:
    base, server = fake
    path, digest = _package(tmp_path)
    receipt = _upload(path, base, digest)
    assert (receipt["action"], receipt["sha256"]) == ("uploaded", digest)
    assert receipt["url"] == f"{base}/{FILENAME}"
    assert server.files["/repository/rpm/" + FILENAME] == RPM_BYTES
    assert [r[0] for r in server.requests] == ["GET", "PUT", "GET"]
    assert all(r[2] == "Basic dTpzZWNyZXQ=" for r in server.requests)
    assert server.content_types == ["application/octet-stream"]


def _deb(tmp_path: Path, content: bytes = DEB_BYTES) -> tuple[Path, str]:
    path = tmp_path / DEB_FILENAME
    path.write_bytes(content)
    return path, hashlib.sha256(content).hexdigest()


def _upload_deb(path: Path, base: str, digest: str) -> dict[str, Any]:
    return nexus.upload(
        path, base_url=base, expected_filename=DEB_FILENAME, tested_sha256=digest, auth="u:secret", sleep=lambda s: None
    )


def test_a_deb_is_posted_to_the_repository_and_verified_in_its_pool(
    tmp_path: Path, fake: tuple[str, type[_FakeNexus]]
) -> None:
    base, server = fake
    path, digest = _deb(tmp_path)
    receipt = _upload_deb(path, base, digest)
    assert (receipt["action"], receipt["sha256"], receipt["filename"]) == ("uploaded", digest, DEB_FILENAME)
    # The receipt names where the file is served, not where it was sent.
    assert receipt["url"] == base + DEB_POOL
    assert server.files["/repository/rpm" + DEB_POOL] == DEB_BYTES
    assert [r[:2] for r in server.requests] == [
        ("GET", "/repository/rpm" + DEB_POOL),
        ("POST", "/repository/rpm/"),
        ("GET", "/repository/rpm" + DEB_POOL),
    ]
    assert all(r[2] == "Basic dTpzZWNyZXQ=" for r in server.requests)
    assert server.content_types == ["multipart/form-data"]


def test_a_published_deb_is_never_posted_again(tmp_path: Path, fake: tuple[str, type[_FakeNexus]]) -> None:
    base, server = fake
    path, digest = _deb(tmp_path)
    server.files["/repository/rpm" + DEB_POOL] = DEB_BYTES
    assert _upload_deb(path, base, digest)["action"] == "already-present"
    server.files["/repository/rpm" + DEB_POOL] = DEB_BYTES + b" rebuilt"
    with pytest.raises(ReleaseError, match="versions are immutable; bump rc"):
        _upload_deb(path, base, digest)
    assert [r[0] for r in server.requests] == ["GET", "GET"]


def test_a_refused_deb_post_fails(tmp_path: Path, fake: tuple[str, type[_FakeNexus]]) -> None:
    base, server = fake
    path, digest = _deb(tmp_path)
    server.fail_next = [404, 400]
    with pytest.raises(ReleaseError, match="POST .*/repository/rpm/: HTTP 400"):
        _upload_deb(path, base, digest)


def test_a_deb_the_pool_does_not_serve_after_the_post_fails(tmp_path: Path, fake: tuple[str, type[_FakeNexus]]) -> None:
    base, server = fake
    path, digest = _deb(tmp_path)
    server.fail_next = [404, 201, 404]
    with pytest.raises(ReleaseError, match="after the upload Nexus serves other bytes"):
        _upload_deb(path, base, digest)


def test_probe_and_already_published_find_a_deb_in_its_pool(fake: tuple[str, type[_FakeNexus]]) -> None:
    base, server = fake
    assert nexus.probe(base, DEB_FILENAME) == "absent"
    server.files["/repository/rpm" + DEB_POOL] = DEB_BYTES
    assert nexus.probe(base, DEB_FILENAME) == "present"
    assert server.requests[-1][:2] == ("HEAD", "/repository/rpm" + DEB_POOL)
    receipt = nexus.already_published(base_url=base, filename=DEB_FILENAME, auth="u:p", sleep=lambda s: None)
    assert (receipt["action"], receipt["url"]) == ("already-published", base + DEB_POOL)
    assert receipt["sha256"] == hashlib.sha256(DEB_BYTES).hexdigest()


def test_a_redirect_is_not_followed_with_the_credential(fake: tuple[str, type[_FakeNexus]]) -> None:
    """urllib would repeat the request, Authorization header and all, at whatever host Location names."""
    base, server = fake
    server.files["/elsewhere"] = RPM_BYTES
    server.redirect_to = [base.rsplit("/repository", 1)[0] + "/elsewhere"]
    resp = nexus.urllib_http("GET", f"{base}/{FILENAME}", auth="u:secret")
    assert resp.status == 302
    assert [r[:2] for r in server.requests] == [("GET", f"/repository/rpm/{FILENAME}")]
    server.redirect_to = ["https://example.org/x"]
    assert nexus.probe(base, FILENAME, auth="u:secret", sleep=lambda s: None) == "unknown"


def test_a_page_served_with_200_is_not_a_published_package(tmp_path: Path, fake: tuple[str, type[_FakeNexus]]) -> None:
    base, server = fake
    page = b"<html><body>Sign in</body></html>"
    for filename, served in ((FILENAME, f"/repository/rpm/{FILENAME}"), (DEB_FILENAME, "/repository/rpm" + DEB_POOL)):
        server.files[served] = page
        assert nexus.probe(base, filename) == "unknown"
        with pytest.raises(ReleaseError, match="what it serves is not a package"):
            nexus.already_published(base_url=base, filename=filename, auth="u:p", sleep=lambda s: None)
    path, digest = _package(tmp_path)
    with pytest.raises(ReleaseError, match="HTTP 200, but what it serves is not a package"):
        _upload(path, base, digest)
    assert "PUT" not in [r[0] for r in server.requests]


def test_a_deb_stored_by_a_post_whose_answer_was_lost_is_not_posted_again(
    tmp_path: Path, fake: tuple[str, type[_FakeNexus]]
) -> None:
    base, server = fake
    path, digest = _deb(tmp_path)
    server.lose_answers = [True]
    receipt = _upload_deb(path, base, digest)
    assert (receipt["action"], receipt["sha256"]) == ("uploaded", digest)
    assert [r[0] for r in server.requests] == ["GET", "POST", "GET", "GET"]


@pytest.mark.parametrize("answers", [[502, 503, 503, 503], [502, 403]], ids=["no-answer", "refused"])
def test_an_upload_is_not_repeated_while_nexus_cannot_say_what_it_holds(
    tmp_path: Path, fake: tuple[str, type[_FakeNexus]], answers: list[int]
) -> None:
    base, server = fake
    path, digest = _deb(tmp_path)
    server.fail_next = [404, *answers]
    with pytest.raises(ReleaseError, match="cannot tell whether Nexus stored it"):
        _upload_deb(path, base, digest)
    assert [r[0] for r in server.requests].count("POST") == 1


def test_an_upload_is_repeated_once_nexus_says_it_holds_nothing(
    tmp_path: Path, fake: tuple[str, type[_FakeNexus]]
) -> None:
    base, server = fake
    path, digest = _deb(tmp_path)
    server.fail_next = [404, 502, 503]  # the look, the POST, the look after it: then a 404 and a POST that works
    assert _upload_deb(path, base, digest)["action"] == "uploaded"
    assert [r[0] for r in server.requests] == ["GET", "POST", "GET", "GET", "POST", "GET"]


def test_an_answer_cut_short_is_no_answer_not_a_crash(tmp_path: Path, fake: tuple[str, type[_FakeNexus]]) -> None:
    base, server = fake
    path, digest = _package(tmp_path)
    # The first GET is cut short and tried again; the PUT is stored and its answer cut short.
    server.cut_short = [True, False, True]
    receipt = _upload(path, base, digest)
    assert (receipt["action"], receipt["sha256"]) == ("uploaded", digest)
    assert [r[0] for r in server.requests] == ["GET", "GET", "PUT", "GET", "GET"]


def test_other_bytes_seen_after_a_failed_upload_are_not_overwritten(
    tmp_path: Path, fake: tuple[str, type[_FakeNexus]]
) -> None:
    """Another run published the version between our look and our retry: its bytes stay."""
    base, server = fake
    path, digest = _package(tmp_path)
    theirs = RPM_BYTES + b" another run's"

    class Racing(_FakeNexus):
        def do_PUT(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.requests.append(("PUT", self.path, None))
            self.files[self.path] = theirs
            self._reply(502)

    server_cls = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Racing)
    threading.Thread(target=server_cls.serve_forever, daemon=True).start()
    try:
        racing = f"http://127.0.0.1:{server_cls.server_address[1]}/repository/rpm"
        with pytest.raises(ReleaseError, match="holds other bytes now .*versions are immutable"):
            _upload(path, racing, digest)
    finally:
        server_cls.shutdown()
    assert [r[0] for r in server.requests] == ["GET", "PUT", "GET"]
    assert server.files[f"/repository/rpm/{FILENAME}"] == theirs


def test_published_url() -> None:
    assert nexus.published_url("https://h/r", FILENAME) == f"https://h/r/{FILENAME}"
    assert nexus.published_url("https://h/r", DEB_FILENAME) == f"https://h/r/pool/p/pkg/{DEB_FILENAME}"
    assert (
        nexus.published_url("https://h/r", "libeckit+x_2.5.0-1_arm64.deb")
        == "https://h/r/pool/l/libeckit+x/libeckit+x_2.5.0-1_arm64.deb"
    )
    for bad in ("Pkg_2.5.0-1_amd64.deb", "pkg.deb", "_2.5.0-1_amd64.deb", "../p_1_amd64.deb"):
        with pytest.raises(ReleaseError):
            nexus.published_url("https://h/r", bad)


def test_the_same_bytes_are_a_no_op(tmp_path: Path, fake: tuple[str, type[_FakeNexus]]) -> None:
    base, server = fake
    path, digest = _package(tmp_path)
    server.files["/repository/rpm/" + FILENAME] = RPM_BYTES
    assert _upload(path, base, digest)["action"] == "already-present"
    assert [r[0] for r in server.requests] == ["GET"]


def test_other_bytes_fail_and_are_kept(tmp_path: Path, fake: tuple[str, type[_FakeNexus]]) -> None:
    base, server = fake
    path, digest = _package(tmp_path)
    server.files["/repository/rpm/" + FILENAME] = RPM_BYTES + b" rebuilt"
    with pytest.raises(ReleaseError, match="versions are immutable; bump rc"):
        _upload(path, base, digest)
    assert server.files["/repository/rpm/" + FILENAME] == RPM_BYTES + b" rebuilt"


def test_a_server_error_is_retried(tmp_path: Path, fake: tuple[str, type[_FakeNexus]]) -> None:
    base, server = fake
    path, digest = _package(tmp_path)
    server.fail_next = [500]
    assert _upload(path, base, digest)["action"] == "uploaded"
    assert [r[0] for r in server.requests] == ["GET", "GET", "PUT", "GET"]


def test_only_the_tested_bytes_are_uploaded(tmp_path: Path, fake: tuple[str, type[_FakeNexus]]) -> None:
    base, server = fake
    path, _ = _package(tmp_path)
    with pytest.raises(ReleaseError, match="not what the install test passed"):
        _upload(path, base, "0" * 64)
    assert server.requests == []


def test_the_file_name_must_be_the_expected_one(tmp_path: Path, fake: tuple[str, type[_FakeNexus]]) -> None:
    base, _ = fake
    path = tmp_path / "other.rpm"
    path.write_bytes(b"x")
    with pytest.raises(ReleaseError, match="not the expected"):
        _upload(path, base, hashlib.sha256(b"x").hexdigest())


def test_probe_and_already_published(fake: tuple[str, type[_FakeNexus]]) -> None:
    base, server = fake
    assert nexus.probe(base, FILENAME) == "absent"
    server.files["/repository/rpm/" + FILENAME] = RPM_BYTES
    assert nexus.probe(base, FILENAME) == "present"
    assert server.requests[-1][2] is None  # anonymous
    receipt = nexus.already_published(base_url=base, filename=FILENAME, auth="u:p", sleep=lambda s: None)
    assert (receipt["action"], receipt["sha256"]) == ("already-published", hashlib.sha256(RPM_BYTES).hexdigest())
    server.fail_next = [503, 503, 503]
    assert nexus.probe(base, FILENAME, sleep=lambda s: None) == "unknown"


def test_a_server_error_on_the_probe_is_retried(fake: tuple[str, type[_FakeNexus]]) -> None:
    base, server = fake
    server.files["/repository/rpm/" + FILENAME] = RPM_BYTES
    server.fail_next = [502]
    assert nexus.probe(base, FILENAME, auth="u:secret", sleep=lambda s: None) == "present"
    assert [r[0] for r in server.requests] == ["HEAD", "HEAD"]


def test_the_probe_authenticates_with_the_credential(fake: tuple[str, type[_FakeNexus]]) -> None:
    base, server = fake
    server.files["/repository/rpm/" + FILENAME] = RPM_BYTES
    assert nexus.probe(base, FILENAME, auth="u:secret") == "present"
    assert nexus.probe(base, "other.rpm", auth="u:secret") == "absent"
    assert [r[2] for r in server.requests] == ["Basic dTpzZWNyZXQ=", "Basic dTpzZWNyZXQ="]


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_authenticated_probe_fails(fake: tuple[str, type[_FakeNexus]], status: int) -> None:
    base, server = fake
    server.fail_next = [status]
    with pytest.raises(ReleaseError, match=f"refused the authenticated probe .*HTTP {status}") as exc:
        nexus.probe(base, FILENAME, auth="u:secret")
    assert "secret" not in str(exc.value)


def test_a_refused_anonymous_probe_is_unknown(
    fake: tuple[str, type[_FakeNexus]], capsys: pytest.CaptureFixture[str]
) -> None:
    # A private repository (nexus-test's private-rocky-stable) answers an anonymous HEAD 403.
    base, server = fake
    server.fail_next = [403]
    assert nexus.probe(base, FILENAME) == "unknown"
    assert "cannot be probed without $NEXUS_AUTH" in capsys.readouterr().out


def test_take_auth_removes_the_credential_from_the_environment() -> None:
    env = {"NEXUS_AUTH": "u:secret\n", "OTHER": "x"}
    assert nexus.take_auth(env) == "u:secret"
    assert env == {"OTHER": "x"}
    assert nexus.take_auth(env) == ""


@pytest.mark.parametrize(
    ("url", "allow_production", "match"),
    [
        ("https://nexus.ecmwf.int/repository/rpm", False, "not a test Nexus host"),
        ("http://nexus-test.ecmwf.int/repository/rpm", False, "must be https"),
        ("https://u:p@nexus-test.ecmwf.int/repository/rpm", False, "credentials"),
        ("https://evil.example/repository/rpm", True, "not a Nexus host"),
        ("https://nexus-test.ecmwf.int:8443/repository/rpm", False, "not a test Nexus host"),
        ("https://nexus-test.ecmwf.int.evil.example/repository/rpm", False, "not a test Nexus host"),
    ],
)
def test_check_url_refuses(url: str, allow_production: bool, match: str) -> None:
    with pytest.raises(ReleaseError, match=match):
        nexus.check_url(url, allow_production=allow_production)


def test_check_url_accepts_test_and_with_allow_production_prod() -> None:
    assert (
        nexus.check_url("https://nexus-test.ecmwf.int/repository/rpm/") == "https://nexus-test.ecmwf.int/repository/rpm"
    )
    assert nexus.check_url("https://nexus.ecmwf.int/r", allow_production=True) == "https://nexus.ecmwf.int/r"


@pytest.mark.parametrize(
    "secret",
    [
        "https://nexus-test.ecmwf.int/repository/rpm",
        "https://nexus-test.ecmwf.int/repository/rpm/",
        "https://Nexus-Test.ecmwf.int/repository/rpm",
        "https://nexus-test.ecmwf.int:443/repository/rpm",
        "https://nexus-test.ecmwf.int/repository/rpm\n",
    ],
)
def test_a_v2_url_secret_works_as_the_base_url(secret: str) -> None:
    """The URL is v2's NEXUS_TEST_REPO_URL_* secret, which v2 PUTs ``<url>/<file>`` to; the
    workflow builds the JSON around it, so a trailing newline lands raw inside the string."""
    urls = nexus.parse_urls('{"rocky-9": "' + secret + '"}', what="--urls")
    base = nexus.target_url(urls, "rocky-9", allow_production=False)
    assert nexus.file_url(base, FILENAME) == secret.strip().rstrip("/") + "/" + FILENAME


def test_a_masked_url_is_not_echoed_in_errors() -> None:
    with pytest.raises(ReleaseError) as exc:
        nexus.check_url("http://nexus-test.ecmwf.int/secret-repo")
    assert "secret-repo" not in str(exc.value)


@pytest.mark.parametrize(("text", "match"), [("[]", "JSON object"), ('{"t": "a"b"}', "not valid JSON")])
def test_parse_urls_refuses(text: str, match: str) -> None:
    with pytest.raises(ReleaseError, match=match):
        nexus.parse_urls(text, what="--urls")


def test_file_url_quotes_and_refuses_paths() -> None:
    assert nexus.file_url("https://h/r", "a b~1.rpm") == "https://h/r/a%20b~1.rpm"
    with pytest.raises(ReleaseError, match="plain file name"):
        nexus.file_url("https://h/r", "../x.rpm")


def test_cli_refuses_a_prod_url_and_an_untested_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_AUTH", "u:p")
    args = ["--target", "rocky-9", "--filename", FILENAME, "--leg-id", "l", "--receipt-dir", str(tmp_path)]
    prod = json.dumps({"rocky-9": "https://nexus.ecmwf.int/repository/rpm"})
    result = CliRunner().invoke(nexus.main, ["--urls", prod, *args, "--state", "already-published"])
    assert result.exit_code != 0 and "not a test Nexus host" in result.output
    itest = tmp_path / "itest.json"
    itest.write_text(json.dumps({"filename": FILENAME, "result": "failed", "sha256": "x"}))
    test = json.dumps({"rocky-9": "https://nexus-test.ecmwf.int/repository/rpm"})
    result = CliRunner().invoke(
        nexus.main, ["--urls", test, *args, "--package-dir", str(tmp_path), "--itest", str(itest)]
    )
    assert result.exit_code != 0 and "needs --package-dir, --itest, --sha and --job-key" in result.output
    build = ["--package-dir", str(tmp_path), "--itest", str(itest), "--sha", "a" * 40, "--job-key", "k"]
    result = CliRunner().invoke(nexus.main, ["--urls", test, *args, *build])
    assert result.exit_code != 0 and "not a passed install test" in result.output
    # A passed test, but of another commit's (or job's) build.
    for sha, key in (("c" * 40, "k"), ("a" * 40, "other")):
        itest.write_text(
            json.dumps({"filename": FILENAME, "result": "passed", "sha256": "x", "sha": sha, "job_key": key})
        )
        result = CliRunner().invoke(nexus.main, ["--urls", test, *args, *build])
        assert result.exit_code != 0 and "tested the build of commit" in result.output, result.output
    monkeypatch.delenv("NEXUS_AUTH")
    result = CliRunner().invoke(nexus.main, ["--urls", test, *args, "--state", "already-published"])
    assert result.exit_code != 0 and "NEXUS_AUTH is empty" in result.output
