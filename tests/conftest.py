"""Point the MCP proxy at the local API stand-in before the app is imported."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from tests.upstream_standin import start  # noqa: E402

os.environ["GOLINKS_API_URL"] = start()
