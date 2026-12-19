from __future__ import annotations

import os
import sys

from .components.workspace_composition.api import main


if __name__ == "__main__":
    if sys.prefix != sys.base_prefix:
        os.environ["AGENT_TOOLS_RUNTIME_PYTHON"] = sys.executable
    raise SystemExit(main())
