#!/usr/bin/env python3
"""服务启动入口：可用 `python3 -I run.py` 隔离模式启动。"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.server import main  # noqa: E402

if __name__ == "__main__":
    main()
