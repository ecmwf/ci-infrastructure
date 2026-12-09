#!/bin/sh
# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0
#
# Run as root by every base image. Appends, so images on top can add hosts too.
set -eu

install -d -m 755 /etc/ssh/ssh_config.d
install -m 644 /tmp/ssh/github.conf /etc/ssh/ssh_config.d/github.conf
cat /tmp/ssh/github_known_hosts >> /etc/ssh/ssh_known_hosts
chmod 644 /etc/ssh/ssh_known_hosts
