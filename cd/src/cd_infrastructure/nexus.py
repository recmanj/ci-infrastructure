# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Publish one package file to a Nexus yum (or raw) or apt repository, at most once.

An rpm is PUT to ``<url>/<file>`` and served there. A deb is POSTed to ``<url>``, as v2 does, and
Nexus serves it at ``<url>/pool/<initial>/<package>/<file>``. A version is immutable: the same
bytes already there is a no-op (a re-run), different bytes fail. Only the bytes the install test
passed are uploaded (their digest is in its receipt). Test Nexus only, unless allow-production.
The credential comes from the environment only.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal, Protocol

import click

from . import ReleaseError

TEST_HOSTS: Final = frozenset({"nexus-test.ecmwf.int"})
PRODUCTION_HOSTS: Final = frozenset({"nexus.ecmwf.int"})

#: ``user:token``, as curl --user takes it.
AUTH_ENV: Final = "NEXUS_AUTH"

_RETRIES: Final = 3
_FILENAME_SAFE: Final = "~._+-"
#: The Debian package name a deb's file name starts with (``<name>_<version>_<arch>.deb``).
_DEB_NAME_RE: Final = re.compile(r"^[a-z0-9][a-z0-9.+-]+$")
#: What v2 sends a deb with (curl --data-binary: the bytes as the body); Nexus's apt upload takes it.
DEB_UPLOAD_CONTENT_TYPE: Final = "multipart/form-data"
#: How a package file starts (an rpm's lead, a deb's ar header): a login or error page does not.
_MAGIC: Final[Mapping[str, bytes]] = {".rpm": b"\xed\xab\xee\xdb", ".deb": b"!<arch>\ndebian-binary"}


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes = b""
    content_type: str = ""


class Http(Protocol):
    def __call__(
        self,
        method: str,
        url: str,
        *,
        data: bytes | None = None,
        auth: str | None = None,
        content_type: str = "application/octet-stream",
    ) -> Response: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is answered as its 3xx: urllib would send the Authorization header on to any host."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER: Final = urllib.request.build_opener(_NoRedirect)


def urllib_http(
    method: str,
    url: str,
    *,
    data: bytes | None = None,
    auth: str | None = None,
    content_type: str = "application/octet-stream",
) -> Response:
    request = urllib.request.Request(url, data=data, method=method)
    if auth:
        request.add_header("Authorization", "Basic " + base64.b64encode(auth.encode()).decode())
    if data is not None:
        request.add_header("Content-Type", content_type)
    try:
        with _OPENER.open(request, timeout=300) as resp:  # https only, see check_url
            return Response(resp.status, resp.read(), resp.headers.get("Content-Type") or "")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read() or b""
        except (http.client.HTTPException, OSError):
            body = b""
        return Response(exc.code, body)
    # HTTPException: an answer cut short in its body or garbled in its status line.
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        # 0: no HTTP status at all; the caller retries or reports Nexus unreachable.
        return Response(0, str(exc).encode())


def check_url(url: str, *, allow_production: bool = False, allowed_hosts: frozenset[str] | None = None) -> str:
    """An https URL on a test Nexus host (or a production one with allow-production); no credentials in it.

    The URL is the repository v2 PUTs ``<url>/<file>`` (an rpm) or POSTs a deb to, kept in an org secret
    (NEXUS_TEST_REPO_URL_*): GitHub masks it in logs, so errors name its parts, not the URL.
    """
    parsed = urllib.parse.urlsplit(url.strip())
    hosts = (
        allowed_hosts if allowed_hosts is not None else TEST_HOSTS | (PRODUCTION_HOSTS if allow_production else set())
    )
    if allowed_hosts is None and parsed.scheme != "https":
        raise ReleaseError(f"Nexus URL must be https, not {parsed.scheme or '(no scheme)'!r}")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ReleaseError("Nexus URL must not carry credentials, a query or a fragment")
    try:
        port = parsed.port
    except ValueError:
        port = -1
    # The host, any letter case, on the default https port, written or not.
    host = parsed.hostname or ""
    if host not in hosts or port not in (None, 443):
        what = "a test Nexus host" if not allow_production else "a Nexus host"
        raise ReleaseError(f"Nexus URL host {parsed.netloc!r} is not {what} ({sorted(hosts)})")
    return url.strip().rstrip("/")


def file_url(base_url: str, filename: str) -> str:
    if not filename or "/" in filename or filename in (".", ".."):
        raise ReleaseError(f"not a plain file name: {filename!r}")
    return f"{base_url}/{urllib.parse.quote(filename, safe=_FILENAME_SAFE)}"


def is_deb(filename: str) -> bool:
    return filename.endswith(".deb")


def published_url(base_url: str, filename: str) -> str:
    """Where Nexus serves the file: ``<url>/<file>``; a deb in the apt repository's pool."""
    url = file_url(base_url, filename)
    if not is_deb(filename):
        return url
    name = filename.split("_", 1)[0]
    if "_" not in filename or not _DEB_NAME_RE.fullmatch(name):
        raise ReleaseError(f"{filename!r} is not <package>_<version>_<arch>.deb with a Debian package name")
    return f"{base_url}/pool/{name[0]}/{name}/{url.rsplit('/', 1)[1]}"


def is_package(filename: str, body: bytes) -> bool:
    """Whether ``body`` starts as a package of the file's kind does; an HTML page served with 200 does not."""
    magic = _MAGIC.get(Path(filename).suffix)
    return magic is None or body.startswith(magic)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _with_retries(call: Callable[[], Response], what: str, sleep: Callable[[float], None]) -> Response:
    resp = call()
    for attempt in range(1, _RETRIES):
        if resp.status and resp.status < 500:
            return resp
        print(f"::warning::{what}: HTTP {resp.status or 'no response'}; retrying ({attempt}/{_RETRIES - 1})")
        sleep(5 * attempt)
        resp = call()
    return resp


def take_auth(env: MutableMapping[str, str] | None = None) -> str:
    """The Nexus credential (``user:token``) from ``$NEXUS_AUTH``, removed from the environment.

    Removed so no subprocess (``gh``, ``git``) inherits it; never echoed, never in an output.
    """
    env = os.environ if env is None else env
    return env.pop(AUTH_ENV, "").strip()


def probe(
    base_url: str,
    filename: str,
    *,
    auth: str | None = None,
    http: Http = urllib_http,
    sleep: Callable[[float], None] = time.sleep,
) -> Literal["present", "absent", "unknown"]:
    """Is the file there (where Nexus serves it, see published_url)? 200 ``present``, 404 ``absent``.

    With a credential, a refusal (401/403) cannot tell, and fails: building again would make
    upload-nexus refuse the rebuilt bytes. Anonymously, a private repository always refuses
    (nexus-test's private-rocky-stable answers 403), so that is ``unknown``: the leg is built.
    ``unknown`` too when Nexus does not answer (unreachable, 5xx after retries).
    """
    resp = _with_retries(
        lambda: http("HEAD", published_url(base_url, filename), auth=auth or None), f"probe of {filename}", sleep
    )
    if resp.status == 200:
        if resp.content_type.lower().startswith("text/"):
            print(
                f"::warning::Nexus probe of {filename}: HTTP 200 with a {resp.content_type} page, not a package; "
                "building it anyway"
            )
            return "unknown"
        return "present"
    if resp.status == 404:
        return "absent"
    if resp.status in (401, 403):
        if auth:
            raise ReleaseError(
                f"Nexus refused the authenticated probe of {filename} (HTTP {resp.status}): cannot tell whether "
                f"it is published; check the credential ${AUTH_ENV} and its read permission on the repository"
            )
        print(
            f"::warning::Nexus probe of {filename}: HTTP {resp.status} anonymously; a private repository cannot "
            f"be probed without ${AUTH_ENV}; building it anyway"
        )
        return "unknown"
    print(f"::warning::Nexus probe of {filename}: HTTP {resp.status or 'no response'}; building it anyway")
    return "unknown"


Action = Literal["uploaded", "already-present", "already-published"]


def _receipt(url: str, digest: str, action: Action, filename: str) -> dict[str, Any]:
    return {
        "url": url,
        "filename": filename,
        "sha256": digest,
        "action": action,
        "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def upload(
    path: Path,
    *,
    base_url: str,
    expected_filename: str,
    tested_sha256: str,
    auth: str,
    http: Http = urllib_http,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    if path.name != expected_filename:
        raise ReleaseError(f"file {path.name!r} is not the expected {expected_filename!r}")
    digest = sha256_file(path)
    if digest != tested_sha256:
        raise ReleaseError(f"{path.name}: sha256 {digest} is not what the install test passed ({tested_sha256})")
    url = published_url(base_url, expected_filename)
    existing = _with_retries(lambda: http("GET", url, auth=auth), f"GET {url}", sleep)
    if existing.status == 200:
        if not is_package(expected_filename, existing.body):
            raise ReleaseError(f"GET {url}: HTTP 200, but what it serves is not a package (a login or error page?)")
        there = hashlib.sha256(existing.body).hexdigest()
        if there == digest:
            print(f"{url} already holds these bytes ({digest}); nothing to do")
            return _receipt(url, digest, "already-present", expected_filename)
        raise ReleaseError(f"{url} holds other bytes (sha256 {there}, ours {digest}): versions are immutable; bump rc")
    if existing.status != 404:
        raise ReleaseError(f"GET {url}: HTTP {existing.status or 'no response'}")
    if is_deb(expected_filename):
        # The apt repository files it into its pool by the package's own control data.
        method, target, content_type = "POST", f"{base_url}/", DEB_UPLOAD_CONTENT_TYPE
    else:
        method, target, content_type = "PUT", url, "application/octet-stream"
    for attempt in range(1, _RETRIES + 1):
        sent = http(method, target, data=path.read_bytes(), auth=auth, content_type=content_type)
        if sent.status in (200, 201, 204):
            break
        # Nexus may have stored the file and the answer been lost: look before sending again, since a
        # second upload of a stored version is refused. Only a 404 says it did not.
        stored = _with_retries(lambda: http("GET", url, auth=auth), f"GET {url}", sleep)
        if stored.status == 200 and hashlib.sha256(stored.body).hexdigest() == digest:
            print(f"::warning::{method} {target}: HTTP {sent.status or 'no response'}, but Nexus holds the file")
            break
        if stored.status == 200 and is_package(expected_filename, stored.body):
            raise ReleaseError(
                f"{url} holds other bytes now (sha256 {hashlib.sha256(stored.body).hexdigest()}, ours {digest}): "
                "versions are immutable; bump rc"
            )
        if (sent.status and sent.status < 500) or attempt == _RETRIES:
            raise ReleaseError(f"{method} {target}: HTTP {sent.status or 'no response'}")
        if stored.status != 404:
            raise ReleaseError(
                f"{method} {target}: HTTP {sent.status or 'no response'}, and GET {url} (HTTP "
                f"{stored.status or 'no response'}) cannot tell whether Nexus stored it: re-run the failed job"
            )
        print(f"::warning::{method} {target}: HTTP {sent.status or 'no response'}; retrying ({attempt}/{_RETRIES - 1})")
        sleep(5 * attempt)
    check = _with_retries(lambda: http("GET", url, auth=auth), f"GET {url}", sleep)
    if check.status != 200 or hashlib.sha256(check.body).hexdigest() != digest:
        raise ReleaseError(f"{url}: after the upload Nexus serves other bytes (HTTP {check.status})")
    print(f"uploaded {url} ({digest})")
    return _receipt(url, digest, "uploaded", expected_filename)


def already_published(
    *, base_url: str, filename: str, auth: str, http: Http = urllib_http, sleep: Callable[[float], None] = time.sleep
) -> dict[str, Any]:
    """The receipt for a leg the gate found published: what Nexus serves, as it is now."""
    url = published_url(base_url, filename)
    resp = _with_retries(lambda: http("GET", url, auth=auth), f"GET {url}", sleep)
    if resp.status != 200:
        raise ReleaseError(f"the gate found {url} published, but now: HTTP {resp.status or 'no response'}; re-run all")
    if not is_package(filename, resp.body):
        raise ReleaseError(
            f"the gate found {url} published, but what it serves is not a package (a login or error page?); re-run all"
        )
    digest = hashlib.sha256(resp.body).hexdigest()
    print(f"{url} was already published ({digest}); not rebuilt")
    return _receipt(url, digest, "already-published", filename)


def parse_urls(text: str, *, what: str) -> dict[str, Any]:
    """The JSON object of target -> URL a workflow builds around a secret (`'{"t": "${{ secrets.X }}"}'`).

    Lenient on control characters: a secret saved with a trailing newline still parses (check_url strips it).
    """
    try:
        urls = json.loads(text or "{}", strict=False)
    except json.JSONDecodeError as exc:
        raise ReleaseError(f"{what} is not valid JSON ({exc.msg}); a URL must not hold a quote or backslash") from None
    if not isinstance(urls, dict):
        raise ReleaseError(f"{what} must be a JSON object")
    return urls


def target_url(urls: Mapping[str, Any], target: str, *, allow_production: bool) -> str:
    url = urls.get(target)
    if not isinstance(url, str) or not url.strip():
        raise ReleaseError(f"no Nexus URL for target {target!r} (have {sorted(urls)})")
    return check_url(url, allow_production=allow_production)


@click.command("upload-nexus")
@click.option("--urls", required=True, help="JSON object: nexus-target -> repository URL.")
@click.option("--target", required=True, help="The leg's nexus-target.")
@click.option("--filename", required=True, help="The expected package file name.")
@click.option("--leg-id", required=True)
@click.option("--state", type=click.Choice(["build", "already-published"]), default="build", show_default=True)
@click.option("--package-dir", type=click.Path(path_type=Path), help="Holds the package (state build).")
@click.option("--itest", type=click.Path(path_type=Path), help="The install test's receipt (state build).")
@click.option("--sha", default="", help="The commit released (_release.sha); the install test must be of it.")
@click.option("--job-key", default="", help="The leg's _release.job_key; the install test must be of it.")
@click.option("--receipt-dir", type=click.Path(path_type=Path), required=True)
@click.option("--allow-production", is_flag=True)
def main(
    urls: str,
    target: str,
    filename: str,
    leg_id: str,
    state: str,
    package_dir: Path | None,
    itest: Path | None,
    sha: str,
    job_key: str,
    receipt_dir: Path,
    allow_production: bool,
) -> None:
    """Upload the leg's package to Nexus (credential: $NEXUS_AUTH, user:token) and write receipt-<leg>.json."""
    auth = os.environ.get(AUTH_ENV, "")
    if not auth:
        raise ReleaseError(f"${AUTH_ENV} is empty: set the Nexus credential (user:token) in the step's env")
    base = target_url(parse_urls(urls, what="--urls"), target, allow_production=allow_production)
    if state == "already-published":
        receipt = already_published(base_url=base, filename=filename, auth=auth)
    else:
        if package_dir is None or itest is None or not sha or not job_key:
            raise click.UsageError("state build needs --package-dir, --itest, --sha and --job-key")
        tested = json.loads(itest.read_text())
        if tested.get("filename") != filename or tested.get("result") != "passed":
            raise ReleaseError(f"{itest} is not a passed install test of {filename}")
        if (tested.get("sha"), tested.get("job_key")) != (sha, job_key):
            raise ReleaseError(
                f"{itest} tested the build of commit {tested.get('sha')!r}, job {tested.get('job_key')!r}; "
                f"this release is commit {sha!r}, job {job_key!r}"
            )
        receipt = upload(
            package_dir / filename,
            base_url=base,
            expected_filename=filename,
            tested_sha256=str(tested.get("sha256")),
            auth=auth,
        )
    receipt["leg_id"] = leg_id
    receipt_dir.mkdir(parents=True, exist_ok=True)
    (receipt_dir / f"receipt-{leg_id}.json").write_text(json.dumps(receipt, indent=2) + "\n")
