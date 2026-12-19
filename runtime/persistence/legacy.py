"""runtime.persistence.legacy - 旧 JSONL 运行记录的只读历史视图

按 docs/runtime-persistence-model.md §6：
新 runtime 只写 PostgreSQL，不再写 JSONL；旧的 `logs/task_runs.jsonl`
退为**只读历史**——只提供查询方法，不创建文件、不追加、不修改、不自动重放。

若文件不存在，视图为空（不会顺手创建一个空文件）。
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any, Optional


class LegacyJsonlView:
    """旧 JSONL 历史记录的只读查询视图"""

    read_only = True

    def __init__(self, path: str | Path = "logs/task_runs.jsonl") -> None:
        self.path = Path(path)
        self.corrupt_lines = 0
        self._records: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        records: list[dict[str, Any]] = []
        corrupt = 0
        if self.path.exists():
            with self.path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        records.append(json.loads(line))
                    except json.JSONDecodeError:
                        corrupt += 1
        self._records = records
        self.corrupt_lines = corrupt

    def reload(self) -> int:
        """重新读取文件，返回当前记录条数"""
        self._load()
        return len(self._records)

    def list_recent(
        self, limit: int = 20, box_id: Optional[str] = None
    ) -> list[dict[str, Any]]:
        records = self._records
        if box_id is not None:
            records = [r for r in records if r.get("box_id") == box_id]
        return sorted(
            records, key=lambda r: r.get("created_at") or "", reverse=True
        )[:limit]

    def get_run(self, task_run_id: str) -> Optional[dict[str, Any]]:
        """按 task_run_id 取最新一条历史记录（追加日志里最新即当前）"""
        found: Optional[dict[str, Any]] = None
        for record in self._records:
            if record.get("task_run_id") == task_run_id:
                found = record
        return found

    def list_by_status(self, status: str) -> list[dict[str, Any]]:
        return [r for r in self._records if r.get("status") == status]

    def count_by_status(self) -> dict[str, int]:
        return dict(Counter(str(r.get("status")) for r in self._records))

    def list_boxes(self) -> list[str]:
        return sorted({str(r.get("box_id")) for r in self._records if r.get("box_id")})

    def __len__(self) -> int:
        return len(self._records)
