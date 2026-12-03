"""Entry point for python3 -m harness_doctor."""

import sys

sys.dont_write_bytecode = True

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
