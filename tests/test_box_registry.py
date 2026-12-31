"""运行时可在没有控制台、数据库连接和全局注册表修改的情况下装配。"""

import subprocess
import sys
from types import SimpleNamespace

import pytest

from bootstrap import build_registry, create_runtime_service, registry
from runtime.catalog import BoxCatalog
from runtime.metrics import WINDOW, recent_records
from runtime.persistence.errors import BoxResolutionError
from runtime.registry import BoxRegistry


def test_bootstrap_loads_business_packages_only_at_assembly():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from runtime.registry import BoxRegistry
from runtime.catalog import BoxCatalog
assert "boxes" not in sys.modules
from bootstrap import catalog
from boxes.enabled import ENABLED_BOXES
ids = catalog.registered_box_ids()
assert len(ids) == len(ENABLED_BOXES)
assert ids == {inspection.box_id for inspection in catalog.catalog_inspections()}
assert all(f"boxes.{name}" in sys.modules for name in ENABLED_BOXES)
assert not {"kanban", "workshop", "access"}.intersection(sys.modules)
""",
        ],
        check=True,
    )


def test_subset_cannot_expand_permission_or_fall_back_to_default(
    sample_package, sample_box_registered
):
    bid = sample_box_registered
    task = sample_package.BOX.contract.task[0].type
    allowed = registry.subset({bid, "missing_box"})
    assert set(allowed) == {bid}
    assert allowed[bid] is registry[bid]
    with pytest.raises(TypeError):
        allowed.register(sample_package)
    denied = allowed.subset([]).subset([bid])
    catalog = BoxCatalog(denied)
    assert catalog.registered_box_ids() == set()
    assert catalog.catalog_inspections() == []
    assert catalog.box_manifest(bid) == {}
    assert catalog.box_metrics_readings(bid, []) == []
    assert catalog.box_context(bid) == {}
    service = create_runtime_service(database=object(), registry=denied)
    with pytest.raises(BoxResolutionError, match="unknown box_id"):
        service.resolver(bid, task)


def test_registry_injection_shares_runner_and_frozen_computers(
    sample_package, sample_box_registered
):
    box = sample_package.BOX
    supplied = dict(sample_package.COMPUTERS)
    isolated = BoxRegistry([SimpleNamespace(BOX=box, COMPUTERS=supplied)])
    supplied.clear()
    entry = isolated[box.definition.id]
    assert entry.computers == sample_package.COMPUTERS
    with pytest.raises(TypeError):
        entry.computers["unknown"] = None
    service = create_runtime_service(database=object(), registry=isolated)
    bound = service.resolver(box.definition.id, box.definition.task[0].type)
    assert bound.runner is entry.runner
    assert bound.runner is not registry[sample_box_registered].runner
    assert bound.plugin_context is box.plugin_context
    assert not build_registry([])


def test_metrics_select_only_latest_records_and_preserve_chronology():
    rows = [{"created_at": f"2026-01-{day:02}"} for day in range(1, WINDOW + 3)]
    assert recent_records(rows[::-1]) == rows[2:]
    assert recent_records(rows, window=2) == rows[-2:]
    assert recent_records([]) == []
