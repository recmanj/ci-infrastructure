# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""The release settings of a manifest, and that the rest of it is CI's."""

from __future__ import annotations

from typing import Any

import pytest
from ci_infrastructure._github_api import ManifestSchemaError
from ci_infrastructure.manifest import validate as ci_validate

from cd_infrastructure.manifest import validate

_PACKAGE: dict[str, Any] = {"name": "a", "prefix": "a", "repo": "o/a", "compiler-inputs": [], "visibility": "private"}
_DEP: dict[str, Any] = {"repo": "o/b", "package": "b", "ref": "main", "compiler-inputs": []}


# --- [release] and release-ref (CD v3) -------------------------------------------------------------------------

_RELEASE_KIND: dict[str, Any] = {
    "packages": ["a-release"],
    "publishes": False,
    "include": [{"platform": "rocky-9", "channel": "rpm"}],
}


def _release_manifest(**over: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "package": _PACKAGE,
        "deps": [{**_DEP, "release-ref": "1.2.3"}],
        "packages": {"a-release": {"compiler-inputs": []}},
        "release": {},
        "matrix": {"release-rpm": _RELEASE_KIND},
    }
    data.update(over)
    return data


def test_release_defaults() -> None:
    m = validate(_release_manifest())
    assert m.release is not None
    assert (m.release.package_name, m.release.tag_prefix, m.release.version_parts) == ("a", "", 3)
    assert m.deps[0].release_ref == "1.2.3"


def test_release_exclude() -> None:
    m = validate(_release_manifest(release={"exclude": ["lib64/pkgconfig/a_test_*.pc", "share/a/t[0-9]?"]}))
    assert m.release is not None
    assert m.release.exclude == ("lib64/pkgconfig/a_test_*.pc", "share/a/t[0-9]?")
    m = validate(_release_manifest())
    assert m.release is not None and m.release.exclude == ()


def test_release_ref_false_means_from_the_image() -> None:
    assert validate(_release_manifest(deps=[{**_DEP, "release-ref": False}])).deps[0].release_ref is False


@pytest.mark.parametrize(
    ("over", "match"),
    [
        ({"release": {"tag-prefix": "release-"}}, r"\[release\]\.tag-prefix"),
        ({"release": {"version-parts": 2}}, r"\[release\]\.version-parts"),
        ({"release": {"package-name": "a b"}}, r"\[release\]\.package-name"),
        ({"release": {"summary": "two\nlines"}}, r"\[release\]\.summary"),
        ({"release": {"exclude": [""]}}, r"\[release\]\.exclude"),
        ({"release": {"exclude": ["/opt/ecmwf/lib/x.pc"]}}, r"\[release\]\.exclude"),
        ({"release": {"exclude": ["lib/../etc/x"]}}, r"\[release\]\.exclude"),
        ({"release": {"exclude": ["../x"]}}, r"\[release\]\.exclude"),
        ({"release": {"exclude": ["lib//x"]}}, r"\[release\]\.exclude"),
        ({"release": {"exclude": ["./lib/x"]}}, r"\[release\]\.exclude"),
        ({"release": {"exclude": ["lib/"]}}, r"\[release\]\.exclude"),
        ({"release": {"exclude": ["lib/$x"]}}, r"\[release\]\.exclude"),
        ({"release": {"exclude": ["lib/a;b"]}}, r"\[release\]\.exclude"),
        ({"release": {"exclude": ['lib/"x"']}}, r"\[release\]\.exclude"),
        ({"release": {"exclude": ["lib/**/x.pc"]}}, r"\[release\]\.exclude"),
        ({"release": {"exclude": ["lib\\\\x"]}}, r"\[release\]\.exclude"),
        ({"release": {"exclude": ["lib/x", "lib/x"]}}, r"\[release\]\.exclude"),
        ({"deps": [_DEP]}, r"\[\[deps\]\]\[0\] \(o/b\) needs release-ref"),
        ({"deps": [{**_DEP, "release-ref": True}]}, r"\[\[deps\]\]\[0\]\.release-ref must be a tag"),
        ({"deps": [{**_DEP, "release-ref": ""}]}, r"release-ref must be a tag"),
        ({"deps": [{"package": "a-release", "release-ref": "1.0.0"}]}, r"'release-ref' without 'repo'"),
        (
            {"packages": {"a-release": {"compiler-inputs": [], "deps": [_DEP]}}},
            r"builds \[packages\.a-release\], which declares deps",
        ),
        ({"matrix": {"release-rpm": {**_RELEASE_KIND, "publishes": True}}}, r"set publishes = false"),
        ({"matrix": {"release-rpm": {**_RELEASE_KIND, "triggers": ["upstream-change"]}}}, r"takes no triggers"),
        (
            {"matrix": {"release-rpm": {k: v for k, v in _RELEASE_KIND.items() if k != "packages"}}},
            r"list the packages it builds",
        ),
    ],
)
def test_release_rules(over: dict[str, Any], match: str) -> None:
    with pytest.raises(ManifestSchemaError, match=match):
        validate(_release_manifest(**over))


def test_without_a_release_table_there_is_no_release() -> None:
    with pytest.raises(ManifestSchemaError, match=r"no \[release\] table"):
        validate({"package": _PACKAGE, "deps": [{**_DEP, "release-ref": "1.0.0"}]})


def test_ci_refuses_the_release_settings_and_takes_the_rest() -> None:
    """Why they are in a file of their own: ci-infrastructure knows neither `[release]` nor `release-ref`."""
    data = _release_manifest()
    with pytest.raises(ManifestSchemaError):
        ci_validate(data)
    assert validate(data).ci == ci_validate({**{k: v for k, v in data.items() if k != "release"}, "deps": [_DEP]})


def test_release_ref_on_a_package_entry_is_refused() -> None:
    packages = {
        "a-release": {"compiler-inputs": []},
        "b": {"compiler-inputs": [], "deps": [{**_DEP, "release-ref": "1"}]},
    }
    with pytest.raises(ManifestSchemaError, match=r"\[packages\.b\] sets release-ref"):
        validate(_release_manifest(packages=packages))


@pytest.mark.parametrize("packages", [["a-release"], {"a-release": "x"}, {"a-release": {"deps": "x"}}])
def test_a_malformed_packages_table_is_cis_to_refuse(packages: Any) -> None:
    with pytest.raises(ManifestSchemaError):
        validate(_release_manifest(packages=packages))
