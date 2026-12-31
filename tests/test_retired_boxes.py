"""授权记录保留历史值，工作台只读当前可见的盒子。"""

from unittest.mock import MagicMock

import pytest

from access.accounts import manage
from access.identity import account_actor
from access.service import AccessService
from runtime.registry import BoxRegistry


def _actor(role):
    return account_actor({
        "role": role,
        "user_id": "tester",
        "organization_id": "demo",
        "boxes": ["retired_box", "sample_box"],
    })


@pytest.mark.parametrize("role", ["org_admin", "platform_admin"])
def test_empty_registry_hides_old_grants_but_keeps_system_directory(role, monkeypatch):
    monkeypatch.setenv("BEEOS_BOX_ORGANIZATIONS", "{}")
    monkeypatch.setenv(
        "BEEOS_SYSTEM_ASSETS",
        '[{"name":"业务系统","url":"https://example.test","organization_id":"demo"}]',
    )
    runtime = MagicMock()
    conn = runtime.database.transaction.return_value.__enter__.return_value
    conn.execute.return_value.fetchall.return_value = []
    api = AccessService(_actor(role), service=runtime, registry=BoxRegistry())

    assert api.reader.scope.boxes == frozenset()
    assert api.scope.organization == (None if role == "platform_admin" else "demo")
    assert [row["name"] for row in api.call("list_assets")["items"]] == ["业务系统"]
    assert "AND FALSE" in conn.execute.call_args.args[0]


@pytest.mark.parametrize("role", ["org_admin", "platform_admin"])
def test_read_scope_uses_registered_boxes_only(role, sample_package, monkeypatch):
    monkeypatch.setenv("BEEOS_BOX_ORGANIZATIONS", "{}")
    api = AccessService(_actor(role), registry=BoxRegistry([sample_package]))
    assert api.scope.boxes == {"sample_box"}


@pytest.mark.parametrize("enabled", [False, True])
def test_organization_list_filters_inactive_grants_without_rewriting_them(enabled, sample_package):
    registry = BoxRegistry([sample_package] if enabled else [])
    db = MagicMock()
    conn = db.transaction.return_value.__enter__.return_value
    row = {"organization_id": "demo", "boxes": ["retired_box", "sample_box"]}
    conn.execute.return_value.fetchall.return_value = [row]

    result = manage(db, _actor("platform_admin"), "list_organizations", "", {}, registry)
    visible = ["sample_box"] if enabled else []
    assert result["available_boxes"] == visible
    assert result["organizations"] == [{"organization_id": "demo", "boxes": visible}]
    assert row["boxes"] == ["retired_box", "sample_box"]
    conn.execute.assert_called_once()
