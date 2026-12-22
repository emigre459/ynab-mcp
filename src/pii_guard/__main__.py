"""Entry point for ``python -m pii_guard``."""

import sys

from pii_guard.cli import main

if __name__ == "__main__":
    sys.exit(main())
