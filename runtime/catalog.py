"""根据已注册的 BeeBox 生成目录、契约、示例、指标和体检结果。"""

from __future__ import annotations

from typing import Any

from core import Beeline
from core.contract import FieldDef, SchemaDef
from runtime import metrics
from runtime.registry import BoxRegistry
from runtime.support.box_health import BoxInspection, CatalogHealth, inspect_catalog

# 一张 1x1 的 JPEG（示例投料里的「图片」就是它）
_TINY_JPEG_DATA_URL = (
    "data:image/jpeg;base64,"
    "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0a"
    "HBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAA"
    "AAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AKp//2Q=="
)


def _sample_field(field: FieldDef, schemas: Any = None) -> Any:
    """按 FieldDef 生成示例值（payload 骨架）"""
    if field.media:
        return _TINY_JPEG_DATA_URL
    if field.type == "string":
        return f"demo-{field.name}"
    if field.type == "integer":
        return 0
    if field.type == "number":
        return 0.0
    if field.type == "boolean":
        return True
    if field.type == "enum":
        if field.values:
            return field.values[0]
        return "<enum>"
    if field.type == "array":
        return [_sample_field(field.items, schemas)] if field.items else []
    if field.type == "object":
        return {p.name: _sample_field(p, schemas) for p in (field.properties or [])}
    if field.type.startswith("ref:"):
        target = _resolve_schema(field.type[len("ref:") :], schemas)
        if target is None:
            return {}
        return {f.name: _sample_field(f, schemas) for f in target.fields}
    return None


def _resolve_schema(schema_id: str, schemas: Any) -> Any:
    """按 id 找 schema（ref: 的目标只在本盒的 schemas 里）"""
    if not schemas:
        return None
    if isinstance(schemas, dict):
        found = schemas.get(schema_id)
        return found if isinstance(found, SchemaDef) else None
    for s in schemas:
        if isinstance(s, SchemaDef) and s.id == schema_id:
            return s
    return None


def _payload_kind(schema) -> str:
    """投料框形态：由 task_schema 的形状决定，不在前端硬编码"""
    if schema is None:
        return "json"
    if any(f.media for f in schema.fields):
        return "media"
    has_complex = any(
        f.required and (f.type in ("array", "object") or f.type.startswith("ref:"))
        for f in schema.fields
    )
    return "json" if has_complex else "text"


def media_fields(schema) -> list:
    """schema 里声明为媒体的字段（投料口按它决定接收几张图）"""
    if schema is None:
        return []
    return [f for f in schema.fields if f.media]


class BoxCatalog:
    """目录仅查询注入的注册表，所见范围与实际可执行的盒子一致。"""

    def __init__(self, registry: BoxRegistry) -> None:
        self.registry = registry

    def _load_beeline(self, box_id: str, beeline_id: str | None) -> Beeline | None:
        entry = self.registry.get(box_id)
        if entry is None or (beeline_id and entry.beeline.id != beeline_id):
            return None
        return entry.beeline

    def registered_box_ids(self) -> set[str]:
        """返回当前注册范围内的盒子编号。"""
        return set(self.registry)

    def box_meta(self, box_id: str) -> dict[str, str]:
        """盒子的展示元信息（未注册盒子返回空 dict）"""
        entry = self.registry.get(box_id)
        if entry is None:
            return {}
        definition = entry.definition
        return {
            "display_name": definition.display_name,
            "value_stream": definition.value_stream,
            "role": definition.role,
        }

    def box_maturity(self, box_id: str) -> str:
        """盒子的成熟度：live（能跑）| skeleton（判据已声明，腿还没实现）"""
        entry = self.registry.get(box_id)
        if entry is None:
            return ""
        return entry.definition.result.maturity

    def declared_beeline_components(
        self, box_id: str, beeline_id: str | None = None
    ) -> list[dict[str, Any]]:
        """这只盒子声明的组件清单（按 beeline 声明的顺序）"""
        # 展示历史记录时保留唯一声明的回退。实际执行由注册表严格核对路线和版本。
        beeline = self._load_beeline(box_id, beeline_id) or self._load_beeline(
            box_id, None
        )
        if beeline is None:
            return []

        def node(op) -> dict[str, Any]:
            """复合组件保留子节点。"""
            item = {
                "op_id": op.op_id,
                "input": op.input,
                "output": op.output,
                "leaves_artifact": bool(op.leaves_artifact),
                "plugins": [
                    {"id": b.id, "extension_point": b.extension_point}
                    for b in op.plugins
                ],
                "children": [node(c) for c in op.children],
                "composite": bool(op.children),
            }
            return item

        return [node(op) for op in beeline.operations]

    def declared_beeline_ops(
        self, box_id: str, beeline_id: str | None = None
    ) -> list[str]:
        """这只盒子声明的 op 链（按 beeline 声明的顺序）"""
        # 展示历史记录时保留唯一声明的回退。实际执行由注册表严格核对路线和版本。
        beeline = self._load_beeline(box_id, beeline_id) or self._load_beeline(
            box_id, None
        )
        if beeline is None:
            return []
        return [op.op_id for op in beeline.all_operations()]

    def list_task_entries(self, box_id: str) -> list[dict[str, Any]]:
        """列出某 box 可接收的 task 入口（task_type + 触发说明 + 示例 payload + 内部工位）"""
        entry = self.registry.get(box_id)
        if entry is None:
            return []
        definition = entry.definition
        entries = []
        for task in definition.task:
            schema = definition.get_schema(task.task_schema)
            sample = (
                {f.name: _sample_field(f, definition.schemas) for f in schema.fields}
                if schema is not None
                else {}
            )
            beeline = self._load_beeline(box_id, task.beeline_id)
            beeline_ops = (
                [op.op_id for op in beeline.operations] if beeline is not None else []
            )
            entries.append(
                {
                    "task_type": task.type,
                    "trigger": task.trigger,
                    "sample_payload": sample,
                    "beeline_ops": beeline_ops,
                    "payload_kind": _payload_kind(schema),
                    "accepts_free_text": bool(task.accepts_free_text),
                    "media_fields": [
                        {
                            "name": f.name,
                            "media": f.media,
                            "accept": f.accepted_media_types(),
                        }
                        for f in media_fields(schema)
                    ],
                    "fields": [
                        {
                            "name": f.name,
                            "type": f.type,
                            "required": f.required,
                            "media": f.media,
                            "description": f.description or "",
                            "values": list(f.values) if f.values else None,
                            "item_type": (f.items.type if f.items else None),
                        }
                        for f in (schema.fields if schema else [])
                    ],
                }
            )
        return entries

    def box_manifest(self, box_id: str) -> dict[str, Any]:
        """盒子的完整自描述——它作为独立 API 单元时对外的全部契约"""
        entry = self.registry.get(box_id)
        if entry is None:
            return {}
        definition = entry.definition
        result = definition.result
        tasks = []
        beelines = []
        for task in definition.task:
            schema = definition.get_schema(task.task_schema)
            tasks.append(
                {
                    "type": task.type,
                    "schema": task.task_schema,
                    "beeline_id": task.beeline_id,
                    "beeline_version": task.beeline_version,
                    "trigger": task.trigger,
                    "payload_kind": _payload_kind(schema),
                    "accepts_free_text": task.accepts_free_text,
                    "media_fields": [
                        {
                            "name": f.name,
                            "media": f.media,
                            "accept": f.accepted_media_types(),
                        }
                        for f in media_fields(schema)
                    ],
                    "required": [
                        {"name": f.name, "type": f.type, "media": f.media}
                        for f in (schema.fields if schema else [])
                        if f.required
                    ],
                }
            )
            beeline = self._load_beeline(box_id, task.beeline_id)
            if beeline is not None and beeline.id not in [b["id"] for b in beelines]:
                beelines.append(
                    {
                        "id": beeline.id,
                        "version": beeline.version,
                        "ops": [
                            {"id": op.op_id, "type": op.type}
                            for op in beeline.operations
                        ],
                    }
                )
        return {
            "box_id": definition.id,
            "version": definition.version,
            "description": definition.description,
            "display_name": definition.display_name,
            "value_stream": definition.value_stream,
            "tasks": tasks,
            "beelines": beelines,
            "produces": {
                "type": result.type,
                "view": result.view,
                "schema": result.result_schema,
                "fields": [
                    f.name
                    for f in (
                        definition.get_schema(result.result_schema).fields
                        if definition.get_schema(result.result_schema)
                        else []
                    )
                ],
            },
            "acceptance": [
                {"metric": r.metric, "op": r.op, "expected": r.value}
                for r in result.acceptance
            ],
            "exceptions": [
                {"condition": e.condition, "action": e.action}
                for e in result.exceptions
            ],
            "metrics": self.box_metrics_readings(box_id, []),
        }

    def box_metrics_readings(
        self,
        box_id: str,
        records: list[dict[str, Any]],
        *,
        window: int = metrics.WINDOW,
    ) -> list[dict[str, Any]]:
        """盒子声明的指标 + 履约历史实测 → 看板可渲染的读数"""
        entry = self.registry.get(box_id)
        if entry is None:
            return []
        return metrics.measure(
            entry.definition, records, entry.computers, window=window
        )

    def box_context(
        self,
        box_id: str,
        records: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """盒子的上下文——这只盒子是谁、吃什么、吐什么、跑得怎么样"""
        entry = self.registry.get(box_id)
        if entry is None:
            return {}
        definition = entry.definition
        result = definition.result
        consumes = []
        for task in definition.task:
            schema = definition.get_schema(task.task_schema)
            consumes.append(
                {
                    "task_type": task.type,
                    "task_schema": task.task_schema,
                    "required": [
                        {"name": f.name, "type": f.type}
                        for f in (schema.fields if schema else [])
                        if f.required
                    ],
                }
            )
        result_schema = definition.get_schema(result.result_schema)
        return {
            "value_stream": definition.value_stream,
            "role": definition.role,
            "self_name": definition.display_name or box_id,
            "consumes": consumes,
            "produces": {
                "type": result.type,
                "result_schema": result.result_schema,
                "fields": [
                    f.name for f in (result_schema.fields if result_schema else [])
                ],
            },
            "metrics": self.box_metrics_readings(box_id, records or []),
        }

    def box_inspection(self, box_id: str) -> BoxInspection | None:
        entry = self.registry.get(box_id)
        if entry is None:
            return None
        samples = {
            row["task_type"]: row["sample_payload"]
            for row in self.list_task_entries(box_id)
        }
        return BoxInspection(
            box_id=box_id,
            definition=entry.definition,
            beelines={entry.beeline.id: entry.beeline},
            sample_payloads=samples,
            has_runner=entry.runner is not None,
            metric_computers=dict(entry.computers),
        )

    def catalog_inspections(self) -> list[BoxInspection]:
        return [
            inspection
            for bid in sorted(self.registry)
            if (inspection := self.box_inspection(bid)) is not None
        ]

    def catalog_health(self) -> CatalogHealth:
        return inspect_catalog(self.catalog_inspections())
