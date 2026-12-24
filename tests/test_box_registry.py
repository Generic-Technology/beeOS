"""运行时可在没有控制台、数据库连接和全局注册表修改的情况下装配。"""

import subprocess
import sys
from types import SimpleNamespace

import pytest

from bootstrap import build_registry, create_runtime_service, registry
from boxes import project_archive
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
assert catalog.registered_box_ids()
assert catalog.catalog_inspections()
assert not {"kanban", "workshop", "access"}.intersection(sys.modules)
""",
        ],
        check=True,
    )


def test_subset_cannot_expand_permission_or_fall_back_to_default():
    bid = project_archive.BOX.definition.id
    task = project_archive.BOX.contract.task[0].type
    allowed = registry.subset({bid, "missing_box"})
    assert set(allowed) == {bid}
    assert allowed[bid] is registry[bid]
    with pytest.raises(TypeError):
        allowed.register(project_archive)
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


def test_registry_injection_shares_runner_and_frozen_computers():
    box = project_archive.BOX
    supplied = dict(project_archive.COMPUTERS)
    isolated = BoxRegistry([SimpleNamespace(BOX=box, COMPUTERS=supplied)])
    supplied.clear()
    entry = isolated[box.definition.id]
    assert entry.computers == project_archive.COMPUTERS
    with pytest.raises(TypeError):
        entry.computers["unknown"] = None
    service = create_runtime_service(database=object(), registry=isolated)
    bound = service.resolver(box.definition.id, box.definition.task[0].type)
    assert bound.runner is entry.runner
    assert bound.runner is not registry[box.definition.id].runner
    assert bound.plugin_context is box.plugin_context
    assert not build_registry([])


def test_metrics_select_only_latest_records_and_preserve_chronology():
    rows = [{"created_at": f"2026-01-{day:02}"} for day in range(1, WINDOW + 3)]
    assert recent_records(rows[::-1]) == rows[2:]
    assert recent_records(rows, window=2) == rows[-2:]
    assert recent_records([]) == []
