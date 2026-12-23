"""运行时共享的盒子解析器、仓储和产物存储。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

from core.beebox import BeeBoxDefinition, PluginContext
from core.beeline import Beeline
from runtime.execution.runner import HandlerRunner
from runtime.persistence.cas import (
    ContentAddressedStore,
    pack_json_value,
    unpack_json_value,
)
from runtime.persistence.database import Database
from runtime.persistence.errors import TaskNotFound
from runtime.persistence.repository import RuntimeRepository


@dataclass(frozen=True)
class BoxBinding:
    """按 (box_id, box_task) 解析出的履约目标与锁定版本"""

    box_id: str
    beebox_id: str
    beebox_version: int
    beeline_id: str
    beeline_version: int
    definition: BeeBoxDefinition
    beeline: Beeline
    runner: HandlerRunner
    plugin_context: Optional[PluginContext] = None


BoxResolver = Callable[[str, str], BoxBinding]


class RuntimeResources:
    """所有模块共用一个仓储和同一个数据库事务边界。"""

    def __init__(
        self,
        database: Database,
        resolver: BoxResolver,
        artifact_store: Optional[ContentAddressedStore] = None,
    ) -> None:
        self.database = database
        self.repository = RuntimeRepository(database)
        self.resolver = resolver
        self.artifact_store = artifact_store

    # ------------------------------------------------------------------
    # 打包/还原（超过 64 KiB 的内容走 CAS）
    # ------------------------------------------------------------------

    def pack(self, value: Any) -> Any:
        return pack_json_value(value, self.artifact_store)

    def unpack(self, value: Any) -> Any:
        return unpack_json_value(value, self.artifact_store)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def get_state(self, order_id: Any) -> dict[str, Any]:
        return self.repository.get_state(order_id)

    def get_task_detail(self, task_id: Any) -> dict[str, Any]:
        detail = self.repository.get_task_detail(task_id)
        if detail is None:
            raise TaskNotFound(f"找不到任务：{task_id}")
        return detail
