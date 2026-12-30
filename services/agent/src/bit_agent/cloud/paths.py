"""BitAgent Cloud 根路径锚定与环境配置加载器。

保证无论从项目根目录还是任意外部目录执行 pytest / uvicorn / 评测脚本，所有相对路径均精确锚定至仓库根目录。
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

# services/agent/src/bit_agent/cloud/paths.py -> parents[5] 即仓库根目录
PROJECT_ROOT: Path = Path(__file__).resolve().parents[5]
ENV_FILE: Path = PROJECT_ROOT / ".env"


def load_cloud_env() -> Path:
    if ENV_FILE.exists():
        load_dotenv(dotenv_path=ENV_FILE, override=False)
    else:
        load_dotenv(override=False)
    return PROJECT_ROOT


def resolve_cloud_path(raw_path: str | Path) -> Path:
    p = Path(raw_path)
    if p.is_absolute():
        return Path(os.path.abspath(p))
    return Path(os.path.abspath(PROJECT_ROOT / p))
