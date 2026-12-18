"""启动云识澄弈。本机默认只开在 127.0.0.1:8900，容器里用环境变量放开。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "backend"))

import uvicorn

if __name__ == "__main__":
    host = os.environ.get("JINGXU_HOST", "127.0.0.1")
    port = int(os.environ.get("JINGXU_PORT", "8900"))
    uvicorn.run("app.main:app", host=host, port=port, reload=False)
