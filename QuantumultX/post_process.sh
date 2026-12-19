#!/usr/bin/bash
#shellcheck shell=bash

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd) || exit 1
cd -- "${SCRIPT_DIR}/.." || exit 1
exec python3 "${SCRIPT_DIR}/../scripts/Convert2QX.py" --post-process "$@"
