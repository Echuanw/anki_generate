"""项目入口：用 `uv run python build.py ...` 调用 CLI。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from anki_generate.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
