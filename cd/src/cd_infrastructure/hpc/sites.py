# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""``sites.yml``: what a release needs to know about each troika site."""

from __future__ import annotations

import itertools
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import Any, Final

import yaml
from ci_infrastructure._errors import CIError

SYNC_TAG_MODULEMGR: Final = "modulemgr"
#: Never synced from or to, nor tagged on.
FORBIDDEN_CLUSTERS: Final = frozenset({"ag"})
_KEYS: Final = frozenset({"production-root", "sync-tag", "cluster", "sync", "tag"})
#: A production root: plain components under one slash, so that it compares as text with a prefix.
_ROOT_RE: Final = re.compile(r"(?:/[A-Za-z0-9_+-][A-Za-z0-9._+-]*)+")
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
        if root is not None and not (isinstance(root, str) and _ROOT_RE.fullmatch(root)):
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
    text = (resources.files("cd_infrastructure.hpc") / "sites.yml").read_text()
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


@dataclass(frozen=True)
class Plan:
    """Where a module built on ``site`` (cluster ``source``) is synced to and tagged on."""

    site: str
    source: str
    sync: list[str]
    tag_on: list[str]


def plan_for(name: str, sites: Mapping[str, Site] | None = None) -> Plan | None:
    """The site's plan, or None for a site with no sync-tag step.

    Refused for a site sites.yml does not list, one without a cluster, or one touching ``ag``.
    """
    site = site_named(name, sites)
    if site.sync_tag is None:
        return None
    if site.cluster is None:
        raise CIError(
            f"sync-tag: site {name!r} has no cluster in sites.yml, so which cluster the module is on, and where it "
            "would be synced, is unknown; nothing is guessed. Build the release on a site with one (e.g. ac-batch)"
        )
    source, sync, tag_on = site.cluster, list(site.sync), list(site.tag)
    if source in FORBIDDEN_CLUSTERS:
        raise CIError(f"sync-tag: site {name!r} is on {source}: nothing is synced or tagged from it")
    for what, targets in (("sync", sync), ("tag", tag_on)):
        if bad := sorted(FORBIDDEN_CLUSTERS & set(targets)):
            raise CIError(f"sync-tag: the {what} targets of {name!r} {targets} name {bad}: never touched")
    return Plan(site=name, source=source, sync=sync, tag_on=tag_on)


def plans_for(names: Iterable[str], sites: Mapping[str, Site] | None = None) -> dict[str, Plan | None]:
    """The plan of every site a release is built on; refused when they cannot all be carried out."""
    plans = {name: plan_for(name, sites) for name in sorted(set(names))}
    syncing = [p for p in plans.values() if p is not None]
    for a, b in itertools.combinations(syncing, 2):
        if a.source != b.source and {a.source, *a.sync} & {b.source, *b.sync}:
            raise CIError(
                f"sync-tag: the release is built on {a.site} and on {b.site}, whose clusters sync to each other: "
                "each module would overwrite the other; build it on one of them"
            )
    return plans
