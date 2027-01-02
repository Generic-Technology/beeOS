"""每个请求使用独立身份。调用 Runtime 之前统一检查动作和整张任务图的可见性。"""

from functools import cached_property
from typing import Any

from delivery import plan as delivery_plan
from delivery import workspace
from runtime.catalog import BoxCatalog
from runtime.metrics import WINDOW
from runtime.persistence.read_model import RuntimeReadModel
from runtime.persistence.visibility import TaskScope
from runtime.reporting import task_summary
from runtime.service import to_jsonable
from runtime.support.box_health import inspect_box

from . import models
from .contract import ENDPOINTS, AccessError, PackageDownload, not_found
from .identity import Principal


def public_state(state: dict) -> dict:
    """内部请求摘要和归属信息不属于返回给调用者的任务内容。"""
    data = to_jsonable(state)
    if "task" in data:
        data["task"].pop("task_ext_json", None)
        data["task"].pop("idempotency_key", None)
    return data


class AccessService:
    def __init__(self, actor: Principal, *, service=None, registry=None):
        if registry is None:
            from bootstrap import registry
        self.actor = actor
        self._service = service
        self.registry = registry
        self.catalog = BoxCatalog(
            registry if actor.boxes is None else registry.subset(actor.boxes)
        )
        self.scope = TaskScope(
            # 历史授权可能包含已下线盒子，读取范围也应与当前可见目录一致。
            boxes=frozenset(self.catalog.registered_box_ids()),
            request_scope=None if actor.all_tasks else actor.owner,
            organization=None if actor.role == "platform_admin" else actor.organization,
            legacy=actor.role == "legacy",
            historical=actor.historical,
        )

    @cached_property
    def runtime(self):
        if self._service is not None:
            return self._service
        from bootstrap import create_runtime_service

        return create_runtime_service(registry=self.registry)

    @cached_property
    def reader(self):
        return RuntimeReadModel(
            self.runtime.database,
            getattr(self.runtime, "artifact_store", None),
            scope=self.scope,
        )

    def _actions(self, row):
        row["allowed_actions"] = [
            a for a in row.get("allowed_actions", []) if self.actor.permits(a)
        ]
        return row

    def view(self, build, **options):
        """由应用提供投影函数，所有查询使用同一权限范围。"""
        self.actor.require("get_task")
        self.actor.require("list_boxes")
        result = build(self.reader, catalog=self.catalog, **options)
        result["allowed_actions"] = [a for a in ENDPOINTS if self.actor.permits(a)]
        for key in ("recent", "exceptions"):
            for row in result.get(key, []):
                self._actions(row)
        return result

    def _task(self, action, data, key, legacy):
        execute = data.pop("execute", True)
        if not isinstance(execute, bool):
            raise AccessError(400, "invalid_request", "execute 必须是布尔值")
        plan = "items" in data
        model = models.TaskPlan if plan else models.DirectTask
        request = model.model_validate(data)
        targets = (
            {item.box_id.strip() for item in request.items}
            if plan
            else {request.box_id.strip()}
        )
        spec = None
        if targets & delivery_plan.BOX_IDS:
            # 工作区、前置步骤、执行版本和交接数据只能由服务端确定。
            if (
                plan
                or request.box_id != "requirement_box"
                or request.box_task != "plan_system"
                or request.model_fields_set
                - set(models.Task.model_fields)
                - {"box_id", "box_task", "payload"}
            ):
                raise AccessError(
                    400, "invalid_target", "请通过需求规划入口提交系统交付任务"
                )
            spec = delivery_plan.Request.model_validate(request.payload)
            tenant = workspace.tenant_id(self.actor.owner)
            request = models.TaskPlan(
                **request.model_dump(include=set(models.Task.model_fields)),
                items=spec.items(tenant),
            )
            plan = True
        for item in request.items if plan else [request]:
            if item.box_id.strip() not in self.catalog.registry:
                raise AccessError(400, "invalid_target", "任务目标不可用")
        changes = None
        if spec is not None:
            try:
                changes = spec.preflight(tenant, preview=action == "check_intake")
            except ValueError as error:
                raise AccessError(400, "invalid_request", str(error)) from None
        fields = request.model_dump()
        fields["biz_source"] = self.actor.source
        if action == "check_intake":
            plan = self.runtime.check_intake(**fields)
            if changes is not None:
                plan["changes"] = changes
            return plan
        if execute:
            self.actor.require("execute_order")
        if self.actor.role != "legacy":
            fields.update(
                organization_id=self.actor.organization,
                creator_type="user"
                if self.actor.source == "human"
                else self.actor.source,
                creator_id=self.actor.subject,
            )
        submit = self.runtime.submit_task if plan else self.runtime.submit_direct
        state = public_state(
            submit(
                **fields,
                execute=execute,
                request_scope=self.actor.owner,
                idempotency_key=key,
            )
        )
        orders = (
            state.get("orders")
            if plan
            else ([state["order"]] if state.get("order") else [])
        )
        if legacy and self.actor.permits("get_task"):
            return state
        return {
            "created": state["created"],
            "task_id": state["task"]["task_id"],
            "task_status": state["task"]["task_status"],
            "items": [
                {k: item[k] for k in ("task_item_id", "item_key", "item_status")}
                for item in (state["items"] if plan else [state["item"]])
            ],
            "orders": [
                {k: order[k] for k in ("order_id", "task_item_id", "order_status")}
                for order in orders
            ],
        }

    def _boxes(self, action, key, query):
        if action == "list_boxes":
            return {
                "boxes": [
                    self.catalog.box_manifest(b)
                    for b in sorted(self.catalog.registered_box_ids())
                ]
            }
        if action == "catalog_health":
            return self.catalog.catalog_health().to_dict()
        if key not in self.catalog.registry:
            raise not_found()
        if action == "box_health":
            return inspect_box(self.catalog.box_inspection(key)).to_dict()
        if action == "box_metrics":
            rows = self.reader.list_order_records(box_id=key, limit=WINDOW)
            return {
                "box_id": key,
                "metrics": self.catalog.box_metrics_readings(key, rows),
            }
        manifest = self.catalog.box_manifest(key)
        if action == "box_manifest":
            return manifest
        try:
            limit = min(200, max(1, int(query.get("limit", 20))))
        except ValueError:
            limit = 20
        rows = self.reader.list_artifacts(
            key, limit, accepted_only=query.get("accepted_only") == "1"
        )
        return {
            "box_id": key,
            "result_schema": manifest["produces"]["schema"],
            "fields": manifest["produces"]["fields"],
            "count": len(rows),
            "artifacts": [
                {
                    k: r[k]
                    for k in (
                        "order_id",
                        "created_at",
                        "status",
                        "acceptance_status",
                        "rejection_class",
                        "artifact_truncated",
                        "artifact",
                    )
                }
                for r in rows
            ],
        }

    def call(
        self,
        action: str,
        *,
        key: str = "",
        body: dict[str, Any] | None = None,
        query=None,
        idempotency_key=None,
        legacy=False,
    ):
        if action not in ENDPOINTS:
            raise not_found()
        self.actor.require(action)
        data = dict(body or {})
        if legacy:
            for name in ("biz_source", "decided_by", "cancelled_by", "confirmed_by"):
                data.pop(name, None)
        if action in ("check_intake", "submit_task"):
            return self._task(action, data, idempotency_key, legacy)
        path = ENDPOINTS[action].path
        if path.startswith("/boxes"):
            return self._boxes(action, key, query or {})

        if action == "list_assets":
            query = query or {}
            try:
                limit = min(200, max(1, int(query.get("limit", 50))))
            except (TypeError, ValueError):
                limit = 50
            assets = self.reader.list_assets(
                asset_type=query.get("type") or query.get("asset_type"),
                task_id=query.get("task_id"),
                task_item_id=query.get("task_item_id"),
                box_id=query.get("box_id"),
                order_id=query.get("order_id"),
                status=query.get("status"),
                limit=limit,
                include_pending=query.get("include_pending") == "1",
            )
            return {"items": assets, "next_cursor": None}

        if action in {"get_order_report", "get_order_package"}:
            report = self.reader.get_order_record(key)
            if report is None:
                raise not_found()
            artifact = report.get("artifact")
            can_download = (
                report.get("status") == "completed"
                and report.get("acceptance_status") == "accepted"
                and report.get("box_id") == "inspection_box"
                and isinstance(artifact, dict)
                and artifact.get("ok") is True
                and artifact.get("stage") == "inspection"
                and artifact.get("tenant") == workspace.tenant_id(self.actor.owner)
            )
            if action == "get_order_report":
                if report.get("box_id") == "inspection_box":
                    report["can_download_package"] = can_download
                return self._actions(report)
            if not can_download:
                raise not_found()
            # 即使有权查看全组织的履约单，也只能下载本人通过巡检的工程。
            try:
                content = workspace.package_bytes(artifact, self.actor.owner)
            except (OSError, ValueError, KeyError, TypeError):
                raise not_found() from None
            filename = f"{artifact['project_id']}.zip"
            if (query or {}).get("download") == "1":
                return PackageDownload(filename, content)
            return {
                "filename": filename,
                "archive_sha256": artifact["archive_sha256"],
                "size": len(content),
            }
        resource = {"tasks": "task", "orders": "order", "items": "item"}[
            path.split("/")[1]
        ]
        if not self.scope.contains(self.runtime.database, resource, key):
            raise not_found()
        runtime = self.runtime
        actor = self.actor.subject
        if action == "submit_decision":
            result = runtime.decide_order(
                key,
                decided_by=actor,
                **models.Decision.model_validate(data).model_dump(),
            )
        elif action == "confirm_order_version":
            result = runtime.confirm_order_version(
                key, confirmed_by=actor, **models.Note.model_validate(data).model_dump()
            )
        elif action == "cancel_task":
            result = runtime.cancel_task(
                key,
                cancelled_by=actor,
                **models.Cancellation.model_validate(data).model_dump(),
            )
        elif action == "open_refill_order":
            result = runtime.open_refill_order(
                key, **models.Refill.model_validate(data).model_dump()
            )
        else:
            models.Request.model_validate(data)
            method = {
                "get_task": runtime.get_task_detail,
                "get_order": runtime.get_state,
                "execute_order": runtime.execute_order,
                "advance_task": runtime.advance_task,
            }[action]
            result = method(key)
        if not self.actor.permits("get_task"):
            return {"ok": True}
        state = public_state(result)
        if action == "get_task" and not legacy:
            state["summary"] = task_summary(
                state["task"], state["items"], state["orders"]
            )
        return state
