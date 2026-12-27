"""pytest 公共配置：把项目根加入 sys.path，供 voice_service / anki_addon 导入。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
