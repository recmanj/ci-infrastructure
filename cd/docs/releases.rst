.. SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
..
.. SPDX-License-Identifier: Apache-2.0

Releases (CD v3, experimental)
==============================

.. warning::

   Experimental. It publishes **prereleases**: rpms and
   debs to **test Nexus**, and HPC modules into a **dry-run root** (``$SCRATCH/cd-v3-dry-run``;
   under ``/usr/local/apps`` only with allow-production, see below) whose module sync and tag
   are only printed. conda packages go to the test Nexus's channel; a source tarball stays an artifact of the run. PyPI comes later. v2 (``ecmwf/reusable-workflows``) stays the production publisher.

A release is built from the commit CI passed on, by the same job-script recipe CI runs, into
a package that is install-tested in a clean image and then published, at most once, by a job
that alone holds the publish credential.

cd-infrastructure is a package of its own. It uses ci-infrastructure, at the one commit its
``pyproject.toml`` names, and CI uses nothing of it.

The pieces
----------

``.github/workflows/cd-v3.yml``
   Copied from ``cd/samples/cd.yml``: ``ci-approval`` → ``gate`` → ``build-package`` →
   ``itest-package``, ``build-tarball``, ``build-conda`` → ``itest-conda``, and ``build-hpc`` → the publish jobs
   ``publish-nexus``, ``publish-conda`` and ``promote-hpc`` → ``sync-tag-hpc``
   (a publish job too) → ``record``.
``.ci/release.toml``
   The release settings, in the format of ``.ci/manifest.toml`` plus ``[release]`` and ``release-ref``, which CI
   refuses in its own manifest. CI does not read this file.
``[release]`` and ``release-ref``
   What the package is called and what the release builds against.
``[matrix.release-<name>]``
   The release legs: a kind named ``release-…``, ``publishes = false``, no ``triggers``, its
   ``packages`` listing what it builds. The channel is per leg: the sample's
   ``release-packages`` holds the rpm and deb legs, which share its jobs, as they differ only in
   what the leg's ``_release`` says. Tarball and conda legs have kinds of their own,
   ``release-tarball`` and ``release-conda``.
The release overlay
   ``src/cd_infrastructure/templates/``: for a leg the gate gives a ``_release`` context, a recipe that
   extends ``ci-infrastructure/cmake-all-lanes.sh.j2`` gets the release build instead of the
   CI one: ``cmake-runner-release.sh.j2`` (an rpm or a deb, on a runner),
   ``cmake-runner-tarball.sh.j2`` (the source tarball, on a runner) or
   ``cmake-atos-release.sh.j2`` (an HPC module, in a SLURM job), each extending the CI template of its lane, which stays
   unchanged. A recipe must extend that template: one that extends ``cmake-runner.sh.j2`` or
   ``cmake-atos.sh.j2`` directly is refused for a release leg, as it would build as CI does.

   The overlay owns every block it defines: ``setup``, ``release_guard``, ``preflight``,
   ``configure``, ``tarball``, ``install``, ``release_exclude``, ``publish``, ``build_meta`` and ``verify`` (the
   HPC install test). A release render (the build jobs, and ``cd-infrastructure-render``) refuses a recipe that defines one, even with ``{{ super() }}``, naming the block
   and the template; otherwise a recipe could skip the install, the install test or the packaging
   checks and still produce an archive. The check reads the parsed templates (nested blocks
   too) of the recipe and every repo template it references, through ``extends``, ``include``,
   ``import`` or ``from ... import`` and wherever the reference sits (an included template that
   extends ci-infrastructure's renders its own overrides), not ci-infrastructure's own; a repo
   file under a ``ci-infrastructure/`` directory is the repo's, and a template named by a computed
   expression is refused, as it cannot be checked. A release
   recipe may define ``cmake_args`` (its CMake flags, kept inside the overlay's ``configure``),
   ``packaging_tools`` (how an image without ``rpmbuild`` or ``dpkg-dev`` gets it) and the CI
   blocks the overlay leaves alone (e.g. ``set_environment``, ``header``, ``sbatch``, ``build``, ``test``). A CI
   leg of the same recipe is not checked.

The manifest
------------

.. code-block:: toml

   [release]
   package-name = "eckit-cd-test"     # default: [package].name
   tag-prefix = ""                    # "" or "v"
   version-parts = 3                  # 3 or 4
   summary = "ECMWF C++ toolkit (CD v3 test copy)"
   license = "Apache-2.0"
   vendor = "ECMWF"
   maintainer = "software@ecmwf.int"
   homepage = "https://github.com/ecmwf/eckit"
   # Installed files left out of the package, relative to install-prefix (optional).
   exclude = ["lib64/pkgconfig/eckit_test_value_custom_params.pc"]

   [[deps]]
   repo = "ecmwf/ecbuild"
   package = "ecbuild"
   ref = "develop"                    # required by the format; a release ignores it
   compiler-inputs = []
   release-ref = "3.16.0"             # releases: this tag, fetched as source

   [[deps]]
   repo = "ecmwf/stack-dependencies"
   package = ["libaec", "lz4"]
   ref = "master"
   compiler-inputs = ["cxx-compiler"]
   release-ref = false                # releases: from the leg's image

   [packages.eckit-cd-test-release]   # what the release kind builds: no deps of its own
   compiler-inputs = ["cxx-compiler"]

   [matrix.release-packages]
   packages = ["eckit-cd-test-release"]
   publishes = false

   [[matrix.release-packages.include]]
   job-script = "./.ci/build.sh.j2"
   channel = "rpm"
   platform = "rocky-9"
   cxx-compiler = "g++-11"
   c-compiler = "gcc-11"
   container = "eccr.ecmwf.int/public-ci-images/rocky9-gcc11-gfortran11:latest"
   runs-on = "arc-runner-very-large"
   build-type = "Release"
   options = "release"                # the CMake preset, as in CI
   install-prefix = "/opt/ecmwf"
   arch = "x86_64"
   nexus-target = "rocky-9"
   install-test-image = "eccr.ecmwf.int/docker-hub-proxy/rockylinux/rockylinux:9"
   install-test-command = "/opt/ecmwf/bin/eckit-version"
   install-test-packages = ["epel-release"]   # libaec comes from EPEL

   [[matrix.release-packages.include]]
   job-script = "./.ci/build.sh.j2"
   channel = "deb"
   platform = "debian-12"
   cxx-compiler = "g++-12"
   c-compiler = "gcc-12"
   container = "eccr.ecmwf.int/public-ci-images/debian12-gcc12-gfortran12:latest"
   runs-on = "arc-runner-very-large"
   build-type = "Release"
   options = "release"
   install-prefix = "/opt/ecmwf"
   arch = "amd64"                     # Debian's name
   nexus-target = "debian-12"
   install-test-image = "eccr.ecmwf.int/docker-hub-proxy/library/debian:12"
   install-test-command = "/opt/ecmwf/bin/eckit-version"

   [matrix.release-hpc]
   packages = ["eckit-cd-test-release"]
   publishes = false
   execution = "hpc-atos"
   container-credentials = "ECCR_PULL_ATOS_CITESTER"

   [[matrix.release-hpc.include]]
   job-script = "./.ci/build.sh.j2"
   channel = "hpc-module"
   platform = "hpc-atos-gnu"
   cxx-compiler = "g++-8"
   c-compiler-binary = "gcc"
   cxx-compiler-binary = "g++"
   runs-on = "hpc"
   container = "eccr.ecmwf.int/private-ci-images-atos-citester/ubuntu24.04-hpc-runner:latest"
   site = "ac-batch"                                       # one cluster, not hpc-batch (below)
   modules = ["load prgenv/gnu", "unload gcc", "load gcc/old", "load cmake", "load ninja"]
   time = "01:00:00"
   build-type = "Release"
   options = "release"
   install-prefix = "{root}/{package}/{version}/GNU/8.5"   # {root}: the gate's hpc-root
   install-test-command = "bin/eckit-version"              # run in the unpacked prefix

The dependency rule:

- With ``[release]`` present, every top-level ``[[deps]]`` with a ``repo`` sets ``release-ref``.
- A release leg gets **exactly** the top-level ``[[deps]]`` whose ``release-ref`` is a string:
  a tag or a 40-character SHA, never a branch, and no ``sync/`` or ``feature/`` override. The gate
  resolves it to a commit. For now these must be source deps (``compiler-inputs = []``);
  ``actions/release-source-deps`` checks each out at its commit and puts it on ``CMAKE_PREFIX_PATH``.
- ``release-ref = false``: the dep comes from the leg's image or modules.
- A package a release kind builds declares no deps of its own, so the ``release-ref`` sits next to
  the CI ``ref`` of the same dep, where the release owner bumps it.

A release leg must set ``channel``, ``options``, ``build-type``, ``install-prefix``,
``install-test-command`` and a ``container`` from ``eccr.ecmwf.int/`` (a tarball leg neither
``install-prefix`` nor ``install-test-command``), and must not set ``tests = false``; a conda leg has fields of its own. Per channel:

- ``rpm`` (``execution = "runner"``): ``arch``, ``nexus-target``, an ``install-test-image`` from
  ``eccr.ecmwf.int/``; ``install-prefix`` is absolute (``/usr/local/apps`` only with allow-production).
  Optionally ``install-test-packages``: what the install test installs from the image's
  repositories before the package, on its own, e.g. ``["epel-release"]`` where a dependency comes
  from EPEL. Package names only (letters, digits and ``.+_-``, starting and ending with a letter or
  digit, no ``.rpm`` or ``.deb``): no option, file or repository URL.
  Optionally ``install-test-repos``: repositories the install-test image knows but leaves off,
  switched on for the package's own install, e.g. ``["powertools"]`` on Rocky 8. Whoever installs
  the package needs them too.
  Optionally ``package-name``, for a repo that ships more than one package (a server and a UI,
  each leg with its own preset in ``options``); the default is ``[release] package-name``.
  Such a leg may also carry its own ``exclude``, which replaces ``[release] exclude`` for it:
  every glob must match, and a package without the server does not install the server's files.
- ``deb`` (``execution = "runner"``): as ``rpm``, in Debian's names: ``arch = "amd64"`` (an rpm
  leg's ``x86_64`` is refused here, and ``amd64`` on an rpm leg), a package name of
  ``[a-z0-9.+-]``, and ``[release] maintainer`` (the Maintainer field). The build installs
  ``dpkg-dev`` (``dpkg-shlibdeps``) when the image lacks it; the install test installs with
  ``apt-get`` and lists the package with ``dpkg-deb``. Optionally ``install-test-apt-sources``:
  one-line ``deb`` sources that replace the install-test image's own, for a release Debian has
  moved to its archive (Debian 11's security updates are no longer on ``deb.debian.org``), e.g.
  ``"deb [check-valid-until=no] http://snapshot.debian.org/archive/debian/20260815T000000Z bullseye main"``.
  Only ``deb``, ``snapshot``, ``archive`` and ``security.debian.org``, and no option but
  ``check-valid-until=no``: apt still verifies the signatures. rpmbuild's ``/usr/lib/.build-id`` links
  pass the install test's file check in an rpm only.
- ``tarball`` (``execution = "runner"``): the project's CPack source package
  (``ecbuild_install_project``), ``<package-name>-X.Y.Z-Source.tar.gz``; an rc's file has the plain
  version. See `The source tarball`_. ``package-name`` is the name the project gives CPack, where it
  is not ``[release] package-name`` (``ecFlow``). It takes no ``exclude``, ``arch``, ``nexus-target`` or
  ``install-test-*``, and no rpm or deb leg shares its kind.
- ``conda`` (``execution = "runner"``): the repo's conda recipe. ``platform`` (``linux-64`` or ``linux-aarch64``),
  ``container`` and ``install-test-image`` (images with conda, from ``eccr.ecmwf.int/``) and
  ``install-test-command``; optionally ``package-name``, ``conda-dir`` (default ``.cd/conda``),
  ``channels`` (ECMWF's, ``https://nexus-test.ecmwf.int/repository/conda-ecmwf-public``, after conda-forge),
  ``variant-configs`` (files in it for ``conda build --variant-config-files``) and ``python-version``,
  which tells the legs of one platform apart. Nothing else: the recipe has the compilers, options and
  tests, and the channels the dependencies, not ``release-ref``. See `Conda packages`_.
- ``hpc-module`` (``execution = "hpc-atos"``): ``site`` (a troika site); ``modules``;
  ``install-prefix`` starts with ``{root}/{package}/{version}`` (then plain components, e.g.
  ``/GNU/8.5``), where ``{root}`` is the gate's ``hpc-root`` (default ``$SCRATCH/cd-v3-dry-run``,
  expanded on the cluster; with ``-<site>`` after it there for a site synced with no other, as
  ``ag-batch`` and ``lumi``), ``{package}`` the package name and ``{version}`` the tag as pushed
  (``2.5.0-rc1``; ``2.5.0-RC1`` stays as is, as in v2) or, in a rehearsal, the VERSION;
  ``install-test-command`` is relative to the prefix (``bin/...``).

Images are ``:latest``: ``build-meta.json`` records ``CI_IMAGE_NAME`` and ``CI_IMAGE_TAG`` of each
package build, as the registry keeps only the two newest versions of a pinned tag.

``[release] exclude`` lists globs, relative to the leg's ``install-prefix``, of installed files to
leave out of the package: for a file the project installs by mistake, such as a test-only
``.pc`` that points into the build tree. The patterns are rendered into the build script as a
CMake script that CPack runs on its staging tree before it packages
(``cpack -D CPACK_PRE_BUILD_SCRIPTS=...``, CMake 3.19 or newer; the script fails if CPack did not
run it). The package, and so the install test, never hold the file; the build log names each
removed path. The syntax is CMake ``file(GLOB)``: ``*``, ``?`` and ``[...]``, each within one path
component (``**`` is refused). A pattern is relative, with no ``.`` or ``..`` component, and uses
only ``A-Z a-z 0-9 . _ + @ = , ~ - /`` besides. All patterns are expanded before anything is
removed, and one that matches nothing fails the build, so a stale exclusion cannot linger: drop it
once the project stops installing the file. An exclusion hides a file from the install tree's
checks too, so it is for files that should not ship, never to silence a leak in one that should.
An HPC module has no CPack: there the same globs are removed from the installed tree (bash
globs, also each matching something) before it is archived.

The source tarball
------------------

.. code-block:: toml

   [matrix.release-tarball]
   packages = ["eckit-cd-test-release"]
   publishes = false

   [[matrix.release-tarball.include]]
   job-script = "./.ci/build.sh.j2"
   channel = "tarball"
   platform = "rocky-9"
   cxx-compiler = "g++-11"
   c-compiler = "gcc-11"
   container = "eccr.ecmwf.int/public-ci-images/rocky9-gcc11-gfortran11:latest"
   runs-on = "arc-runner-very-large"
   build-type = "Release"
   options = "release"

``build-tarball`` configures the checkout, packs it with CPack, unpacks the tarball elsewhere, and
configures, builds, tests and installs (into a staging tree) from there, with the same preset and
recipe. In the recipe's ``build`` and ``test`` blocks ``$CI_SOURCE_DIR``, and the working directory, is the
unpacked tree. The job fails when:

- the checkout is not of the released commit, or differs from it (a changed, untracked or ignored file): CPack would pack it;
- CPack names the file otherwise;
- the build or a test needs a file the tarball lacks;
- the unpacked tree is configured with another ecbuild than the one ``ecbuild_install_project`` packed.

Nothing publishes the tarball: it is the run's ``release-<job_key>`` artifact, kept 90 days. The
publish jobs need ``build-tarball``, so a tarball that does not build stops the release.

Conda packages
--------------

.. code-block:: toml

   [matrix.release-conda]
   packages = ["eckit-cd-test-release"]
   publishes = false

   [[matrix.release-conda.include]]
   channel = "conda"
   platform = "linux-64"
   container = "eccr.ecmwf.int/docker-hub-proxy/condaforge/miniforge3:26.9.4-2"
   runs-on = "arc-runner-very-large"
   install-test-image = "eccr.ecmwf.int/docker-hub-proxy/condaforge/miniforge3:26.9.4-2"
   install-test-command = "eckit-version"

``build-conda`` runs conda-build on a clone of the released commit with one tag, the version
(``2.5.0rc1`` for ``2.5.0-rc1``): the recipes take theirs from ``GIT_DESCRIBE_TAG``. The
recipe makes exactly one package. It finds no compiler or ``make`` in the image, so it lists them in its
requirements.

``itest-conda`` installs that build in a new environment of a clean container, its dependencies from
the same channels, and runs ``install-test-command`` there.

``publish-conda`` puts it into the channel all ECMWF repos share. One workflow writes the channel's index,
one run at a time: ``conda-index-lock.yml`` in ecmwf/reusable-workflows, which v2 uses too. The job
dispatches it at ``main`` with the sha256 the install test passed, waits for it, and checks that the
channel lists those bytes. The workflow uploads that one file and refuses other bytes under a name the
channel has. A package that is there already is kept and the index written again, as an earlier run may
have failed in between. The file name is known only once the
package is built, so the gate does not probe for it: "Re-run all jobs" builds it again.

Versions
--------

A release tag is ``<tag-prefix>X.Y.Z`` (or ``X.Y.Z.W``), optionally ``-rcN``, case-insensitive
(``-RC1`` too). Only ``-rcN`` is a prerelease; ``-alpha`` or ``-beta`` is not a release tag. The
tag's ``X.Y.Z`` must be the ``VERSION`` file (whitespace stripped), or the CMake
``project(... VERSION ...)`` when there is none.

.. list-table::
   :header-rows: 1

   * - mode
     - starts from
     - rpm and deb version
     - published
   * - rehearsal
     - a same-repo pull request labelled ``approved-for-cd``, or a push to a
       ``cd-rehearsal/<name>`` branch (`Rehearsing from a branch`_)
     - ``2.5.0-1``
     - no
   * - prerelease
     - tag ``2.5.0-rc1``
     - ``2.5.0~rc1-1``
     - test Nexus
   * - release
     - tag ``2.5.0``
     - ``2.5.0-1``
     - refused for now

The HPC module of a prerelease is ``<root>/<package>/2.5.0-rc1/...``, synced but never tagged;
a release would be ``<root>/<package>/2.5.0/...``, tagged ``new``. A rehearsal installs nothing.

The rc rpm or deb is ``X.Y.Z~rcN-1``, which sorts before ``X.Y.Z-1`` in rpm and dpkg alike: a
deliberate change from v2, which published an rc under the plain VERSION (``2.5.0-1``), so the rc
and the release collided.

The gate
--------

``actions/release-gate`` decides whether a run may release, and what. In order:

1. ``CD_KILL_SWITCH=on`` (a repo or org variable) stops every release, with ``CD_KILL_SWITCH_REASON``.
2. The event: a release tag push, a same-repo pull request labelled ``approved-for-cd``, or a
   push of a ``cd-rehearsal/<name>`` branch (a rehearsal). A push of any other branch, of the
   default branch, or one that deletes its ref (GitHub runs that on the default branch's commit)
   is refused.
3. ``release`` mode (no ``-rcN``) is refused without allow-production.
4. The tag is the project's VERSION.
5. CI passed on exactly this commit: a ``ci.yml`` run of this repo (never a fork's), event
   ``push`` or ``workflow_dispatch``, on the commit. A rehearsal also accepts the pull request's
   own ``pull_request`` run on its head commit. It builds ``github.sha``, the merge commit, which
   is the commit PR CI tested only as long as the base has not moved since; the head SHA is
   what is matched and recorded. A branch rehearsal builds exactly the commit CI tested, and
   accepts only a ``push`` or ``workflow_dispatch`` run, never a ``pull_request`` one (that
   tested a merge commit); if ``ci.yml`` does not run on a push to the branch, dispatch it
   (``gh workflow run ci.yml --ref cd-rehearsal/<name>``), as the gate's notice says.
   While CI is running, or has not started, the gate waits, polling
   every minute up to ``ci-wait-seconds`` (``ARTIFACT_WAIT_TIMEOUT``, else two hours). A failed run
   refuses at once. A ``ci-result`` status is never trusted: any workflow can post one.
   A repo that has no ``ci.yml`` sets ``[release] requires-ci = false`` to skip this check: its
   release still builds and tests, and the provenance has no CI run. With a ``ci.yml`` the gate
   refuses the setting.
6. The tag has not moved: an earlier run of this workflow for the tag built the same commit.
7. Each string ``release-ref`` is a tag or commit of its repo; a branch is refused.
8. The workflow file at the commit passes ``check-cd-workflow`` (below).
9. The release legs, each with its ``_release`` context. Legs on HPC sites that sync-tag could not
   finish are refused, in a rehearsal too (see ``sync-tag-hpc`` below).
10. For a publishing run, each rpm or deb already on Nexus (a ``HEAD`` of the URL Nexus serves it
    at, see `Credentials and the threat model`_) is marked
    ``already-published``. It stays in the matrix, its build and install test are skipped, and
    the publish job records what Nexus holds. The probe authenticates with the Nexus credential
    from the release-gate step's ``env: NEXUS_AUTH`` (``NEXUS_TEST_REPO_UPLOAD_TOKEN``): the test
    repositories are private, and an anonymous ``HEAD`` of a published rpm gets ``403`` (seen on
    ``private-rocky-stable`` after the ``2.5.0-rc2`` release), so an anonymous probe never finds
    one; "Re-run all jobs" then rebuilds the leg and ``upload-nexus`` refuses the new bytes.
    ``200`` is published, ``404`` is not; ``401``/``403`` to the authenticated probe refuses the
    release (it cannot tell). A probe that gets no usable answer (unreachable, ``5xx`` after
    retries, a redirect, or ``200`` with a ``text/*`` page such as a login form) builds the leg
    anyway. Without ``NEXUS_AUTH`` the probe is anonymous and the gate warns.
    An HPC leg is not probed by the gate, which cannot reach the cluster: its build job looks at
    the leg's prefix first (below).

Outside a workflow
~~~~~~~~~~~~~~~~~~

The gate also runs from a shell, for a repository whose CI is not ci-infrastructure's::

   cd-infrastructure gate --standalone --kinds release-packages \
     --repository ecmwf/<repo> --tag 2.5.0-rc1 --out gate.json \
     --nexus-read-urls '{"rocky-9": "https://<nexus>/repository/<name>",
                         "debian-12": "https://<nexus>/repository/<name>"}'

It releases ``HEAD`` of the manifest's clone, which must have no uncommitted changes; without
``--tag`` it is a rehearsal. A tagged run probes Nexus as in a workflow, so it names the
repository URL of every rpm or deb leg's ``nexus-target``. Checks 5, 6 and 8 need a workflow run and are skipped, and the
provenance records ``"standalone": true``. Inside GitHub Actions ``--standalone`` is refused.

Bundles
~~~~~~~

A repo whose releases are the projects of its ``bundle.yml``
(`ecbundle <https://github.com/ecmwf/ecbundle>`_) sets ``[release] bundle = true`` and is released as
an HPC module from ``cd/samples/cd-bundle.yml``. The gate resolves every project to one commit. Those
commits are in the provenance and in each leg's job key, and every job of the run builds them, re-runs
included. One job, ``bundle-sources``, checks them out and lets ``ecbundle-create`` write the
``CMakeLists.txt`` over them. From there the bundle is one CMake project, built as any other HPC module.
When the gate itself runs again ("Re-run all jobs") it resolves branches anew: promote then refuses
to add legs to a version that has legs of other commits. "Re-run failed jobs" keeps the commits.

- The version is ``bundle.yml``'s, and a ``VERSION`` file may not say another. With ``version-parts = 4``
  a part may be zero-padded (``2026.07.0.0``).
- The repo's ``CMakePresets.json`` goes beside the generated ``CMakeLists.txt``: a leg's ``options``
  names one of its presets, as elsewhere.
- A release takes each project at a tag or a commit, and is refused when one follows a branch. A
  nightly or a rehearsal may.
- Projects come from ``https://github.com/<owner>/<repo>``, anonymously. A project in ECMWF's
  Bitbucket is refused for now: CD v3 has no account to read it.
- A project entry holds ``git``, ``version``, ``cmake``, ``require`` and ``bundle``. Others, such as
  ``subdir`` and ``submodules``, are refused: they reach sources the gate names no commit of.

Nightlies
~~~~~~~~~

A ``schedule`` trigger in ``cd-v3.yml`` makes a *nightly* of the default branch: the HPC legs are
built, tested and promoted as in a release, as version ``nightly-<UTC date of the run>``, under
``$SCRATCH/cd-v3-nightly`` of the deployer, whatever ``hpc-root`` a release uses. It is never synced
or tagged, and takes no rpm or deb leg. After it installs a nightly, promote removes all but the
newest seven of that package there: directories named ``nightly-<8 digits>``, nothing else. A nightly
older than those seven is refused, and so is a directory that is reached through a link.
``gate --standalone --nightly`` makes one outside a workflow.

Rehearsing from a branch
~~~~~~~~~~~~~~~~~~~~~~~~

A rehearsal can also run with no pull request: push a branch named ``cd-rehearsal/<name>``
whose ``cd-v3.yml`` lists it (or ``cd-rehearsal/**``) under ``on: push: branches``. The run
builds the pushed commit (``sha`` and ``head-sha`` are both ``github.sha``), records
``pr_number: null`` and ``ref: refs/heads/cd-rehearsal/<name>`` in the provenance, and never
publishes.

- **Why a push, not** ``workflow_dispatch``: GitHub dispatches only workflows on the default
  branch (or ones already registered by an earlier run), so a ``cd-v3.yml`` that lives only on a
  feature branch cannot be dispatched. A push runs the workflow file of the pushed commit.
- **The prefix is fixed.** The gate refuses a branch push outside ``cd-rehearsal/`` (and the
  default branch, whatever its name), and ``check-cd-workflow`` refuses a ``push.branches``
  pattern outside it (``**``, ``main``, ``!``-negations): the workflow's own filter is in a file
  the pusher controls, so it decides nothing on its own.
- **CI.** The gate waits for a ``push`` or ``workflow_dispatch`` run of ``ci.yml`` on the
  commit. If ``ci.yml`` does not run on a push to the branch, dispatch it:
  ``gh workflow run ci.yml --ref cd-rehearsal/<name>``. If the gate times out first, dispatch
  CI and "Re-run all jobs" once it has passed: a re-run keeps the event and the commit.
- **Concurrency.** The run's group is its ref, never cancelled in progress: a new push to the
  branch waits behind the running rehearsal (possibly for the whole CI wait), and GitHub keeps
  only the newest pending run. Cancel a stale rehearsal by hand; that is harmless.
- **One rehearsal per commit.** Two rehearsal branches on one commit have different groups but
  the same ``job_key``, so their HPC SLURM jobs reattach to each other: run one at a time.
- A push deleting the branch starts no rehearsal (``ci-approval`` skips it in the sample; the
  gate refuses it anyway).

HPC modules
-----------

``build-hpc`` runs ``build-release-on-hpc``. Its ``prepare`` step looks at the prefix and renders the job
script, ci-infrastructure's ``build-on-hpc`` runs that script for pass or fail (``publish: false``, so it never
uses the CI artifact store), and ``fetch`` takes the archive the job wrote:

1. In a publishing run it first expands the leg's prefix on the cluster and reads
   ``<prefix>/.release.json``. This release there already: nothing is built, and the artifact holds
   ``state.json`` only (``already-published``). Another release, or a tree without
   ``.release.json``: refused. A rehearsal never looks.
2. The SLURM job is named after the ``job_key`` (package, tag, leg, commit) and a digest of the script and
   the source deps' commits. A re-run joins a running job of the same inputs only, and a run of ``rc2`` never
   reattaches to an ``rc1`` job, nor shares its install dir, which the job empties first. The job
   script gets the prefix as expanded on the cluster, and needs nothing but bash and the leg's
   modules: everything release-specific is rendered into it.
3. The job configures for the final prefix (no RPATH settings of its own: ecbuild's relative
   RPATHs, as v2), builds, runs the tests, installs into a staging tree (``DESTDIR``), removes
   ``[release] exclude``, and archives the prefix's tree (``.tar.zst``, relative to the prefix).
4. **The install test, in the same job:** the build and staging trees are deleted, modules purged
   and reloaded, ``LD_LIBRARY_PATH`` unset; the archive's digest is checked and it is unpacked
   fresh; every ELF file's RUNPATH may name only ``$ORIGIN``, the prefix and ``/usr/local/apps``,
   where the modules live (ecbuild keeps the directory of each library linked from a module, e.g.
   Qt, in the install RUNPATH), and never the CI work tree, ``$TMPDIR`` or the source tree, even
   when the job's ``LD_LIBRARY_PATH`` names them; ``ldd`` must find every library without
   ``LD_LIBRARY_PATH``, and none in those trees; no build path (the build, source, dependency and
   staging trees, ``github-ci/``, and ``$TMPDIR`` itself unless it is the shared ``/tmp`` or
   ``/var/tmp``) may be in a CMake, pkg-config or ``share/`` file; and the smoke
   command runs in the unpacked prefix. A tree that is not relocatable fails here. A module
   outside ``/usr/local/apps`` is refused: the root is the site's ``production-root`` in
   ``hpc/sites.yml``, so allowing another is a cd-infrastructure change.
5. ``fetch`` takes the archive and its sidecars, never unpacked, and refuses them unless
   the install test passed exactly that digest, for that commit and job key. They are uploaded as
   ``release-<job_key>``: the archive, ``SHA256SUMS``, ``build-meta.json``,
   ``itest-<leg_id>.json``, ``modules.txt`` and the job's ``build.log``.

``promote-hpc`` (``hpc-promote``) then, per leg: checks the archive is the tested bytes and safe to
unpack (no absolute or ``..`` names, no link out of the tree, also through the archive's own
symlinks, no device, no setuid, no ``.release.json`` or ``build.log`` at its root); takes the lock
``<lock-root>/promote/<package>``; and, when the prefix holds this release with the same digest,
does nothing; with other bytes or another release, fails (an installed tree is never replaced:
tag a new rc). Otherwise it removes what an interrupted promote left (``.<leaf>.incoming.*``),
sends the archive and checks its digest there, unpacks it into a new ``.incoming`` sibling, adds
``.release.json`` and ``build.log`` only where nothing (not even a symlink) is, makes it readable for everyone and writable for no one, and renames it onto the prefix
(``mv -T -n``: atomic, never onto an existing tree). Its receipt joins the record.

``sync-tag-hpc`` (``hpc-sync-tag``) takes the one cross-repo lock ``<lock-root>/modulemgr``,
checks each promoted prefix, and prints the ``modulemgr`` / ``software-sync`` commands v2 would
run (sync to the other clusters; a release, never a prerelease, tagged ``new``). In milestone 1 it
runs none of them: it never calls ``software-sync`` or ``modulemgr``.

What a release knows about a site is one entry of ``hpc/sites.yml``: its ``production-root``, and
whether a promoted module is then synced and tagged (``sync-tag``), from which ``cluster``, to
which. ``sync-tag-hpc`` takes the sites the legs name one at a time, over a connection to each, and
plans only that site's legs. A site without ``sync-tag`` (``lumi``, ``ag-batch``) is done after
promote: nothing is synced or tagged, and the release record says so. Unlike v2, nothing is guessed:

- ``hpc-batch`` takes no release leg: it lands on any cluster, so v2's fallback to ``aa-batch``
  would sync the wrong cluster's tree (``2.5.0-rc5`` was built on ``ac`` and planned
  ``-m ab,ac,ad``). Name ``aa-batch`` … ``ad-batch``. CI legs may keep ``hpc-batch``.
- One release is not built on two clusters that sync to each other (``aa-batch`` and ``ac-batch``):
  each module would overwrite the other.
- Nothing is ever synced from or to, or tagged on, ``ag``, whatever ``sites.yml`` says.
- Legs of one compiler on two sites need a ``platform`` each: the leg id is made of the two.
- Under the lock it reads the cluster the connection runs on from its ``hostname`` (an Atos node
  such as ``ac6-115.bullx`` is ``ac``; ``$EC_CLUSTER``, when the login shell sets it, must agree),
  and refuses when that is ``ag``, cannot be told, or is not the site's cluster.

.. note::

   Open item: the Atos entries of ``sites.yml`` (the cluster each site is on, its targets) and
   the hostname rule are ported from v2 and must be confirmed with the HPC admins before a real sync is
   enabled.

Locks and the kill switch
~~~~~~~~~~~~~~~~~~~~~~~~~

The lock root is ``$HOME/.cd-locks`` of the troika user (``lock-root``). A lock is a directory made
with ``mkdir`` and an ``owner`` file (one line of JSON: run, repository, job, host, pid, time). A
holder refreshes it every minute (heartbeat), so a lock unchanged for ``lock-stale-minutes``
(default 120) is a dead holder's: one waiter at a time (sub-lock ``<lock>.breaking``) looks at it
again, renames it aside, removes it only when it is still the stale lock it looked at (same owner,
still old; else it is renamed back with ``mv -T -n``, or left aside with a warning, never
deleted), and prints whose it was. A waiter gives up after ``lock-timeout`` seconds (default 1800), naming the holder. A
holder removes the lock only while its owner file is still its own. ``<lock-root>/DISABLED``
(its content is the reason) stops every promote and sync/tag on that HPC, checked before and
again after taking the lock; a check that cannot run (ssh failure, filesystem error) stops them too; ``CD_KILL_SWITCH`` stops the gate.

To see or clear a lock by hand: ``cat $HOME/.cd-locks/promote/<package>/owner``; remove the
directory only when that run is gone.

The lock is a lease without fencing tokens: a holder that is alive but cannot touch its lock for
``lock-stale-minutes`` and then resumes can overlap with the waiter that broke it. That needs a
two-hour stall against a one-minute heartbeat; the last line of defence is promote's
``mv -T -n`` onto the prefix and its read-back, so two promotes of one prefix cannot both succeed.

Credentials and the threat model
--------------------------------

- Building runs the repo's own code (CMake, tests) and gets no publish credential. Only the
  publish jobs (those that run ``upload-nexus``, ``publish-conda``, ``hpc-promote`` or ``hpc-sync-tag``) hold one,
  and they run no ``run:`` step, check out nothing and build nothing: they move artifacts and
  call ``upload-nexus``. The release gate's job holds the test Nexus credential too, for its
  probe, in the release-gate step's ``env`` only; it is held to the same hardening where it fits:
  no ``run:`` step, only ``actions/checkout`` (``persist-credentials: false``, to read the
  manifest and the workflow) and ``release-gate``, an ECMWF runner, an ECCR container, no
  ``env`` that changes how processes start (in the job, a step or ``container.env``: it reaches
  every process of the job, the release gate's own ``bash`` steps included, before the credential
  is masked), and no ``container.options``, ``container.volumes`` or ``services`` (``--env``, ``--volume``,
  ``--entrypoint`` can do the same). The gate masks it, sends it only as the probe's basic
  auth, removes it from its environment before calling ``gh``, and never writes it to an output
  or the provenance.
- No GitHub environment and no repo variable is needed: the workflow uses the org secrets v2
  already uses. The upload credential is ``NEXUS_TEST_REPO_UPLOAD_TOKEN`` (``user:token``); each
  ``nexus-target`` has its repository URL: ``NEXUS_TEST_REPO_URL_ROCKY_9``, the yum
  repository an rpm is PUT to as ``<url>/<file>`` and served from, and
  ``NEXUS_TEST_REPO_URL_DEBIAN_12``, the apt repository a deb is POSTed to as the request body
  (as v2 does) and served from at ``<url>/pool/<initial>/<package>/<file>`` (``pool/e/eckit/``);
  the probe, the check after the upload and the receipt use that URL. An org
  secret is readable by any job that names it, so the check hook allows a non-CI secret only in
  a publish job; in the gate's job also a ``NEXUS_TEST_REPO_URL_*`` URL, and
  ``NEXUS_TEST_REPO_UPLOAD_TOKEN`` only as the release-gate step's ``env: NEXUS_AUTH``, which the
  sample sets for tag refs only (``startsWith(github.ref, 'refs/tags/')``): a rehearsal does not
  probe. Only the tag-push trigger reaches the publish job (``publish`` is false for a
  rehearsal). ``upload-nexus`` takes the credential from the step's ``env``, masks it, and
  refuses any host but test Nexus. GitHub masks the URL in logs too, so it prints as ``***``;
  the receipts and the release record hold it in full.
- ``upload-nexus`` uploads only the bytes the install test passed (their sha256 is in its
  receipt, with the commit and job key of the build it tested, which must be the leg's), and
  never overwrites: the same bytes are a no-op, other bytes fail.
- The test Nexus repository is expected to have **redeploy disabled** (deployment policy
  "Disable redeploy"): that server-side setting is what makes a published file immutable.
  ``upload-nexus``'s GET-then-upload check only complements it; two uploads racing between the
  GET and the upload are caught by the server, not the client.
- The release build refuses ``SCCACHE_BUCKET`` and compiler launchers, and the workflow names no
  CI cache or artifact-store secret: a release is built from source alone.
- **Pinning.** A cd-infrastructure action installs the code of its own checkout, so pinning it to a commit pins
  that code, the commit of ci-infrastructure it uses and the version of every other package (``requirements.txt``).
  **Known gap:** ``build-on-hpc``, ``ensure-environment`` and
  ``install-prefix`` are ci-infrastructure's actions, called at ``@main`` until they can be pinned
  (ecmwf/ci-infrastructure#343). ``require-ci-approval`` stays at ``@main``: it is the gate CI runs.
- **Known gap: images are** ``:latest`` (see above).
- **HPC identity.** The identity is the job's container image: each ``ubuntu24.04-hpc-runner``
  image logs in to the HPC as one user. ``build-hpc`` builds and tests in the citester's image
  (``private-ci-images-atos-citester/``), as PR CI does. ``promote-hpc`` and ``sync-tag-hpc`` run
  in the deployer's (``private-ci-images-atos-deployer/``), the user that can write
  ``/usr/local/apps``; its pull secret ``ECCR_PULL_ATOS_DEPLOYER_*`` is a publish credential, so
  ``check-cd-workflow`` keeps the secret and the image out of every other job, and the gate
  refuses a leg whose ``container`` is that image.
- A supervised test may install a prerelease under ``/usr/local/apps``: ``hpc-root: /usr/local/apps`` and ``allow-production: 'true'`` on the gate, and
  ``allow-production: 'true'`` on ``build-release-on-hpc`` and ``hpc-promote``. Each step refuses that
  prefix without its own flag. Sync and tag are still only printed.

The workflow's shape
--------------------

``check-cd-workflow`` (a pre-commit hook, and gate check 8) holds ``cd-v3.yml`` to the shape
of ``cd/samples/cd.yml``: tag push, ``cd-rehearsal/`` branch push, labelled-PR, schedule and dispatch
triggers only
(every ``push.branches`` pattern under ``cd-rehearsal/``; no ``paths`` or ``-ignore``);
``contents: read``; a concurrency
group on the ref, never cancelled; no ``secrets: inherit`` or workflow ``env``; no action of
ci-infrastructure but ``require-ci-approval``; a non-CI secret
only in a publish job (in the gate's job also a ``NEXUS_TEST_REPO_URL_*``, and the upload token
as the release-gate step's ``NEXUS_AUTH``; that job hardened as above); publish jobs as above, on an ECMWF runner, in an ECCR container, with no ``env`` that changes how processes start (``LD_*``, ``BASH_ENV``, ``PATH``, ``PYTHON*``,
``GIT_*``, ...) in the job, a step or ``container.env``, no ``container.options``,
``container.volumes`` or ``services``, downloading only this run's artifacts (no ``run-id``, ``repository`` or
``github-token``), needing every build and test job and running exactly
``if: ${{ !cancelled() && needs.gate.outputs.publish == 'true' && !contains(needs.*.result, 'failure') }}``,
with a ``name`` that uses no ``matrix``;
no ``${{ }}`` inside ``run:``; one cd-infrastructure ref, other actions pinned by SHA; every job
needing ``ci-approval`` and ``gate`` directly; every ``upload-artifact`` with ``overwrite: true``.

.. code-block:: yaml

   - repo: local
     hooks:
       - id: check-cd-workflow
         name: hold the release workflow to its safe shape
         language: python
         entry: cd-infrastructure-check-workflow
         additional_dependencies:
           - cd-infrastructure @ git+https://github.com/ecmwf/ci-infrastructure@<SHA>#subdirectory=cd
         files: ^\.github/workflows/cd-v3\.yml$

A local hook, because pre-commit installs only what is at the root of a repository.

A repo that also runs the ``check-ci-credentials`` hook exempts the gate job, which holds the test
Nexus secrets beside a checkout, in ``.github/ci-approval-allowlist.yml``:

.. code-block:: yaml

   credentials:
     - workflow: cd-v3.yml
       jobs: [gate]
       reason: The release gate probes the test Nexus; check-cd-workflow holds the job's shape.

Job names
---------

GitHub does not evaluate the ``name`` of a matrix job it skips: ``publish-nexus`` is skipped in
every rehearsal, and ``name: publish-nexus (${{ matrix._release.leg_id }})`` showed literally
as that text (run ``40902451849`` of eckit-cd-test). Any expression on ``matrix`` is the same,
``format()`` included, so ``check-cd-workflow`` refuses one in a publish job's name. A static
name gets every matrix value of the leg appended
(``publish-nexus (./.ci/build.sh.j2, rpm, rocky-9, g++-11, ...)``): long, but right whether the
job runs or is skipped. ``build-package`` and ``itest-package`` name the leg (``build-package
(${{ matrix._release.leg_id }})``); they are skipped only when there is no rpm or deb leg, and then
show the expression. A short name for both cases would need a matrix of only the leg id, which
is not done.

Re-runs and resume
------------------

.. list-table::
   :header-rows: 1

   * - situation
     - rpm, deb (Nexus)
     - HPC module
   * - Re-run failed jobs (same artifacts)
     - the same bytes are on Nexus: no-op
     - ``.release.json`` has the same digest: no-op
   * - Re-run all, or a new run for the same tag and commit
     - the gate's probe finds it: build skipped, publish records it
     - the build job finds it under the prefix: build skipped, promote records it
       (a production root only, see below)
   * - Same version, different commit
     - the gate refuses a moved tag; an upload of other bytes fails
     - the gate refuses a moved tag; the build job and promote refuse another release
   * - Interrupted promote
     - n/a
     - the stale lock is broken, ``.incoming`` removed, promote redone
   * - More than 30 days later (artifacts expired)
     - a new rc
     - a new rc

Under the default ``$SCRATCH`` root "Re-run all jobs" rebuilds an HPC module that is promoted
already: the build runs as ``citester`` and promote as ``deployer``, and each has its own
``$SCRATCH``, so the build job does not find it. Promote then refuses the new bytes. Use "Re-run
failed jobs", or tag a new rc.

Every upload sets ``overwrite: true``, so a re-run job can replace its own artifact; the
artifact names carry the ``job_key`` (package, tag, leg, commit), so runs never share one.
``record`` writes ``release-record.json`` (the gate's provenance, and per leg its build
metadata, install test and Nexus receipt) and fails as *partial* when a piece is missing:
"Re-run failed jobs" completes the release.

Locally
-------

.. code-block:: console

   $ cd-infrastructure-render --list
   $ cd-infrastructure-render --leg 'release-packages (rocky-9, g++-11, release)' \
       --release prerelease --tag 2.5.0-rc1 -o release.sh

renders the build script exactly as the gate hands it to ``run-release-script``: the CPack cache
and build metadata are rendered into it, so it runs with nothing but bash and the leg's image.
A tarball leg's script needs ``CI_BUILD_DIR`` and ``CI_INSTALL_PREFIX`` set to directories outside the
checkout (the default is inside it): it packs the checkout, and refuses one that holds anything else.

.. code-block:: console

   $ cd-infrastructure-render --leg 'release-hpc (hpc-atos-gnu, g++-8, release)' \
       --release prerelease --tag 2.5.0-rc1 [--hpc-root '$SCRATCH/cd-v3-dry-run'] -o release-hpc.sh

renders the HPC leg's SLURM job script (``#SBATCH`` header first). ``build-release-on-hpc`` hands the job
the prefix expanded on the cluster; rendered here it keeps ``"$SCRATCH"``, which bash expands
where it runs.
