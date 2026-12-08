#!/usr/bin/env python3
"""Start the SSR Checker web interface: ``python run.py [--host 127.0.0.1] [--port 5000]``."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from ssr_checker.__main__ import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
