#!/usr/bin/bash
#shellcheck shell=bash

# 保留定时任务和 proxychains 使用的入口及参数，Python 继承原调用环境。
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &> /dev/null && pwd)" || exit 17
exec python3 -u "${SCRIPT_DIR}/scripts/update.py" "$@"
