#!/bin/bash
# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

# Install Rust in the containers that build Linux wheels and run
# ThreadSanitizer. The Rust packages of the distributions they are based on are
# too old. CMakeLists.txt looks in ~/.cargo/bin, so PATH does not need to change.

set -euxo pipefail

curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs -o /tmp/rustup-init.sh
sh /tmp/rustup-init.sh -y --profile minimal --default-toolchain stable --no-modify-path
rm /tmp/rustup-init.sh
~/.cargo/bin/rustc --version
