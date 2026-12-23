"""扫描遗留的执行中履约单，互斥接管并从成功的步骤继续。"""

from __future__ import annotations

from typing import Any

from runtime.fulfillment.lifecycle import execute_locked
from runtime.persistence.database import OrderLock
from runtime.support.resources import RuntimeResources


def recover_running_orders(
    resources: RuntimeResources, limit: int = 20
) -> list[dict[str, Any]]:
    """扫描 running 履约单并尝试接管

    - 获取不到该单的 advisory lock → 说明仍有执行者在推进，跳过；
    - 获取成功 → 说明原执行连接已断开；从已成功输出继续执行；
    - 单个失败不影响其他单，结果里逐条带回 status / error。
    """
    orders = resources.repository.list_orders_by_status("running", limit=limit)
    results: list[dict[str, Any]] = []
    for order in orders:
        order_id = str(order["order_id"])
        lock = OrderLock.acquire(resources.database, order_id)
        if lock is None:
            results.append({"order_id": order_id, "status": "locked"})
            continue
        try:
            state = execute_locked(resources, order_id)
            results.append(
                {
                    "order_id": order_id,
                    "status": "recovered",
                    "order_status": state["order"]["order_status"],
                }
            )
        except Exception as exc:  # 单张失败不吞掉其他单
            results.append(
                {
                    "order_id": order_id,
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
        finally:
            lock.release()
    return results
