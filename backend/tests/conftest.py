"""pytest 配置：确保测试运行目录在 backend/ 下，Python 路径包含当前目录。

同时每个用例都从一份干净的示例数据开始：服务是进程级单例、数据在内存里，
不同用例的签收/排船会互相污染，所以在用例前后重置 store。业务代码本身不变。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.seed import SEED_ROWS  # noqa: E402
from app.store import store  # noqa: E402


def _reset() -> None:
    store._tables = {name: [dict(row) for row in rows] for name, rows in SEED_ROWS.items()}


@pytest.fixture(autouse=True)
def clean_store():
    _reset()
    yield
    _reset()
