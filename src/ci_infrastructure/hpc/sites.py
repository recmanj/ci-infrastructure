# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""``sites.yml``: what a release needs to know about each troika site."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from importlib import resources
from pathlib import PurePosixPath
from typing import Any, Final

import yaml

from .._errors import CIError

SYNC_TAG_MODULEMGR: Final = "modulemgr"
_KEYS: Final = frozenset({"production-root", "sync-tag", "cluster", "sync", "tag"})
#: A cluster as modulemgr names it; one per list element, so no element can smuggle a second.
_CLUSTER_RE: Final = re.compile(r"[a-z]{2}")


@dataclass(frozen=True)
class Site:
    name: str
    production_root: str | None = None
    sync_tag: str | None = None
    cluster: str | None = None
    sync: tuple[str, ...] = ()
    tag: tuple[str, ...] = ()


def _clusters(name: str, key: str, value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(c, str) and _CLUSTER_RE.fullmatch(c) for c in value):
        raise CIError(
            f"sites.yml: site {name!r} has {key} {value!r}; it is a list of clusters, each {_CLUSTER_RE.pattern}"
        )
    return tuple(value)


def parse_sites(data: Any) -> dict[str, Site]:
    raw = data.get("sites") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        raise CIError("sites.yml: no `sites` table")
    out: dict[str, Site] = {}
    for name, fields in raw.items():
        fields = fields or {}
        if unknown := sorted(set(fields) - _KEYS):
            raise CIError(f"sites.yml: site {name!r} has unknown key(s) {unknown}")
        tool = fields.get("sync-tag")
        if tool not in (None, SYNC_TAG_MODULEMGR):
            raise CIError(f"sites.yml: site {name!r} has sync-tag {tool!r}; only {SYNC_TAG_MODULEMGR!r} is known")
        root = fields.get("production-root")
        # Normalised, as a release prefix is: the guard compares the two as text.
        if root is not None and not (
            isinstance(root, str)
            and root.startswith("/")
            and root != "/"
            and str(PurePosixPath(root)) == root
            and not {".", ".."} & set(PurePosixPath(root).parts)
        ):
            raise CIError(
                f"sites.yml: site {name!r} has production-root {root!r}; it is a normalised absolute path below /"
            )
        cluster = fields.get("cluster")
        if cluster is not None and not (isinstance(cluster, str) and _CLUSTER_RE.fullmatch(cluster)):
            raise CIError(f"sites.yml: site {name!r} has cluster {cluster!r}; it is {_CLUSTER_RE.pattern}")
        out[str(name)] = Site(
            name=str(name),
            production_root=root,
            sync_tag=tool,
            cluster=cluster,
            sync=_clusters(name, "sync", fields.get("sync")),
            tag=_clusters(name, "tag", fields.get("tag")),
        )
    return out


@cache
def load_sites() -> Mapping[str, Site]:
    text = (resources.files("ci_infrastructure.hpc") / "sites.yml").read_text()
    return parse_sites(yaml.safe_load(text))


def site_named(name: str, sites: Mapping[str, Site] | None = None) -> Site:
    sites = load_sites() if sites is None else sites
    if name not in sites:
        raise CIError(f"site {name!r} is not in sites.yml (listed: {sorted(sites)})")
    return sites[name]


def production_roots(sites: Mapping[str, Site] | None = None) -> tuple[str, ...]:
    """Every site's production root: a release prefix under any of them needs allow-production."""
    sites = load_sites() if sites is None else sites
    return tuple(sorted({s.production_root for s in sites.values() if s.production_root}))
