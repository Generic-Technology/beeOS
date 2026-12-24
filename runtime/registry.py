"""注册装配完成的 BeeBox，按盒子和任务类型锁定履约所需的版本。"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Protocol

from core import BeeBox, Beeline, metrics
from core.beebox import BeeBoxDefinition, PluginContext
from runtime.execution.runner import HandlerRunner
from runtime.persistence.errors import BoxResolutionError
from runtime.support.resources import BoxBinding


class BoxPackage(Protocol):
    """业务盒子交给注册表的两个入口。"""

    BOX: BeeBox
    COMPUTERS: dict[str, metrics.Computer]


@dataclass(frozen=True)
class RegisteredBox:
    """定义、路线、执行器和度量算法始终来自同一次登记。"""

    definition: BeeBoxDefinition
    beeline: Beeline
    runner: HandlerRunner
    plugin_context: PluginContext
    computers: Mapping[str, metrics.Computer]


class BoxRegistry(Mapping[str, RegisteredBox]):
    def __init__(self, packages: Iterable[BoxPackage] = ()) -> None:
        self._entries: dict[str, RegisteredBox] = {}
        self._readonly = False
        for package in packages:
            self.register(package)

    def __getitem__(self, box_id: str) -> RegisteredBox:
        return self._entries[box_id]

    def __iter__(self) -> Iterator[str]:
        return iter(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def register(self, package: BoxPackage) -> None:
        """先校验所有声明，再一次性登记完整的盒子。"""
        if self._readonly:
            raise TypeError("不能向只读的盒子目录注册新盒子")
        box = package.BOX
        box_id = box.definition.id
        if box_id in self:
            raise ValueError(f"重复注册 BeeBox {box_id!r}")

        computers = dict(package.COMPUTERS)
        missing = metrics.unwired(box.definition, computers)
        extra = metrics.orphan_computers(box.definition, computers)
        if missing or extra:
            raise ValueError(
                f"{box_id} 度量算法与声明不符，缺少 {missing}，多出 {extra}"
            )

        self._entries[box_id] = RegisteredBox(
            definition=box.definition,
            beeline=box.beeline,
            runner=HandlerRunner(box.handlers, owner=box_id),
            plugin_context=box.plugin_context,
            computers=MappingProxyType(computers),
        )

    def subset(self, ids: Iterable[str]) -> BoxRegistry:
        """仅复制授权条目，空集保持为空，不回退到默认注册表。"""
        selected = BoxRegistry()
        selected._entries = {bid: self[bid] for bid in ids if bid in self}
        selected._readonly = True
        return selected

    def resolve_box_binding(self, box_id: str, box_task: str) -> BoxBinding:
        entry = self.get(box_id)
        if entry is None:
            raise BoxResolutionError(
                f"unknown box_id: {box_id!r} (registered: {sorted(self)})"
            )
        definition = entry.definition
        task = definition.get_task(box_task)
        if task is None:
            raise BoxResolutionError(
                f"box {box_id!r} does not accept task type {box_task!r} "
                f"(available: {[t.type for t in definition.task]})"
            )
        beeline = entry.beeline
        if beeline.id != task.beeline_id:
            raise BoxResolutionError(
                f"beeline id mismatch: definition pins {task.beeline_id!r}, "
                f"registry has {beeline.id!r}"
            )
        if beeline.version != task.beeline_version:
            raise BoxResolutionError(
                f"beeline version mismatch: definition pins "
                f"{task.beeline_id}@v{task.beeline_version}, "
                f"registry has v{beeline.version}"
            )
        return BoxBinding(
            box_id=box_id,
            beebox_id=definition.id,
            beebox_version=definition.version,
            beeline_id=beeline.id,
            beeline_version=beeline.version,
            definition=definition,
            beeline=beeline,
            runner=entry.runner,
            plugin_context=entry.plugin_context,
        )
