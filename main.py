#!/usr/bin/env python3
"""Entry point, including isolated (-I) installed launchers."""

import sys
from pathlib import Path

if sys.version_info < (3, 11):
    raise SystemExit("今日运势需要 Python 3.11 或更新版本。")

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

# The installed launcher uses -I, so the application directory must be added first.
from daily_fortune.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
