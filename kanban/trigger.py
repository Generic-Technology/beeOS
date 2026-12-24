"""旧版 Python 调用兼容。目录、绑定与执行器均来自同一个 Runtime 注册表。"""

from collections.abc import Mapping

from bootstrap import catalog, create_runtime_service, registry
from runtime.catalog import media_fields  # noqa: F401
from runtime.service import to_jsonable


class _RegistryView(Mapping):
    """老索引只读地映射单一登记记录，不保留另一份状态。"""

    def __init__(self, select):
        self._select = select

    def __getitem__(self, box_id):
        return self._select(registry[box_id])

    def __iter__(self):
        return iter(registry)

    def __len__(self):
        return len(registry)


BOX_REGISTRY = _RegistryView(
    lambda entry: (lambda: entry.definition, {entry.beeline.id: lambda: entry.beeline})
)
RUNNER_REGISTRY = _RegistryView(lambda entry: entry.runner)
METRIC_COMPUTERS = _RegistryView(lambda entry: entry.computers)
PLUGIN_CONTEXT_REGISTRY = _RegistryView(lambda entry: entry.plugin_context)

resolve_box_binding = registry.resolve_box_binding
register_box = registry.register
registered_box_ids = catalog.registered_box_ids
box_meta = catalog.box_meta
box_maturity = catalog.box_maturity
declared_beeline_components = catalog.declared_beeline_components
declared_beeline_ops = catalog.declared_beeline_ops
list_task_entries = catalog.list_task_entries
box_metrics_readings = catalog.box_metrics_readings
box_context = catalog.box_context


def box_manifest(box_id):
    """旧版看板只支持触发执行，独立接口不受该限制。"""
    manifest = catalog.box_manifest(box_id)
    for task in manifest.get("tasks", []):
        task["write_mode"] = "trigger_only"
    return manifest


def trigger_task_direct(*, service=None, **fields):
    return to_jsonable((service or create_runtime_service()).submit_direct(**fields))


def trigger_task_plan(*, service=None, **fields):
    return to_jsonable((service or create_runtime_service()).submit_task(**fields))
