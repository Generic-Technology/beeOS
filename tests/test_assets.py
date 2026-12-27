from runtime.assets.projection import project_result_asset


def _result(result_type="artifact", ext=None):
    return {
        "result_record_id": "00000000-0000-0000-0000-000000000001",
        "result_type": result_type,
        "result_key": "project_archive_result",
        "result_ext_json": ext or {},
    }


def test_artifact_without_descriptor_remains_document_fulfillment_view():
    asset = project_result_asset(
        result=_result(),
        content={"recorded": True},
        acceptance_status="accepted",
        order_status="completed",
        source={"order_id": "order-1"},
    )
    assert asset["asset_type"] == "document"
    assert asset["asset_ref"] is None
    assert asset["materialized"] is False
    assert asset["status"] == "active"


def test_explicit_asset_descriptor_sets_stable_identity():
    asset = project_result_asset(
        result=_result(
            ext={
                "asset": {
                    "asset_type": "system",
                    "asset_ref": "wanxin:intranet",
                    "asset_name": "万鑫内网",
                    "asset_action": "updated",
                    "asset_status": "active",
                }
            }
        ),
        content={"ok": True},
        acceptance_status="accepted",
        order_status="completed",
        source={"order_id": "order-1"},
    )
    assert asset["asset_type"] == "system"
    assert asset["asset_ref"] == "wanxin:intranet"
    assert asset["name"] == "万鑫内网"
    assert asset["relation"] == "updated"
    assert asset["materialized"] is True


def test_external_change_without_descriptor_is_not_inferred_as_system_asset():
    assert project_result_asset(
        result=_result("external_change"),
        content={"changed": True},
        acceptance_status="accepted",
        order_status="completed",
        source={"order_id": "order-1"},
    ) is None
