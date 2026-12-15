# syntax=docker/dockerfile:1
# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0
FROM eccr.ecmwf.int/public-ci-images/ubuntu24.04-base:latest

# Lint and analysis lanes: each picks gcc-13 or clang-18.
# libstdc++-13-dev: clang++ compiles against GCC's libstdc++ headers.
RUN apt-get update && apt-get install -y \
    gcc-13 \
    g++-13 \
    clang-18 \
    clang++-18 \
    clang-tidy-18 \
    libomp-18-dev \
    libstdc++-13-dev \
    libc6-dev \
    cppcheck \
    valgrind \
    gcovr \
 && rm -rf /var/lib/apt/lists/*

ARG IMAGE_NAME=""
ARG IMAGE_TAG=""
ARG IMAGE_CREATED=""
ARG IMAGE_DOCKERFILE_URL=""
ENV CI_IMAGE_NAME=${IMAGE_NAME} \
    CI_IMAGE_TAG=${IMAGE_TAG} \
    CI_IMAGE_CREATED=${IMAGE_CREATED} \
    CI_IMAGE_DOCKERFILE_URL=${IMAGE_DOCKERFILE_URL}
