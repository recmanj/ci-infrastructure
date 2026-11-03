<!--
SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)

SPDX-License-Identifier: Apache-2.0
-->

# Public CI images

The images CI jobs run in. They are published to `eccr.ecmwf.int/public-ci-images` (world-readable).
[`images.yml`](../.github/workflows/images.yml) builds, tests and pushes them through [`build-image.sh`](../build-image.sh).
The private images live in [ecmwf/ci-container-images](https://github.com/ecmwf/ci-container-images) and follow the same rules.

## Naming

`public-images/<platform>/<variant>/Dockerfile` is published as `public-ci-images/<platform>-<variant>`.

- `base` has system packages, cmake, Python and the baked `ci_infrastructure` package. It has **no compiler**.
- Every `base` provides the same libraries and lists each one, even where another package would pull it in: an SSH client (routed to GitHub over port 443, `ssh/`), uv (the way to a Python; the distribution's `python3` is not guaranteed), the C libraries zlib, ncurses, OpenSSL and libcurl with headers, `diffutils`, procps (`ps`), and the command-line tools `verify-environment.sh` checks. Only libraries any compiler on the platform can use belong in a base: C libraries and C++ libraries with an `extern "C"` API (the platform's C ABI), and header-only libraries (compiled by the consumer). A C++ library whose binary API passes C++ types depends on the compiler's C++ ABI and standard library: it comes from stack-dependencies, is baked into a derived image (as Boost and Qt in the `boost-qt` variants), or is an HPC module.
- Every variant `FROM`s its platform's `base` directly. Variants never build on each other.
- The name is the whole toolchain. `gcc<N>`, `clang<N>` and `gfortran<N>` each promise that compiler with working OpenMP, `openmpi` a working `mpicc`/`mpirun`, and `rust<X.Y>` that Rust toolchain with `clippy` and `rustfmt`, linking with the named gcc. Nothing else is installed, except the libraries a name lists (`boost-qt6`).
- A `rolling-*` platform tracks upstream and is rebuilt nightly.
- `release` promises what release builds link and package with; see [Release images](#release-images).

[`verify-environment.sh`](verify-environment.sh) checks this contract.

| Platform | gcc | Qt | boost | cmake | Python |
|---|---|---|---|---|---|
| `ubuntu22.04` | 11 | 6 | 1.74 | 3.31.6 | 3.11 (from source) |
| `ubuntu24.04` | 12, 13 | 6 | 1.83 | 3.28 | 3.12 |
| `ubuntu26.04` | 15 | 6 | 1.90 | 4.2 | 3.14 |
| `rocky8` | 8.5 | **5** | 1.66 | 3.26 | 3.12 |
| `rocky9` | 11 | **5** | 1.75 | 3.31 | 3.12 |
| `rocky10` | 14 | 6 | 1.83 | 3.31 | 3.12 |
| `debian11` | 10 | **5** | 1.74 | 3.18 | 3.11 (from source) |
| `debian12` | 12 | 6 | 1.74 | 3.31.6 | 3.11 (from source) |
| `debian13` | 14 | 6 | 1.83 | 3.31 | 3.13 |
| `fedora43` | 15 | 6 | 1.83 | 3.31 | 3.14 |
| `fedora44` | 16 | 6 | 1.90 | 4.3 | 3.14 |
| `rolling-arch` | newest | 6 | newest | newest | newest |

## Release images

`<platform>/gcc<N>-gfortran<N>-release` is the platform's gcc variant plus what a release build
(CD v3, `[matrix.release-*]`) links and packages with, so the package it builds has every optional
feature its project offers and nothing is installed at build time. Release builds use `:latest`
and record the tag they ran in (`CI_IMAGE_TAG`): registry cleanup keeps only the two newest
versions, so a pinned tag would disappear.

- It holds the platform's packager (`rpm-build`; `dpkg-dev` and `file` on Debian and Ubuntu) and these libraries with headers, from the
  distribution and its add-on repositories (EPEL, CRB/PowerTools), except libaec where noted below:
  libaec, bzip2, lz4, BLAS/LAPACK and Eigen. A project that needs another library adds it to every
  release image in one change.
- Only distribution versions that are still supported get one: today rocky8, rocky9, rocky10,
  fedora43, fedora44, debian12, debian13, ubuntu22.04, ubuntu24.04 and ubuntu26.04.
- The list is a promise across platforms, but the versions are the distribution's, except libaec.
- libaec is built from source where the distribution's is unusable for eckit (`find_package(libaec 1.1.4)`):
  rocky8 (1.0.2), rocky10 (EPEL, 1.1.3), debian12 and ubuntu22.04 (1.0.6), ubuntu24.04 (1.1.2),
  debian13 (1.1.3), and fedora43, whose 1.1.4 has a CMake config that needs a `libaec.a` it does
  not ship. There it is the pinned 1.1.7, static only and position-independent (`-fPIC`), under
  `/usr/local` (`lib`, not `lib64`), and its CMake config defaults to the static targets
  (`libaec_USE_STATIC_LIBS ON`). A package therefore embeds libaec and depends on no libaec the
  target may lack, and no `/usr/local` RPATH reaches it. The distribution's `-devel`/`-dev` package
  is not installed there. To bump it, change `LIBAEC_VERSION` and `LIBAEC_SHA256` in every
  Dockerfile that has them.

`verify-environment.sh` builds, links and runs a program against each library with the image's gcc,
and runs `find_package(libaec 1.1.4)` as eckit calls it. On a source-built image it also checks that
`libaec::aec` is the static library under `/usr/local/lib`, that there is only one `libaec.h`, and
that no shared libaec is under `/usr/local`.

## Tags and rebuilds

- The tag is the short SHA of the last commit touching the image's inputs. The inputs are its directory, its base's directory, `src`, `pyproject.toml`, `LICENSE`, and the shared files in `public-images/` the bases copy (`announce-image.sh`, `distrust-emudhra.sh`, `ssh/`).
- Rolling images add the date: `<sha>-<YYYYMMDD>`.
- **An image is rebuilt when its tag is not in the registry.** That is the only rule. Don't add `paths:` filters, diffs against a base or lists of images.
- Each job builds the image, runs `build-image.sh --test`, and pushes that same image. Pushes happen on `main` only.
- A push to `main` also moves `:latest`.

## Self-description

The base bakes `CI_IMAGE_NAME`, `CI_IMAGE_TAG`, `CI_IMAGE_CREATED` and `CI_IMAGE_DOCKERFILE_URL` into the environment.
Every job prints them through `BASH_ENV` or the `announce-image` action.

Docker `ENV` is inherited. **Every Dockerfile must re-declare the whole `CI_IMAGE_*` block**, or it announces itself as its base.
Copy the block from an existing image.

The base also sets `CI_INFRASTRUCTURE_PYTHON` and `CI_INFRASTRUCTURE_BAKED_REF`.
`_ensure-python-ci-infrastructure` uses them to reuse the baked package, or to reinstall it when it is stale.
`CI_INFRASTRUCTURE_PYTHON` is a venv on ci-infrastructure's own uv-managed CPython under `/opt/ci-infrastructure`, never on `PATH`.
Pythons for builds go to `UV_PYTHON_INSTALL_DIR` (`/opt/uv/python`); `verify-environment.sh` checks both.

## Adding, removing, pruning

- **Add:** create `<platform>/<variant>/Dockerfile` with `FROM eccr.ecmwf.int/public-ci-images/<platform>-base:latest`, and open a PR. Discovery is a glob, so there is no list to edit.
- **Remove:** deleting the directory stops the builds. The repository stays in Harbor and keeps serving `:latest`. Run the **Registry cleanup** workflow with task `orphans` to list or delete it.
- **Quota:** the project has 100 GiB. Registry cleanup prunes nightly and keeps the two newest versions and `latest`. A push failing with *"exceed the configured upper limit"* means the quota is full. Dispatch the cleanup with `delete`, then re-run the build.

## Building by hand

The build context is the repo root. `docker buildx` is required.

```sh
./build-image.sh ubuntu24.04/base                  # build
./build-image.sh --test ubuntu24.04/base           # build and verify
./build-image.sh --print-tag ubuntu24.04/clang18   # the tag it would get
./build-image.sh --discover --mode publish         # what CI would build now
./build-image.sh ubuntu24.04/base --push           # needs PUBLIC_ECCR_ROBOT_NAME/_TOKEN
```

## Secrets

| Secret | Used for |
|---|---|
| `PUBLIC_ECCR_ROBOT_NAME` / `_TOKEN` | pushing; secrets of the environment `eccr-push` (`main` only), used by the push job alone |
| `PUBLIC_ECCR_CLEANUP_ROBOT_NAME` / `_TOKEN` | registry cleanup (delete rights, no push); secrets of the environment `eccr-cleanup` (`main` only) |
| `CI_DISPATCHER_APP_PRIVATE_KEY` | dispatching the private image rebuild, with the variable `CI_DISPATCHER_APP_CLIENT_ID` |
| `SCRATCH_ECCR_ROBOT_NAME` / `_TOKEN` | handing tested images to the variants and the push job through the scratch registry (push and delete repositories, in that project only) |

The variable `SCRATCH_REGISTRY` (e.g. `eccr.ecmwf.int/ci-scratch`) names that registry project. A build job pushes a tested image there as `run-<run id>/<platform>-<variant>:built` (on pull requests only the bases its variants need) and records the pushed digest as a run artifact. The variants and, on `main`, the push job pull by that digest, never by the tag, because pull requests can write to the scratch project as well. The build jobs never hold the public robot, and the push job runs no Dockerfile. The run's repositories are deleted after it is green or cancelled; the project's retention rule removes the rest after a day, and garbage collection frees the space.
