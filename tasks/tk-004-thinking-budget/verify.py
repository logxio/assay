#!/usr/bin/env python3
"""Hidden boundary probe verifier."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from probe_checks import main
if __name__ == "__main__":
    sys.exit(main(Path(__file__).resolve().parent.name))
