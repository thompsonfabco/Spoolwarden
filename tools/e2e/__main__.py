"""Module entrypoint for `python3 -m tools.e2e`."""
from __future__ import annotations

import sys

from tools.e2e.runner import main

if __name__ == "__main__":
    sys.exit(main())
