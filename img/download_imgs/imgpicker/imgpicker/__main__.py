import sys
from pathlib import Path

from .app import main

sys.exit(main(default_csv=Path(__file__).resolve().parent.parent / "images.csv"))
