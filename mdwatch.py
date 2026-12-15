#!/usr/bin/env python3
"""允许直接 `./mdwatch.py` 运行（无需安装）。"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mdwatch.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
