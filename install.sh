#!/bin/sh
# No sudo, pip, shell profile changes, or network access.
set -eu
python_bin=${PYTHON:-python3}
if ! command -v "$python_bin" >/dev/null 2>&1; then
    printf '%s\n' '安装失败：找不到 Python 3。请先安装 Python 3.11 或更新版本：https://www.python.org/downloads/macos/' >&2
    exit 1
fi
python_path=$(command -v "$python_bin")
case $python_path in
    /*) ;;
    */*) python_path="$(CDPATH='' cd -- "$(dirname -- "$python_path")" && pwd -P)/$(basename -- "$python_path")" ;;
esac
PYTHON=$python_path
export PYTHON
script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
exec "$python_path" -I -B "$script_dir/scripts/manage_install.py" install "$@"
