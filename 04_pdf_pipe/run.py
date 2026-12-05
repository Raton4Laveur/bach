"""F5 entry. cwd is the parent folder, where the venv and .env live."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harvester.main import main

if __name__ == "__main__":
    raise SystemExit(main())
