# syntax=docker/dockerfile:1
# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0
FROM quay.io/pypa/manylinux_2_28_x86_64:latest

# Upstream prepends gcc-toolset-14 and /opt/clang to PATH; the variants expose
# only versioned names, so a build has to set CC/CXX/FC.
ENV PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# /usr/bin/python3 is 3.6 and rpm scripts need it, so builds get the python3.12
# package, with pytest from pip in that interpreter (ecflow's tests
# run `<interpreter> -m pytest`). CRB (powertools) carries the variants' -devel
# packages. `dnf update expat` fixes python3.12's pyexpat on aarch64.
# Upstream also ships the system gcc 8.5; its toolchain is the variant's.
RUN dnf -y install --setopt=install_weak_deps=False dnf-plugins-core \
 && dnf config-manager --set-enabled powertools \
 && dnf -y install --setopt=install_weak_deps=False \
    sudo \
    git \
    openssh-clients \
    bison \
    flex \
    curl \
    diffutils \
    procps-ng \
    ncurses-devel \
    wget \
    ca-certificates \
    gnupg2 \
    cmake \
    ninja-build \
    jq \
    unzip \
    bzip2 \
    zstd \
    make \
    rpm-build \
    redhat-rpm-config \
    python3.12 \
    python3.12-devel \
    python3.12-setuptools \
    python3.12-pip \
    openssl-devel \
    zlib-devel \
    libuuid-devel \
    openjpeg2-devel \
    libcurl-devel \
 && dnf -y update expat \
 && dnf -y remove gcc cpp \
 && for b in cc c++ gcc g++; do ! command -v "$b" >/dev/null || exit 1; done \
 && dnf clean all && rm -rf /var/cache/dnf

RUN python3.12 -m pip install --no-cache-dir pytest

# Rocky ships no gh package: use the upstream RPM repo.
RUN dnf -y install --setopt=install_weak_deps=False 'dnf-command(config-manager)' \
 && dnf config-manager --add-repo https://cli.github.com/packages/rpm/gh-cli.repo \
 && dnf -y install --setopt=install_weak_deps=False gh \
 && dnf clean all && rm -rf /var/cache/dnf

COPY public-images/distrust-emudhra.sh /tmp/
RUN sh /tmp/distrust-emudhra.sh && rm /tmp/distrust-emudhra.sh

COPY public-images/ssh/ /tmp/ssh/
RUN sh /tmp/ssh/setup-ssh.sh && rm -r /tmp/ssh

COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /usr/local/bin/
ENV UV_PYTHON_INSTALL_DIR=/opt/uv/python \
    UV_PYTHON_PREFERENCE=only-managed \
    UV_LINK_MODE=copy
COPY pyproject.toml LICENSE /tmp/ci-infrastructure/
COPY src /tmp/ci-infrastructure/src
RUN UV_PYTHON_INSTALL_DIR=/opt/ci-infrastructure/python \
    uv venv --no-cache --python 3.12 /opt/ci-infrastructure/venv \
 && uv pip install --no-cache --python /opt/ci-infrastructure/venv/bin/python "/tmp/ci-infrastructure[runtime]" \
 && rm -rf /tmp/ci-infrastructure

ENV CI_INFRASTRUCTURE_PYTHON=/opt/ci-infrastructure/venv/bin/python

ARG SOURCE_REVISION=""
ENV CI_INFRASTRUCTURE_BAKED_REF=${SOURCE_REVISION}

ENTRYPOINT []
CMD []

WORKDIR /workspace

COPY public-images/announce-image.sh /opt/ci/announce-image.sh
ENV BASH_ENV=/opt/ci/announce-image.sh

ARG IMAGE_NAME=""
ARG IMAGE_TAG=""
ARG IMAGE_CREATED=""
ARG IMAGE_DOCKERFILE_URL=""
ENV CI_IMAGE_NAME=${IMAGE_NAME} \
    CI_IMAGE_TAG=${IMAGE_TAG} \
    CI_IMAGE_CREATED=${IMAGE_CREATED} \
    CI_IMAGE_DOCKERFILE_URL=${IMAGE_DOCKERFILE_URL}
