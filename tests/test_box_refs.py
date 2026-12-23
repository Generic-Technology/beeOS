"""tests/test_box_refs.py - ref: 引用要真的指向本盒的 schema，且形状真的被校验

**背景**：`docs/beebox-design.md` §2.5 要求
「schema 内 `ref:` 引用必须指向本 definition schemas 块内真实存在的 schema id」。

悬空的后果**不是报错，是没人校验**：那个 id 在本盒里根本不存在，
于是「上游产出该长什么样」从来没被定义过，投料里塞什么都行，产出照样往下游走。

这组守卫盯四件事：
1. 每处 `ref:` 都能在本盒 schemas 里解析到
2. `ref:` 字段真的被深校验——形状不对要报错，不是放行
3. ref 解析不到就报错（不留「校验不了就当过了」的口子）
4. 盒间接力通道按**目标盒自己声明的形状**校验上游产出

旧 WMS 盒子已删：机制用例改用测试里自建的 schema（不依赖任何业务盒子）。
"""

from __future__ import annotations

from typing import Iterator

import pytest

from core.models import FieldDef, SchemaDef
from kanban.trigger import BOX_REGISTRY
from runtime.support.validation import validate_payload
from runtime.task.handoff import HandoffError, assemble_handoff


# ============================================================
# 辅助
# ============================================================


def _iter_fields(fields) -> Iterator[FieldDef]:
    """递归遍历 schema 里所有字段（含 object 的 properties 和 array 的 items）"""
    for f in fields or []:
        yield f
        yield from _iter_fields(f.properties)
        if f.items is not None:
            yield from _iter_fields([f.items])


def _ref_ids(schema: SchemaDef) -> list[tuple[str, str]]:
    """schema 里所有 (字段路径, ref 目标 id)"""
    out = []
    for f in _iter_fields(schema.fields):
        if f.type.startswith("ref:"):
            out.append((f.name, f.type[len("ref:"):]))
    return out


def _package_schema() -> SchemaDef:
    return SchemaDef(
        id="schema_package",
        fields=[
            FieldDef(name="package_id", type="string"),
            FieldDef(name="set_id", type="string"),
        ],
    )


def _owner_schema() -> SchemaDef:
    return SchemaDef(
        id="schema_owner",
        fields=[
            FieldDef(name="plain", type="string"),
            FieldDef(name="package_ref", type="ref:schema_package"),
        ],
    )


def _handoff_schemas() -> tuple[SchemaDef, list[SchemaDef]]:
    """一个「接收 ref: 投料」的盒子自建 schema 集合"""
    entry = _owner_schema()
    return entry, [_package_schema(), entry]


# ============================================================
# 1. 没有悬空引用
# ============================================================


class TestNoDanglingRefs:
    """每处 ref: 都必须能在本盒 schemas 里解析到"""

    def test_every_ref_resolves_within_the_same_box(self):
        dangling = []
        for bid, (loader, _) in BOX_REGISTRY.items():
            definition = loader()
            own = {s.id for s in definition.schemas}
            for schema in definition.schemas:
                for field_name, target in _ref_ids(schema):
                    if target not in own:
                        dangling.append(f"{bid}: {schema.id}.{field_name} → {target}")
        assert not dangling, (
            "ref: 指向了本盒不存在的 schema id——"
            "文档（docs/beebox-design.md §2.5）要求 ref 只引用本 "
            "definition 内。悬空引用的后果不是报错，是**没人校验**："
            f"\n  " + "\n  ".join(dangling)
        )

    def test_the_rule_actually_covers_refs(self):
        """守卫本身得真的看得见 ref——不然它是摆设"""
        schema = SchemaDef(
            id="s",
            fields=[
                FieldDef(name="a", type="ref:target"),
                FieldDef(name="b", type="string"),
            ],
        )
        assert _ref_ids(schema) == [("a", "target")]

    def test_task_and_result_schema_point_inside_the_box(self):
        """task_schema / result_schema 也必须在本盒 schemas 里"""
        for bid, (loader, _) in BOX_REGISTRY.items():
            definition = loader()
            own = {s.id for s in definition.schemas}
            for task in definition.task:
                assert task.task_schema in own, (
                    f"{bid}/{task.type}: task_schema {task.task_schema!r} 不在本盒"
                )
            assert definition.result.result_schema in own, (
                f"{bid}: result_schema {definition.result.result_schema!r} 不在本盒"
            )


# ============================================================
# 2. ref: 真的被深校验
# ============================================================


class TestDeepValidation:
    """ref: 字段的值必须真的符合被引用 schema 的形状"""

    def test_a_wrong_shaped_ref_value_is_rejected(self):
        entry, schemas = _handoff_schemas()
        bad = {
            "plain": "x",
            "package_ref": {"package_id": 123, "set_id": "REQ-1"},
        }
        errors = validate_payload(bad, entry, schemas=schemas)
        assert errors, "形状不对的 ref 值居然通过了——ref 仍是空校验"
        assert any("package_id" in e for e in errors), (
            f"报错没点名是哪个字段错了：{errors}"
        )

    def test_a_missing_required_field_inside_a_ref_is_rejected(self):
        entry, schemas = _handoff_schemas()
        bad = {"plain": "x", "package_ref": {"package_id": "p1"}}
        errors = validate_payload(bad, entry, schemas=schemas)
        assert errors, "ref 里缺必填字段居然通过了"
        assert any("set_id" in e for e in errors), f"报错没点名缺哪个字段：{errors}"

    def test_a_correctly_shaped_ref_value_passes(self):
        entry, schemas = _handoff_schemas()
        good = {
            "plain": "x",
            "package_ref": {"package_id": "p1", "set_id": "REQ-1"},
        }
        assert validate_payload(good, entry, schemas=schemas) == []

    def test_an_unresolvable_ref_is_an_error_not_a_pass(self):
        """ref 解析不到 → 报错，不放行"""
        schema = SchemaDef(
            id="schema_probe",
            fields=[FieldDef(name="thing", type="ref:schema_missing", required=True)],
        )
        errors = validate_payload({"thing": {"a": 1}}, schema)
        assert errors, "ref 解析不到居然放行了——那是「没有约束」不是「约束通过」"
        assert any("schema_missing" in e for e in errors), (
            f"报错没点名是哪个 ref 解析不了：{errors}"
        )

    def test_a_ref_to_a_schema_in_another_box_is_an_error(self):
        """把别的盒子的 schema id 写进来 → 解析不到 → 报错"""
        probe = SchemaDef(
            id="schema_probe",
            fields=[
                FieldDef(name="thing", type="ref:schema_package", required=True)
            ],
        )
        # 这只盒子的 schemas 里没有 schema_package
        errors = validate_payload(
            {"thing": {"package_id": "p", "set_id": "s"}},
            probe,
            schemas=[probe],
        )
        assert errors, "引用别的盒子的 schema id 居然解析成功了"

        # 放进**正确**的盒子里就解析得到——证明拦的是「悬空」，不是「ref 本身」
        ok = validate_payload(
            {"thing": {"package_id": "p", "set_id": "s"}},
            probe,
            schemas=[_package_schema(), probe],
        )
        assert not any("无法解析" in e for e in ok), (
            f"在声明了目标的 schemas 里 ref 应该解析得到：{ok}"
        )


# ============================================================
# 3. 盒间接力通道
# ============================================================


class TestHandoff:
    """handoff 把上游产出接到下游投料的 ref: 字段上"""

    def test_a_ref_field_gets_the_upstream_artifact(self):
        entry, schemas = _handoff_schemas()
        artifact = {"package_id": "p1", "set_id": "REQ-1"}
        payload = assemble_handoff(
            {"plain": "x"},
            {"package_ref": "run-1"},
            task_schema=entry,
            schemas=schemas,
            get_output=lambda rid: {"status": "completed", "artifact": artifact}
            if rid == "run-1" else None,
        )
        assert payload["package_ref"] == artifact

    def test_a_missing_upstream_run_is_rejected(self):
        entry, schemas = _handoff_schemas()
        with pytest.raises(HandoffError):
            assemble_handoff(
                {"plain": "x"},
                {"package_ref": "run-nope"},
                task_schema=entry,
                schemas=schemas,
                get_output=lambda rid: None,
            )

    def test_a_non_ref_field_cannot_be_handed_off(self):
        """handoff 只能填 ref: 字段"""
        entry, schemas = _handoff_schemas()
        with pytest.raises(HandoffError) as exc:
            assemble_handoff(
                {"plain": "x"},
                {"plain": "run-1"},
                task_schema=entry,
                schemas=schemas,
                get_output=lambda rid: {"status": "completed", "artifact": {"a": 1}},
            )
        assert "ref:" in str(exc.value)

    def test_an_unknown_field_is_rejected(self):
        entry, schemas = _handoff_schemas()
        with pytest.raises(HandoffError) as exc:
            assemble_handoff(
                {"plain": "x"},
                {"no_such_field": "run-1"},
                task_schema=entry,
                schemas=schemas,
                get_output=lambda rid: {"status": "completed", "artifact": {"a": 1}},
            )
        assert "no_such_field" in str(exc.value)

    def test_a_wrong_shaped_upstream_artifact_is_rejected(self):
        """上游产出的形状不对下游的声明 → 拒，不放行"""
        entry, schemas = _handoff_schemas()
        with pytest.raises(HandoffError) as exc:
            assemble_handoff(
                {"plain": "x"},
                {"package_ref": "run-1"},
                task_schema=entry,
                schemas=schemas,
                get_output=lambda rid: {
                    "status": "completed",
                    "artifact": {"totally": "something else"},
                },
            )
        assert "package_id" in str(exc.value) or "set_id" in str(exc.value)

    def test_a_failed_upstream_run_cannot_be_handed_off(self):
        entry, schemas = _handoff_schemas()
        with pytest.raises(HandoffError) as exc:
            assemble_handoff(
                {"plain": "x"},
                {"package_ref": "run-1"},
                task_schema=entry,
                schemas=schemas,
                get_output=lambda rid: {"status": "failed", "artifact": {"package_id": "p"}},
            )
        assert "失败" in str(exc.value)

    def test_a_manual_value_and_a_handoff_together_are_rejected(self):
        """一个字段两个来源 → 拒"""
        entry, schemas = _handoff_schemas()
        with pytest.raises(HandoffError) as exc:
            assemble_handoff(
                {
                    "plain": "x",
                    "package_ref": {"package_id": "p1", "set_id": "s"},
                },
                {"package_ref": "run-1"},
                task_schema=entry,
                schemas=schemas,
                get_output=lambda rid: {
                    "status": "completed",
                    "artifact": {"package_id": "p2", "set_id": "t"},
                },
            )
        assert "package_ref" in str(exc.value)
