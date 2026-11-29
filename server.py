"""Start Molecule:  py server.py   (see README.md)."""
import sys
from pathlib import Path

from molecule.cli import main

if __name__ == "__main__":
    sys.exit(main(base_dir=Path(__file__).resolve().parent))
