#!/usr/bin/env python3
"""Launcher for imgpicker. Run it from the folder where you want the images:
they are saved in ./downloads/. See `python pick_images.py --help`.

Requires Pillow (pip install pillow). Optional: open_clip + torch for
image-content classification (pip install open_clip_torch).
"""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

try:
    from imgpicker.app import main
except ImportError as e:
    sys.exit(f"Missing dependency: {e}. Install it with  pip install pillow")

if __name__ == "__main__":
    sys.exit(main(default_csv=HERE / "images.csv"))
