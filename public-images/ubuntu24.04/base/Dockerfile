# syntax=docker/dockerfile:1
# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0
# Conventions: public-images/README.md
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
ENV PIP_BREAK_SYSTEM_PACKAGES=1

# sudo so the same scripts work as root in containers and on hosted runners.
# ctest (with cmake) and pytest are used undeclared by every repo; pytest is the
# distro package because ecflow's tests run `/usr/bin/python3 -m pytest`.
# bison + flex: without them eckit's build stays GREEN while silently dropping
# eckit::sql and eckit::cmd. zstd unpacks HPC install archives.
#
# No compiler: the toolchain belongs to the named variant. `make` stays, cmake's
# default generator needs it. `pkg-` is apt's "do not install", not a typo:
# python3-dev and python3-pip pull dpkg-dev, which Recommends build-essential,
# which Depends on gcc and g++.
RUN apt-get update && apt-get install -y --no-install-recommends \
    sudo \
    git \
    openssh-client \
    bison \
    flex \
    curl \
    diffutils \
    procps \
    wget \
    ca-certificates \
    gnupg \
    cmake \
    ninja-build \
    jq \
    unzip \
    bzip2 \
    zstd \
    xz-utils \
    patch \
    lsb-release \
    software-properties-common \
    make \
    dpkg-dev \
    python3 \
    python3-dev \
    python3-pip \
    python3-venv \
    python3-pytest \
    python-is-python3 \
    libssl-dev \
    zlib1g-dev \
    uuid-dev \
    libopenjp2-7-dev \
    libcurl4-openssl-dev \
    libncurses-dev \
    build-essential- \
    gcc- \
    g++- \
 && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /etc/apt/keyrings \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
    | tee /etc/apt/keyrings/githubcli-archive-keyring.gpg > /dev/null \
 && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) \
    signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] \
    https://cli.github.com/packages stable main" \
    > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends gh \
 && rm -rf /var/lib/apt/lists/*

COPY public-images/distrust-emudhra.sh /tmp/
RUN sh /tmp/distrust-emudhra.sh && rm /tmp/distrust-emudhra.sh

COPY public-images/ssh/ /tmp/ssh/
RUN sh /tmp/ssh/setup-ssh.sh && rm -r /tmp/ssh

# uv, pinned to the same version in every base. ci-infrastructure gets its own
# uv-managed CPython and venv under /opt/ci-infrastructure, kept apart from every
# Python a build may use: recipes create theirs in UV_PYTHON_INSTALL_DIR.
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /usr/local/bin/
ENV UV_PYTHON_INSTALL_DIR=/opt/uv/python \
    UV_PYTHON_PREFERENCE=only-managed \
    UV_LINK_MODE=copy

# Install ci-infrastructure from the build context, so an image tagged <sha>
# contains <sha> (src/, pyproject.toml and LICENSE are tag paths). LICENSE must be
# copied: setuptools silently builds a wheel without a missing license file. Not
# editable: _ensure-python-ci-infrastructure hashes the installed *.py files.
COPY pyproject.toml LICENSE /tmp/ci-infrastructure/
COPY src /tmp/ci-infrastructure/src
RUN UV_PYTHON_INSTALL_DIR=/opt/ci-infrastructure/python \
    uv venv --no-cache --python 3.12 /opt/ci-infrastructure/venv \
 && uv pip install --no-cache --python /opt/ci-infrastructure/venv/bin/python "/tmp/ci-infrastructure[runtime]" \
 && rm -rf /tmp/ci-infrastructure

# _ensure-python-ci-infrastructure reuses this interpreter instead of a venv. It
# lives outside _work, which ARC's Kubernetes mode overlays per job.
ENV CI_INFRASTRUCTURE_PYTHON=/opt/ci-infrastructure/venv/bin/python

# The baked commit, named in _ensure-python-ci-infrastructure's mismatch error.
# Declared late to keep the pip layer cached.
ARG SOURCE_REVISION=""
ENV CI_INFRASTRUCTURE_BAKED_REF=${SOURCE_REVISION}

# Make container ARC/GitHub-Actions compatible
ENTRYPOINT []
CMD []

WORKDIR /workspace

# GitHub's step shell sources $BASH_ENV, so every bash step announces the image.
COPY public-images/announce-image.sh /opt/ci/announce-image.sh
ENV BASH_ENV=/opt/ci/announce-image.sh

# A job cannot read the image's labels, hence env.
# Re-declared in every image: an inherited copy would announce the base.
ARG IMAGE_NAME=""
ARG IMAGE_TAG=""
ARG IMAGE_CREATED=""
ARG IMAGE_DOCKERFILE_URL=""
ENV CI_IMAGE_NAME=${IMAGE_NAME} \
    CI_IMAGE_TAG=${IMAGE_TAG} \
    CI_IMAGE_CREATED=${IMAGE_CREATED} \
    CI_IMAGE_DOCKERFILE_URL=${IMAGE_DOCKERFILE_URL}
