"""Start Stick (delegates to backend/ingestion.py)."""

import runpy
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parent / "backend"
sys.path.insert(0, str(_BACKEND))
runpy.run_path(str(_BACKEND / "ingestion.py"), run_name="__main__")
