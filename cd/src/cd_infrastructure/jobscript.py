# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Render a release leg's job script: the repo's recipe, with the release overlay in front of CI's templates.

A recipe extends ``ci-infrastructure/cmake-all-lanes.sh.j2`` for CI and release alike. ci-infrastructure
renders it as a CI build; here ``templates/`` shadows that one template, and the leg's ``_release`` context
is ``release`` in it. Everything else (the environment, the leg's fields, the defaults) is CI's.
"""

from __future__ import annotations

import functools
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

import jinja2
import jinja2.meta
from ci_infrastructure._github_api import Execution
from ci_infrastructure.hpc import jobscript as ci
from ci_infrastructure.hpc.jobscript import BASE_TEMPLATE_PREFIX, JobTemplateError

__all__ = ["JobTemplateError", "render_job_template"]

#: A release leg's context, under ``release`` in its templates; a CI leg has no such name.
RELEASE_KEY: Final = "_release"

#: Every release overlay template emits this line; a recipe that bypasses the overlay renders without it.
RELEASE_OVERLAY_MARKER: Final = "# ci-infrastructure: release overlay"

#: The release overlay's blocks a repo recipe may still define in a release: its CMake flags (re-declared
#: inside the overlay's configure), and how an image without rpmbuild or dpkg-dev gets it. Every other
#: block an overlay template defines is release-owned (:func:`release_owned_blocks`).
RELEASE_RECIPE_BLOCKS: Final = frozenset({"cmake_args", "packaging_tools"})


def job_template_environment(search_path: Path | None = None) -> jinja2.Environment:
    """CI's environment, with this package's templates in front of the shared ones."""
    env = ci.job_template_environment(search_path)
    shared = jinja2.ChoiceLoader(
        [
            jinja2.PackageLoader("cd_infrastructure", "templates"),
            jinja2.PackageLoader("ci_infrastructure", "templates"),
        ]
    )
    loaders: list[jinja2.BaseLoader] = [jinja2.PrefixLoader({BASE_TEMPLATE_PREFIX: shared})]
    if search_path:
        loaders.append(jinja2.FileSystemLoader(str(search_path)))
    env.loader = jinja2.ChoiceLoader(loaders)
    return env


@functools.cache
def release_owned_blocks() -> frozenset[str]:
    """Every block a release overlay template (``templates/``) defines, but :data:`RELEASE_RECIPE_BLOCKS`.

    A repo recipe defining one would replace what the release does there (configure, install, publish, the
    HPC install test in ``verify``, ...), so a release render refuses it.
    """
    env = jinja2.Environment()
    loader = jinja2.PackageLoader("cd_infrastructure", "templates")
    names: set[str] = set()
    for name in loader.list_templates():
        source, _, _ = loader.get_source(env, name)
        names |= {b.name for b in env.parse(source, name=name).find_all(jinja2.nodes.Block)}
    return frozenset(names - RELEASE_RECIPE_BLOCKS)


def _is_base_template(env: jinja2.Environment, name: str) -> bool:
    """Whether ci-infrastructure's own loader serves ``name``: the name prefix alone would also match a repo file."""
    loader = env.loader
    if isinstance(loader, jinja2.ChoiceLoader):
        loader = loader.loaders[0]
    if not isinstance(loader, jinja2.PrefixLoader):
        return False
    try:
        loader.get_source(env, name)
    except jinja2.TemplateNotFound:
        return False
    return True


def repo_template_blocks(template_source: str, *, template_name: str, env: jinja2.Environment) -> dict[str, list[str]]:
    """Block name -> the repo templates defining it: the recipe and every repo template it references.

    From the parsed templates (nested blocks too), not their rendering. Every ``extends``, ``include``,
    ``import`` and ``from ... import`` is followed, wherever it sits (an included template may itself
    extend ci-infrastructure's and override its blocks); only ci-infrastructure's own templates are not.
    A template named by a computed expression is refused: it cannot be checked.
    """
    assert env.loader is not None
    out: dict[str, list[str]] = {}
    seen = {template_name}
    pending = [(template_source, template_name)]
    while pending:
        source, name = pending.pop()
        try:
            ast = env.parse(source, filename=name)
        except jinja2.TemplateSyntaxError as exc:
            raise JobTemplateError(f"{name}:{exc.lineno}: {exc.message}") from exc
        for block in ast.find_all(jinja2.nodes.Block):
            out.setdefault(block.name, []).append(name)
        for ref in jinja2.meta.find_referenced_templates(ast):
            if ref is None:
                raise JobTemplateError(
                    f"{name}: extends/include/import names a template by a computed expression, which a "
                    "release cannot check; name it literally"
                )
            if ref in seen or _is_base_template(env, ref):
                continue
            seen.add(ref)
            try:
                ref_source, _, _ = env.loader.get_source(env, ref)
            except jinja2.TemplateNotFound as exc:
                raise JobTemplateError(f"{name}: template {ref!r} not found") from exc
            pending.append((ref_source, ref))
    return out


def check_release_recipe(template_source: str, *, template_name: str, env: jinja2.Environment) -> None:
    """Refuse a repo recipe (or a repo template it extends, includes or imports) that defines a release-owned block."""
    blocks = repo_template_blocks(template_source, template_name=template_name, env=env)
    if owned := sorted(set(blocks) & release_owned_blocks()):
        where = "; ".join(f"{b!r} in {', '.join(sorted(set(blocks[b])))}" for b in owned)
        raise JobTemplateError(
            f"{template_name}: a release recipe defines the release-owned block(s) {where}. The release overlay "
            "owns them (its configure, install, publish and install test must run as written), so a release "
            f"recipe may define only {sorted(RELEASE_RECIPE_BLOCKS)}; move the rest into those, or out of the recipe"
        )


def render_job_template(
    *,
    template_source: str,
    template_name: str,
    leg: Mapping[str, Any],
    execution: Execution,
    artifact_name: str = "",
    search_path: Path | None = None,
) -> str:
    release = leg.get(RELEASE_KEY)
    if not isinstance(release, Mapping):
        raise JobTemplateError(f"{template_name}: the leg's {RELEASE_KEY} must be a table, got {release!r}")
    fields = {k: v for k, v in leg.items() if k != RELEASE_KEY}
    if "release" in {ci.template_var(k) for k in fields}:
        raise JobTemplateError("matrix leg field 'release' is a name the template context already defines; rename it")
    # CI's own check of the names a recipe reads, with `release` among the leg's.
    if missing := ci.undeclared_template_names(
        template_source, {**fields, "release": release}, template_name=template_name, search_path=search_path
    ):
        raise JobTemplateError(ci.undeclared_names_message(template_name, missing, fields))
    env = job_template_environment(search_path)
    check_release_recipe(template_source, template_name=template_name, env=env)
    context = ci.build_template_context(fields, execution=execution, artifact_name=artifact_name)
    context |= {"release": release, "leg": dict(leg)}
    try:
        rendered = env.from_string(template_source).render(context)
    except jinja2.TemplateSyntaxError as exc:
        raise JobTemplateError(f"{exc.name or template_name}:{exc.lineno}: {exc.message}") from exc
    except jinja2.TemplateNotFound as exc:
        raise JobTemplateError(f"{template_name}: template {exc.name!r} not found") from exc
    except jinja2.UndefinedError as exc:
        raise JobTemplateError(f"{template_name}: {exc.message}. The matrix leg declares {sorted(fields)}") from exc
    if not rendered.strip():
        raise JobTemplateError(
            f"{template_name} renders nothing for execution = {execution!r}; "
            "does a template it extends (e.g. cmake-all-lanes.sh.j2) have a branch for that lane?"
        )
    if RELEASE_OVERLAY_MARKER not in rendered.splitlines():
        raise JobTemplateError(
            f"{template_name} renders a release leg without the release overlay: a release recipe must "
            f'extend "{BASE_TEMPLATE_PREFIX}/cmake-all-lanes.sh.j2", which the overlay replaces; one that '
            "extends cmake-runner.sh.j2 or cmake-atos.sh.j2 directly would build it as CI does"
        )
    return rendered
