"""将履约结果记录投影为企业资产视图。

资产实体尚未单独持久化。显式的 ``result_ext_json.asset`` 描述表示已登记
的资产投影。历史 artifact 结果在缺少描述时仍按文档产物展示，便于兼容已有
履约记录，但这类记录的 ``materialized`` 为 False，不能当作稳定资产身份。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# Asset categories exposed by the enterprise asset directory.  ``data`` is
# intentionally supported at the projection boundary so data-producing boxes
# can appear without another API change.
ASSET_TYPES = frozenset(("system", "document", "data"))


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def project_result_asset(
    *,
    result: Mapping[str, Any],
    content: Any,
    acceptance_status: str | None,
    order_status: str | None,
    source: Mapping[str, Any],
) -> dict[str, Any] | None:
    """把一条履约结果变成资产视图。

    ``artifact`` 没有显式资产描述时作为未物化的文档产物返回，保持老数据
    在企业资产界面的可见性。``external_change`` 必须声明 system 资产，避免
    从普通外部变更证据猜测系统资产实例。
    """
    ext = _mapping(result.get("result_ext_json"))
    descriptor = _mapping(ext.get("asset"))
    explicit_type = descriptor.get("asset_type") or descriptor.get("type")
    result_type = result.get("result_type")

    if explicit_type is not None:
        asset_type = str(explicit_type).strip().lower()
        if asset_type not in ASSET_TYPES:
            return None
        materialized = True
    elif result_type == "artifact":
        asset_type = "document"
        materialized = False
    else:
        return None

    name = (
        descriptor.get("asset_name")
        or descriptor.get("name")
        or ext.get("asset_name")
        or result.get("result_key")
        or "未命名资产"
    )
    asset_ref = descriptor.get("asset_ref") or descriptor.get("ref")
    url = descriptor.get("url") or descriptor.get("access_url") or descriptor.get("link")
    status = descriptor.get("asset_status") or descriptor.get("status")
    if status is None:
        status = "active" if acceptance_status == "accepted" else (order_status or "unknown")

    return {
        "asset_type": asset_type,
        "asset_ref": str(asset_ref) if asset_ref is not None else None,
        "url": str(url) if url is not None else None,
        "name": str(name),
        "status": str(status),
        "acceptance_status": acceptance_status,
        "relation": str(
            descriptor.get("asset_action")
            or descriptor.get("action")
            or "fulfillment_result"
        ),
        "materialized": materialized,
        "materialization_reason": (
            "explicit_asset_descriptor"
            if materialized
            else "artifact_result_without_asset_descriptor"
        ),
        "source": dict(source),
        "content": content,
        "result_type": result_type,
        "result_key": result.get("result_key"),
        "result_record_id": str(result["result_record_id"]),
        "created_at": result.get("created_at"),
        "updated_at": result.get("updated_at"),
        "artifact_view": ext.get("view"),
    }
