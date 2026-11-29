"""Make the shared `finder` package (safety rules, search agent, Reddit source) importable.

The companion lives in a sub-folder of the Molecule project and reuses the same safety rules
as the main server, so there is exactly one copy of them to read and maintain.
"""
import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)
if ROOT not in sys.path:
    sys.path.append(ROOT)
