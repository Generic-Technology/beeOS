"""tests/test_subject_ref.py - 履约记录要能说清「这次是关于谁的」

归档要按「工作单元」分组变化。前提是履约记录里**有一个可索引的字段**
指向它处理的业务对象。

这组守卫盯四件事：
1. 声明了就不能是空话——字段必须在 schema 里，且投料里必须真的给
2. 值的形状必须是 id 字符串，不是整份对象
3. 抽出来的必须真的落进记录、能查得到
4. 归档门槛：只有 accepted 的才配进档案

旧 WMS 盒子已删：这些机制用例用 `tests/fixtures/sample_box` 的定义
在测试里复制出「声明了 subject_ref」的合成盒子来驱动。
"""

from __future__ import annotations

import pytest

from core.models import FieldDef, SchemaDef
from kanban.trigger import BOX_REGISTRY, TriggerError, trigger_task
from runtime.store import TaskRunStore
from tests.fixtures.sample_box import get_definition as get_sample_definition
from tests.fixtures.sample_box import get_beeline as get_sample_beeline
from tests.fixtures.sample_box.runner import RUNNER as SAMPLE_RUNNER


# ============================================================
# 合成盒子：在夹具盒定义上复制一份，加上 subject_ref 声明
# ============================================================


def _make_definition(
    *,
    with_package: bool = False,
    lax_package: bool = False,
    subject_ref_field: str | None = None,
    subject_ref_subfield: str | None = None,
    subject_kind: str | None = None,
):
    """基于夹具盒定义造一只「声明了 subject_ref」的合成盒子"""
    base = get_sample_definition()
    req = base.get_schema("schema_sample_request")
    fields = list(req.fields)
    schemas = list(base.schemas)
    if with_package:
        if lax_package:
            pkg_field = FieldDef(
                name="package_ref", type="object", required=True,
                properties=[FieldDef(name="package_id", type="string")],
            )
        else:
            schemas.append(SchemaDef(
                id="schema_package",
                fields=[
                    FieldDef(name="package_id", type="string"),
                    FieldDef(name="set_id", type="string"),
                ],
            ))
            pkg_field = FieldDef(name="package_ref", type="ref:schema_package")
        fields.append(pkg_field)
    new_req = req.model_copy(update={"fields": fields})
    schemas = [new_req if s.id == req.id else s for s in schemas]
    task = base.task[0].model_copy(update={
        "subject_ref_field": subject_ref_field,
        "subject_ref_subfield": subject_ref_subfield,
        "subject_kind": subject_kind,
    })
    return base.model_copy(update={"schemas": schemas, "task": [task]})


@pytest.fixture
def register_box(monkeypatch):
    """把一只合成盒子临时登记进注册表（投料 / 执行 / 插件上下文）"""
    from core.plugins import freeze_plugin_context
    from kanban import trigger as trigger_mod
    import runtime.queen  # noqa: F401  # 登记插件实现

    def _register(box_id: str, definition):
        monkeypatch.setitem(
            trigger_mod.BOX_REGISTRY, box_id,
            (lambda: definition, {"beeline_sample_v1": get_sample_beeline}),
        )
        monkeypatch.setitem(trigger_mod.RUNNER_REGISTRY, box_id, SAMPLE_RUNNER)
        monkeypatch.setitem(
            trigger_mod.PLUGIN_CONTEXT_REGISTRY, box_id, freeze_plugin_context()
        )
        return box_id

    return _register


def _sample_payload(**over) -> dict:
    base = {"sample_id": "s_001", "kind": "generic"}
    base.update(over)
    return base


class TestTheDeclarationIsReal:
    """声明了就不能是空话"""

    def test_the_declared_field_exists_in_the_task_schema(self):
        """声明的字段必须在 task_schema 里，否则 trigger 每次都拒"""
        for bid, (loader, _) in BOX_REGISTRY.items():
            definition = loader()
            for task in definition.task:
                if not task.subject_ref_field:
                    continue
                schema = definition.get_schema(task.task_schema)
                assert schema is not None, f"{bid}: task_schema 不存在"
                names = {f.name for f in schema.fields}
                assert task.subject_ref_field in names, (
                    f"{bid}/{task.type}: subject_ref_field="
                    f"{task.subject_ref_field!r} 不在 task_schema "
                    f"{task.task_schema!r} 的字段里（{sorted(names)}）"
                )

    def test_a_box_that_declares_it_must_have_a_value_in_the_payload(self, register_box):
        """声明了就必须真的给——缺了要拒绝，不许静默降级成空"""
        definition = _make_definition(
            subject_ref_field="sample_id", subject_kind="requirement",
        )
        box_id = register_box("direct_box", definition)
        payload = _sample_payload(sample_id="")  # 空串 = 没给
        with pytest.raises(TriggerError) as exc:
            trigger_task(
                box_id, definition.task[0].type, payload,
                TaskRunStore("/tmp/_sr.jsonl"),
            )
        assert "sample_id" in str(exc.value), (
            f"报错没点名缺的是哪个字段：{exc.value}"
        )

    def test_the_value_must_be_an_id_string_not_a_whole_object(self, register_box):
        """值必须是 id 字符串——传整份对象要被拒"""
        definition = _make_definition(
            subject_ref_field="sample_id", subject_kind="requirement",
        )
        box_id = register_box("direct_box", definition)
        payload = _sample_payload(sample_id={"id": "x", "whole": "object"})
        store = TaskRunStore("/tmp/_sr_obj.jsonl")
        before = len(store.list_recent(limit=1000))
        try:
            trigger_task(box_id, definition.task[0].type, payload, store)
        except (TriggerError, ValueError):
            pass
        else:
            raise AssertionError("传了整份对象居然被放行了")
        after = store.list_recent(limit=1000)
        assert len(after) == before, "被拒的投料不该产生记录"
        for r in after:
            if r.get("subject_ref") is not None:
                assert isinstance(r["subject_ref"], str), (
                    "记录里的 subject_ref 不是字符串——归档就没法按它分组了"
                )

    def test_a_box_that_does_not_declare_it_gets_no_subject_ref(self, register_box):
        """没声明的盒子，subject_ref 就是 None——不猜"""
        definition = _make_definition()  # 不声明 subject_ref
        box_id = register_box("plain_box", definition)
        store = TaskRunStore("/tmp/_sr_none.jsonl")
        result = trigger_task(
            box_id, definition.task[0].type, _sample_payload(sample_id="s_1"), store,
        )
        run = store.get_run(result["task_run_id"])
        assert run["subject_ref"] is None, (
            f"没声明 subject_ref_field 的盒子被猜出了业务对象："
            f"{run['subject_ref']!r}"
        )


class TestTheRefIsRecordedAndFindable:
    """抽出来的必须真的落进记录、能查得到"""

    def test_the_model_level_type_is_what_actually_holds_the_line(self):
        """`subject_ref` 在模型层就声明成 `Optional[str]`——那是真正的防线"""
        import typing

        from runtime.models import TaskRunIdentity

        ann = TaskRunIdentity.model_fields["subject_ref"].annotation
        assert ann == typing.Optional[str], (
            f"TaskRunIdentity.subject_ref 的注解是 {ann}，"
            f"应该是 Optional[str]——放宽它，整份对象就能进记录了"
        )

    def test_the_ref_lands_in_the_record(self, register_box, tmp_path):
        store = TaskRunStore(tmp_path / "runs.jsonl")
        definition = _make_definition(
            subject_ref_field="sample_id", subject_kind="requirement",
        )
        box_id = register_box("direct_box", definition)
        result = trigger_task(
            box_id, definition.task[0].type,
            _sample_payload(sample_id="REQ-2026-003"), store,
        )
        run = store.get_run(result["task_run_id"])
        assert run["subject_ref"] == "REQ-2026-003", (
            f"记录里的 subject_ref 是 {run['subject_ref']!r}"
        )

    def test_one_work_unit_pulls_up_all_its_runs(self, register_box, tmp_path):
        """一个工作单元串起的那几次履约，要能被一次查出来"""
        store = TaskRunStore(tmp_path / "runs.jsonl")
        definition = _make_definition(
            subject_ref_field="sample_id", subject_kind="requirement",
        )
        box_id = register_box("direct_box", definition)
        for _ in range(3):
            trigger_task(
                box_id, definition.task[0].type,
                _sample_payload(sample_id="REQ-2026-003"), store,
            )
        trigger_task(
            box_id, definition.task[0].type,
            _sample_payload(sample_id="REQ-2026-999"), store,
        )

        mine = store.list_by_subject("REQ-2026-003")
        assert len(mine) == 3, f"同单元的履约只查到 {len(mine)} 条"
        assert all(r["subject_ref"] == "REQ-2026-003" for r in mine)
        # 别人的单元不串进来
        assert len(store.list_by_subject("REQ-2026-999")) == 1
        assert store.list_by_subject("REQ-不存在") == []

    def test_accepted_only_gates_what_may_enter_the_archive(
        self, register_box, tmp_path
    ):
        """归档门槛：accepted_only 只收验过的"""
        store = TaskRunStore(tmp_path / "runs.jsonl")
        definition = _make_definition(
            subject_ref_field="sample_id", subject_kind="requirement",
        )
        box_id = register_box("direct_box", definition)
        trigger_task(
            box_id, definition.task[0].type,
            _sample_payload(sample_id="REQ-X"), store,
        )

        everything = store.list_by_subject("REQ-X")
        gated = store.list_by_subject("REQ-X", accepted_only=True)
        assert everything, "连不带过滤的都查不到——subject_ref 索引本身坏了"
        assert set(r["task_run_id"] for r in gated) <= set(
            r["task_run_id"] for r in everything
        ), "加了过滤反而多出了记录"
        assert all(r["acceptance_status"] == "accepted" for r in gated), (
            f"过滤后混进了没验过的：{[r['acceptance_status'] for r in gated]}"
        )


# ============================================================
# 标识藏在对象里（subject_ref_subfield）
# ============================================================


class TestTheRefCanLiveInsideAnObject:
    """`ref:` 字段装的是整份对象，标识在对象的某个键上"""

    @pytest.fixture
    def lax_box(self, register_box):
        """一只「契约很松」的盒子：package_ref 只声明 package_id，不声明 set_id

        这样「对象里缺 set_id」只会被 trigger 的 subfield 检查拦下——
        结构契约闸不知道 subfield 的存在。
        """
        definition = _make_definition(
            with_package=True, lax_package=True,
            subject_ref_field="package_ref",
            subject_ref_subfield="set_id",
            subject_kind="requirement",
        )
        box_id = register_box("lax_box", definition)
        return box_id, definition

    def test_the_subfield_must_exist_in_the_object(self, lax_box):
        """对象里没这个键 → 拒绝，不静默降级成空"""
        box_id, definition = lax_box
        schema = definition.get_schema(definition.task[0].task_schema)
        payload = _minimal_payload(schema, definition.schemas)
        payload["package_ref"] = {"package_id": "p1"}  # 缺 set_id
        with pytest.raises(TriggerError) as exc:
            trigger_task(
                box_id, definition.task[0].type,
                payload, TaskRunStore("/tmp/_sr_sub.jsonl"),
            )
        assert "set_id" in str(exc.value), (
            f"报错没点名缺的是哪个键：{exc.value}"
        )

    def test_the_subfield_value_must_be_a_string(self, lax_box):
        """子字段的值必须是 id 字符串——不是又一份对象"""
        box_id, definition = lax_box
        schema = definition.get_schema(definition.task[0].task_schema)
        payload = _minimal_payload(schema, definition.schemas)
        payload["package_ref"] = {
            "package_id": "p1",
            "set_id": {"nested": "object"},
        }
        with pytest.raises(TriggerError) as exc:
            trigger_task(
                box_id, definition.task[0].type,
                payload, TaskRunStore("/tmp/_sr_sub3.jsonl"),
            )
        assert "set_id" in str(exc.value) or "id string" in str(exc.value)

    def test_a_declared_subfield_requires_an_object(self, register_box):
        """声明了 subfield，值却不是对象 → 拒绝"""
        definition = _make_definition(
            with_package=True,
            subject_ref_field="package_ref",
            subject_ref_subfield="set_id",
            subject_kind="requirement",
        )
        box_id = register_box("strict_box", definition)
        schema = definition.get_schema(definition.task[0].task_schema)
        payload = _minimal_payload(schema, definition.schemas)
        payload["package_ref"] = "REQ-2026-003"  # 是 id，不是对象
        with pytest.raises(TriggerError) as exc:
            trigger_task(
                box_id, definition.task[0].type,
                payload, TaskRunStore("/tmp/_sr_sub2.jsonl"),
            )
        assert "package_ref" in str(exc.value), (
            f"报错没点名是哪个字段的形状不对：{exc.value}"
        )

    def test_the_id_is_taken_from_the_object(self, register_box, tmp_path):
        """真的取到了——取到的是对象里那个 id，不是整个对象"""
        store = TaskRunStore(tmp_path / "runs.jsonl")
        definition = _make_definition(
            with_package=True,
            subject_ref_field="package_ref",
            subject_ref_subfield="set_id",
            subject_kind="requirement",
        )
        box_id = register_box("strict_box", definition)
        schema = definition.get_schema(definition.task[0].task_schema)
        payload = _minimal_payload(schema, definition.schemas)
        payload["package_ref"] = {
            "package_id": "p1",
            "set_id": "REQ-2026-007",
        }
        result = trigger_task(box_id, definition.task[0].type, payload, store)
        run = store.get_run(result["task_run_id"])
        assert run["subject_ref"] == "REQ-2026-007", (
            f"取到的标识是 {run['subject_ref']!r}，应该是对象里的 set_id"
        )


# ============================================================
# 业务对象的种类（subject_kind）
# ============================================================


class TestTheKindIsDeclared:
    """「它关于哪一类业务对象」要显式声明，不许运行时猜"""

    def test_declaring_the_field_without_the_kind_is_rejected(self, register_box):
        """声明了 subject_ref_field 却没声明 subject_kind → 拒绝这次履约"""
        definition = _make_definition(
            subject_ref_field="sample_id", subject_kind=None,
        )
        box_id = register_box("no_kind_box", definition)
        with pytest.raises(TriggerError) as exc:
            trigger_task(
                box_id, definition.task[0].type,
                _sample_payload(sample_id="REQ-1"),
                TaskRunStore("/tmp/_sr_kind.jsonl"),
            )
        assert "subject_kind" in str(exc.value)

    def test_the_kind_lands_in_the_record(self, register_box, tmp_path):
        store = TaskRunStore(tmp_path / "runs.jsonl")
        definition = _make_definition(
            subject_ref_field="sample_id", subject_kind="requirement",
        )
        box_id = register_box("direct_box", definition)
        result = trigger_task(
            box_id, definition.task[0].type,
            _sample_payload(sample_id="REQ-1"), store,
        )
        run = store.get_run(result["task_run_id"])
        assert run["subject_kind"] == "requirement", (
            f"记录里的 subject_kind 是 {run['subject_kind']!r}"
        )

    def test_same_ref_different_kinds_can_be_told_apart(self, register_box, tmp_path):
        """不同种类的业务对象即使 id 撞号也要能分开"""
        store = TaskRunStore(tmp_path / "runs.jsonl")
        req_def = _make_definition(
            subject_ref_field="sample_id", subject_kind="requirement",
        )
        ops_def = _make_definition(
            subject_ref_field="sample_id", subject_kind="ops_event",
        )
        req_box = register_box("req_box", req_def)
        ops_box = register_box("ops_box", ops_def)
        trigger_task(
            req_box, req_def.task[0].type,
            _sample_payload(sample_id="OPS-1"), store,
        )
        trigger_task(
            ops_box, ops_def.task[0].type,
            _sample_payload(sample_id="OPS-1"), store,
        )
        assert len(store.list_by_subject("OPS-1")) == 2
        assert len(store.list_by_subject("OPS-1", subject_kind="requirement")) == 1
        assert len(store.list_by_subject("OPS-1", subject_kind="ops_event")) == 1


# ============================================================
# 辅助
# ============================================================


def _minimal_payload(schema, schemas=None) -> dict:
    """按 schema 造一份最小合法投料（required 字段都给标量占位）"""
    payload: dict = {}
    for f in schema.fields:
        if not f.required:
            continue
        if f.type.startswith("ref:"):
            target = _resolve_schema(f.type[len("ref:"):], schemas)
            payload[f.name] = _minimal_payload(target, schemas) if target else {}
        elif f.type == "array":
            payload[f.name] = []
        elif f.type == "object":
            payload[f.name] = {}
        elif f.type == "boolean":
            payload[f.name] = False
        elif f.type == "integer":
            payload[f.name] = 0
        elif f.type == "number":
            payload[f.name] = 0
        else:
            payload[f.name] = "x"
    return payload


def _resolve_schema(schema_id: str, schemas) -> object | None:
    """按 id 找 schema（schemas 是 list 或 dict 都行）"""
    if isinstance(schemas, dict):
        found = schemas.get(schema_id)
        return found if found is not None else None
    for s in schemas or []:
        if getattr(s, "id", None) == schema_id:
            return s
    return None
