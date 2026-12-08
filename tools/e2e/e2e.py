#!/usr/bin/env python3
"""The end-to-end scenarios of tools/e2e/run.sh. Run by run.sh as root; not on its own.

  python3 -I tools/e2e/e2e.py --work DIR [--only a,d,c,b,e,f,g,h,i; v1,v2,v3,v5,v6,v7,v8 too] [--previous vX.Y.Z] [--storage-previous vX.Y.Z,...]

Thin CLI entrypoint over the tools.e2e package.
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tools.e2e.runner import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
