"""Run V2.4 release gates plus all inherited V2.3 acceptance checks."""

import os
import runpy
from pathlib import Path

if __name__ == "__main__":
    runner = runpy.run_path(str(Path(__file__).with_name("verify-v23-release.py")))
    runner["run"](dict(os.environ), v24=True)
