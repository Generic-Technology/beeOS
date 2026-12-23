"""tests.test_box_standard - 五组件契约：盒子能不能只靠声明就被正确渲染 / 调用

标准化的判据不是「有几栏」，而是**加一只新盒子要不要改看板和路由**。
以前要改，因为：
- 产出形态靠「result 里有没有 nodes」猜，猜错就把一只盒子的产出
  渲染成另一只盒子的形状，而且不报错
- 旧的自然语言结构化接口曾经写死某一只盒子的 task 类型名，
  调用方必须知道那只盒子的 task 名字（该接口已随旧路径删除）

这组测试盯住契约本身：契约一旦退化回硬编码，这里就红。
"""

from __future__ import annotations

import ast
import pathlib

import pytest

from kanban.trigger import (
    BOX_REGISTRY,
    box_manifest,
    box_maturity,
    list_task_entries,
)
from runtime.support.box_health import STATUS_FAIL, STATUS_PASS, inspect_box
from tests.conftest import requires_checkout
from tests.pg_support import (  # noqa: F401
    clean_db,
    pg_database,
    pg_service,
    requires_pg,
)
from workshop import workshop_payload

REPO = pathlib.Path(__file__).resolve().parent.parent
KANBAN_DIR = REPO / "kanban"

# 契约测试遍历注册表，而不是手抄盒子名单。
# 手抄过一次就漏一次：receipt_capture_box 加进 BOX_REGISTRY 时，
# 下面两条一致性测试压根没跑到它，归属没填也没人喊。
# 「加一只新盒子要不要改测试」正是标准化的判据，不该由人记着。
ALL_BOXES = sorted(BOX_REGISTRY)


# ============================================================
# 声明自洽类守卫：**判定归 runtime/support/box_health.py**
# ============================================================
#
# 以前这些判定一条条写在这里。现在工作台（体检台）也要给人看同一批结论，
# 照抄一遍就会出现两套口径——守卫说绿、页面说红，而且没人知道该信谁。
#
# 所以：**判定收进检查器，守卫和页面都调它**。一处判定，两处引用。
#
# 「没验到」不算通过：那是在给一件没验过的事发合格证。
# 所以下面两个断言分开：一个要求「必须是绿」，一个要求「不许红」。


def _health(box_id: str):
    """这只盒子的体检结论"""
    from kanban.catalog import box_inspection

    inspection = box_inspection(box_id)
    assert inspection is not None, f"{box_id} 没注册，攒不出体检材料"
    return inspect_box(inspection)


def _assert_pass(box_id: str, check_id: str) -> None:
    """这条检查必须是绿的（不许红，也不许「没验到」）"""
    health = _health(box_id)
    check = next(c for c in health.checks if c.id == check_id)
    assert check.status == STATUS_PASS, (
        f"{box_id}: {check.title}——{check.status}\n{check.detail}"
    )


def _assert_not_fail(box_id: str, check_id: str) -> None:
    """这条检查不许红（「没验到」不算红，但也不算过）"""
    health = _health(box_id)
    check = next(c for c in health.checks if c.id == check_id)
    assert check.status != STATUS_FAIL, (
        f"{box_id}: {check.title}\n{check.detail}"
    )


# ============================================================
# ARTIFACTS OUT：产出形态是声明，不是猜的
# ============================================================


class TestArtifactView:
    def test_every_box_declares_its_artifact_view(self):
        for box_id in ALL_BOXES:
            assert BOX_REGISTRY[box_id][0]().result.view

    def test_manifest_and_workshop_expose_the_declared_artifact_view(self):
        """历史记录缺少视图时，前端通过盒子清单读取声明。"""
        boxes = {box["box_id"]: box for box in workshop_payload()["boxes"]}
        for box_id, (definition, _) in BOX_REGISTRY.items():
            view = definition().result.view
            assert view
            assert box_manifest(box_id)["produces"]["view"] == view
            assert boxes[box_id]["artifact_view"] == view


# ============================================================
# 盒子作为独立 API 单元：manifest 齐不齐五组件
# ============================================================


class TestManifest:
    @pytest.mark.parametrize("box_id", ALL_BOXES)
    def test_manifest_covers_all_five_components(self, box_id):
        m = box_manifest(box_id)
        assert m["box_id"] == box_id
        assert m["version"] >= 1
        assert m["tasks"], "TASK IN：可接收的 task"
        assert m["beelines"], "BEELINE：程序 + op 清单"
        assert m["produces"]["schema"], "ARTIFACTS OUT：产出契约"
        assert m["produces"]["view"], "ARTIFACTS OUT：形态声明"
        assert m["acceptance"], "ACCEPTANCE：判据"
        if box_maturity(box_id) == "skeleton":
            assert m["metrics"] == [], "骨架阶段尚无可观测的业务指标"
        else:
            assert m["metrics"], "已实现的盒子必须声明实测指标"

    def test_manifest_is_json_safe(self):
        """manifest 要能直接当 API 响应体返回——不能夹带 pydantic 对象"""
        import json

        for box_id in BOX_REGISTRY:
            json.dumps(box_manifest(box_id))  # 不抛即通过

    def test_manifest_lists_the_beeline_pinned_by_the_task(self):
        for box_id in ALL_BOXES:
            m = box_manifest(box_id)
            task_beeline = m["tasks"][0]["beeline_id"]
            assert task_beeline in [b["id"] for b in m["beelines"]]
            assert m["beelines"][0]["ops"], "BEELINE 要列出 op 清单"

    def test_unknown_box_manifest_is_empty(self):
        assert box_manifest("no_such_box") == {}

    def test_manifest_metrics_are_declarations_without_fake_actuals(self):
        """manifest 不带履约历史：actual 必须是 None，不能编一个数出来"""
        for box_id in ALL_BOXES:
            for r in box_manifest(box_id)["metrics"]:
                assert r["actual"] is None
                assert r["sample_size"] == 0


# ============================================================
# 五组件的声明必须自洽
# ============================================================


class TestDeclarationCoherence:
    """五组件的声明必须自洽——**判定在 `runtime/support/box_health.py`**

    这里只负责「把结论摆出来，红了就红」。
    判定本身住在检查器里，因为工作台页面要给产品看同一批结论。
    """

    @pytest.mark.parametrize("box_id", ALL_BOXES)
    def test_task_schemas_exist_and_beelines_are_pinned(self, box_id):
        """投料和产出的形状都得是这只盒子声明过的"""
        _assert_pass(box_id, "schemas_resolve")

    @pytest.mark.parametrize("box_id", ALL_BOXES)
    def test_beeline_only_names_schemas_the_box_declares(self, box_id):
        """beeline 每个 op 的 input / output 都必须是这只盒子声明过的 schema

        指着一个不存在的 schema id，声明就落空了：调用方按 beeline 拼
        数据，拼出来的东西没有任何 schema 说它长什么样，也没有校验会响。
        「声明了却拿不到」的又一族。
        """
        _assert_pass(box_id, "beeline_schemas_resolve")

    @pytest.mark.parametrize("box_id", ALL_BOXES)
    def test_every_acceptance_metric_has_a_value_in_result(self, box_id):
        """acceptance 声明的每个 metric，产出 schema 里都得有对应字段

        没有就意味着判据永远读不到值——要么恒判通过（假绿灯），
        要么恒判失败。两种都是坏结果。
        """
        _assert_pass(box_id, "acceptance_readable")

    def test_result_schema_is_listed_in_the_manifest(self):
        for box_id in ALL_BOXES:
            d = BOX_REGISTRY[box_id][0]()
            assert box_manifest(box_id)["produces"]["schema"] == d.result.result_schema


class TestExamplePayloadsAreSubmittable:
    """看板给的示例 payload 必须真的投得出去

    单盒页把示例投料直接显示出来，用户复制粘贴就能用。
    示例不满足 task_schema 的话，那份示例就是**假的**——
    用户照着投，得到的是一句看不懂的契约错误。

    这条以前没人守：`ref:` 字段生成出来是空 dict，
    必填字段一个都没有，于是**每只走 ref 通道的盒子**，
    看板给的示例都是投不出去的东西。
    """

    @pytest.mark.parametrize("box_id", ALL_BOXES)
    def test_the_example_payload_satisfies_the_task_schema(self, box_id):
        _assert_pass(box_id, "example_submittable")


class TestNoCheckIsRed:
    """体检台上不能有红的检查项

    上面那几条守卫各盯一个事实，失败时能说清是哪一条。
    这条是**兜底**：体检台新增了一个检查项，可没有人拿它当守卫——
    那条检查就没人验过它会不会一直绿。

    （检查项清单和「能弄红」的 case 对不对得上，由
    `tests/test_box_health.py::test_every_check_id_has_a_case_here` 管。）
    """

    @pytest.mark.parametrize("box_id", ALL_BOXES)
    def test_no_check_is_red(self, box_id):
        health = _health(box_id)
        failed = [c for c in health.checks if c.status == STATUS_FAIL]
        assert not failed, (
            f"{box_id} 体检台上有红的检查项：\n"
            + "\n".join(f"  - {c.title}：{c.detail}" for c in failed)
        )


class TestExceptionConditionsAreReachable:
    """exception.condition 必须**真的能被触发**

    `_evaluate_condition` 拿到 `result.get(field)` 是 None 就直接
    `return False`——**不报错、不提示**。后果是这条规则写在那里，
    看上去在守着某件事，实际永远不会触发：构建失败不会 rollback，
    组件数为空不会 no_deliver。

    这比判据读不到值更隐蔽：判据读不到会判红（吵），异常读不到
    只是永远不响（安静地没做）。

    ## 为什么守卫必须用被验者自己的解析器

    这条踩过：守卫原来用
    `re.split(r"(>=|<=|==|!=|>|<)", cond, maxsplit=1)` 取**位置最靠前**的
    比较符，而 `_evaluate_condition` 按 `(">=", "<=", "==", "!=", ">", "<")`
    的**优先级顺序**找第一个出现的。条件里有两个比较符时两边选到
    **不同的字段**——守卫验的是它自己那套解析，于是放行了一条
    实际永远不触发的规则。

    已犯过：某只盒子的
    "gap_count > 0 and next_requirement_seed == ''"
    守卫解析出 `gap_count`（存在）→ 放行；
    实际解析先撞上 `==`，字段变成
    "gap_count > 0 and next_requirement_seed" → 读不到 → 永不触发。
    同一个条件还错了两处：小写 `and`（evaluator 只认大写）、
    字段名少个 `ed`、拿布尔去比空串。

    现在判定住在 `runtime/support/box_health.py`，它用的是
    `core/internal/conditions.py` 那一份解析——跟被验者是同一份。
    """

    @pytest.mark.parametrize("box_id", ALL_BOXES)
    def test_condition_names_a_field_the_result_can_carry(self, box_id):
        """条件里去读的字段，产出 schema 里得真有那个名字"""
        _assert_pass(box_id, "exceptions_readable")

    @pytest.mark.parametrize("box_id", ALL_BOXES)
    def test_every_condition_part_can_actually_be_read(self, box_id):
        """条件里**每一段**都要读得到值，不只是第一段

        `_evaluate_condition` 对 AND 段是 `all(...)` 短路求值：
        第一段 False 就直接返回 False，后面那段读没读到值根本没人知道。
        所以「多段条件」比「单段条件」多一个静默失效的点。
        """
        _assert_pass(box_id, "exceptions_readable")

    @pytest.mark.parametrize("box_id", ALL_BOXES)
    def test_every_condition_can_actually_fire(self, box_id):
        """每条规则都得能**真的响**——不只是字段存在

        「字段在 schema 里」是弱证明：字段在，但取值类型对不上、
        或者比较符写反了，规则照样永远不响。

        这里反着验：给每条规则造一个**该触发**的产出，
        断言求值器真的返回 True。造不出来 = 这条规则从写下来那天起就没响过。
        """
        _assert_pass(box_id, "exceptions_fire")

    @pytest.mark.parametrize("box_id", ALL_BOXES)
    def test_condition_value_type_matches_the_field_type(self, box_id):
        """条件里的值，类型必须跟字段类型对得上

        「字段存在」和「规则能响」都证明不了这一条：
        - 字段在 schema 里，规则也能被合成值点亮——但生产里那个字段
          存的是布尔，拿它跟空串比，永远是 False
        - 合成值是**照着条件挑类型**的，所以它天然发现不了类型不匹配

        已犯过：`next_requirement_seeded`（boolean）被拿去跟 `''` 比。
        """
        _assert_pass(box_id, "exception_value_types")


def test_no_test_in_this_file_is_nested_inside_another_function():
    """本文件里不允许有「嵌在别的函数里」的测试

    这条是给一个真实踩过的坑写的：往类中间插模块级 helper 函数时，
    紧跟其后缩进的那个 `def test_xxx` 变成了 **helper 的内嵌函数**，
    不是类的方法——pytest 收不到它，于是它一次也没跑过，
    而源码里它好好地待着，看起来在守着某件事。

    实测：`test_condition_value_type_matches_the_field_type` 就这样死了
    一轮，测试总数 108 → 116（只多了一条守卫的 8 个参数化），
    而我以为三条新守卫全都在跑。

    **「写下来了」不等于「会跑」**——跟「声明了却拿不到」是同一族病。
    """
    import ast

    src = pathlib.Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)

    nested = []

    def walk(node, ancestors):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if child.name.startswith("test_") and ancestors:
                    nested.append((child.name, ancestors[-1]))
                walk(child, ancestors + [child.name])
            else:
                walk(child, ancestors)

    walk(tree, [])
    assert not nested, (
        f"这些测试被嵌在别的函数里，pytest 收不到：{nested}——"
        "它们一次也没跑过，而源码里看着好好的"
    )


class TestSkeletonIsHonest:
    """骨架盒：判据真声明、腿真没实现

    `evaluate_acceptance` 里是 `if not failed: ACCEPTED`。所以一只
    **零判据**的盒子会被判成「全过」——那是「看起来成功，其实什么
    都没验」的谎。骨架盒的正确做法是反过来：真声明它将来要验的东西，
    产出**不带**那些量 → 全红 → 看板标「未实现」。
    """

    @pytest.mark.parametrize("box_id", ALL_BOXES)
    def test_every_box_declares_a_maturity_it_actually_has(self, box_id):
        assert BOX_REGISTRY[box_id][0]().result.maturity in ("live", "skeleton")

    def test_maturity_is_a_closed_set_not_a_free_string(self):
        """体检台按这两个值展示已实现或未实现。"""
        import typing

        from core.models import ResultDef

        legal = set(typing.get_args(ResultDef.model_fields["maturity"].annotation))
        assert legal == {"live", "skeleton"}

    @pytest.mark.parametrize("box_id", ALL_BOXES)
    def test_a_skeleton_box_declares_criteria_and_no_metrics(self, box_id):
        """骨架盒不能空声明判据（有则会被判全过），也不能声明没采集器的指标"""
        _assert_pass(box_id, "maturity_honest")

    def test_a_skeleton_box_actually_fails_its_criteria(
        self, monkeypatch, pg_service
    ):
        """跑一只骨架盒：必须真的 REJECTED，而且每条判据都红

        这条是「未实现」这三个字的**唯一凭据**。只看 `maturity`
        字段的话，那只是一行声明；真跑一遍红，才知道这条声明是真的。

        **为什么用一只合成盒，而不是某只现役盒子**：
        原来拿一只现役盒子当样例，但它后来把腿实现了（maturity=live），
        于是这条守卫变成在验一只**live 盒子的判据**，跟「未实现」半点关系没有——
        而且它会随现役盒子的行为变化而漂（ops 盒判据一改就红）。
        「未实现」这件事一旦没有任何盒子再声明，这条保证就静默消失了。

        所以改成**机制级**验证：临时注册一只 `maturity="skeleton"` 的合成盒，
        它的产出**不带**判据要的那些 metric → 必须每条判据都红、都判失败、
        整轮 REJECTED。这验的是 runtime 的诚实性本身：
        **「交不出东西」必须表现为红，而不是 n/a，更不是通过。**

        另外保留一条动态检查：注册表里**真的**有骨架盒时，
        每只都要自己跑一遍、全红。将来新加骨架盒，这条自动覆盖它。
        """
        from core.beeline_models import Bee, Beeline, Operation
        from core.models import (
            AcceptanceRule,
            BeeBoxDefinition,
            FieldDef,
            MetricsDef,
            QueenAuthorization,
            QueenDef,
            QueenRules,
            ResultDef,
            SchemaDef,
            TaskDef,
        )
        from kanban.trigger import RUNNER_REGISTRY
        from runtime.execution.runner import HandlerRunner

        box_id = "skeleton_sample_box"
        definition = BeeBoxDefinition(
            id=box_id,
            version=1,
            description="合成骨架盒：只用来验「未实现必须真的红」",
            schemas=[
                SchemaDef(
                    id="schema_skel_in",
                    fields=[FieldDef(name="topic", type="string")],
                ),
                SchemaDef(
                    id="schema_skel_out",
                    fields=[FieldDef(name="note", type="string")],
                ),
            ],
            task=[
                TaskDef(
                    type="do_skeleton",
                    task_schema="schema_skel_in",
                    beeline_id="beeline_skeleton_sample",
                    beeline_version=1,
                ),
            ],
            result=ResultDef(
                type="skeleton_result",
                result_schema="schema_skel_out",
                acceptance=[
                    AcceptanceRule(metric="never_computed", op="gte", value=1),
                    AcceptanceRule(metric="never_flagged", op="eq", value=True),
                ],
                exceptions=[],
                maturity="skeleton",
            ),
            display_name="骨架样例盒",
            queen=QueenDef(
                authorization=QueenAuthorization(),
                rules=QueenRules(),
            ),
            metrics=MetricsDef(),
        )
        beeline = Beeline(
            id="beeline_skeleton_sample",
            version=1,
            description="合成骨架盒的作业路线",
            operations=[
                Operation(
                    op_id="skel_op",
                    type="skel_op",
                    input_from="external",
                    input="schema_skel_in",
                    output="schema_skel_out",
                    next=[],
                    bee=Bee(type="skel_handler"),
                ),
            ],
        )

        def _skel_handler(_input_data: dict) -> dict:
            # **产出里没有那两条判据要的值** —— 这正是「腿还没实现」。
            return {"note": "骨架盒没实现这条判据"}

        monkeypatch.setitem(
            BOX_REGISTRY,
            box_id,
            (lambda: definition, {"beeline_skeleton_sample": lambda: beeline}),
        )
        monkeypatch.setitem(
            RUNNER_REGISTRY,
            box_id,
            HandlerRunner({"skel_op": _skel_handler}, owner=box_id),
        )
        from core.plugins import freeze_plugin_context
        from kanban import trigger as trigger_mod
        import runtime.plugins.queen  # noqa: F401
        monkeypatch.setitem(
            trigger_mod.PLUGIN_CONTEXT_REGISTRY, box_id, freeze_plugin_context()
        )

        from kanban.trigger import trigger_task_direct
        from runtime.persistence import RuntimeReadModel

        read_model = RuntimeReadModel(
            pg_service.database, pg_service.artifact_store
        )
        r = trigger_task_direct(
            biz_source="human",
            biz_type="skeleton_job",
            biz_id="SKEL-1",
            task_type="skeleton_job",
            task_name="骨架盒验证",
            task_content="骨架盒验证",
            box_id=box_id,
            box_task="do_skeleton",
            payload={"topic": "随便"},
            execute=True,
            service=pg_service,
        )
        record = read_model.get_order_record(r["order"]["order_id"])
        assert record["acceptance_status"] == "rejected", (
            f"骨架盒跑成了 {record['acceptance_status']}——"
            f"「未实现」必须是红：交不出东西不是「用不上」，更不是通过"
        )
        outcomes = {
            d["metric"]: d["outcome"] for d in record["acceptance_detail"]
        }
        assert outcomes == {
            "never_computed": "failed",
            "never_flagged": "failed",
        }, (
            f"骨架盒不该有判据通过或被判不适用：{outcomes}"
        )

        # 动态检查：注册表里真的有骨架盒的话，每只都要自己跑一遍、全红。
        # 用看板自己生成的示例投料（跟看板按钮投出去的是同一份形状）。
        for real_id in ALL_BOXES:
            d = BOX_REGISTRY[real_id][0]()
            if d.result.maturity != "skeleton":
                continue
            entry = list_task_entries(real_id)[0]
            rr = trigger_task_direct(
                biz_source="human",
                biz_type="skeleton_job",
                biz_id=f"SKEL-{real_id}",
                task_type="skeleton_job",
                task_name="骨架盒验证",
                task_content="骨架盒验证",
                box_id=real_id,
                box_task=entry["task_type"],
                payload=entry["sample_payload"],
                execute=True,
                service=pg_service,
            )
            rec = read_model.get_order_record(rr["order"]["order_id"])
            assert rec["acceptance_status"] == "rejected", (
                f"{real_id} 声明自己是骨架盒，跑出来却是 {rec['acceptance_status']}"
            )
            bad = {
                x["metric"]: x["outcome"] for x in rec["acceptance_detail"]
                if x["outcome"] != "failed"
            }
            assert not bad, (
                f"{real_id} 声明自己是骨架盒，判据却有非失败的读数：{bad}"
            )


class TestRegistryCoverage:
    """三张注册表一一对应：加了盒子就得处处有声，漏一处看板就缺一块"""

    def test_every_registered_box_has_a_runner(self):
        from kanban.trigger import RUNNER_REGISTRY

        missing = sorted(set(BOX_REGISTRY) - set(RUNNER_REGISTRY))
        assert not missing, f"注册了但没有 runner：{missing}"

    def test_the_kanban_does_not_retype_business_facts(self):
        """看板不许把业务事实的值重新敲一遍

        它以前住在 `kanban/trigger.py` 的 BOX_META。后果不是「不好看」，
        是盒子只能通过看板去知道自己接谁——换掉看板，接线就跟着丢了，
        而接线恰恰是「这只盒子是什么」的一部分。

        口径：**业务事实的值**（价值流 / 角色 / 显示名）不许作为字面量
        出现在看板层。读 `definition.value_stream` 再传出去不算——
        那是读，不是在这里声明。

        为什么不管 box_id 字面量：注册表总得写出自己有哪些成员，
        `BOX_REGISTRY["receipt_capture_box"] = ...` 是装配，不是业务知识。
        曾经的病是「盒子的价值流归属写在看板里」，不是「看板认识 box_id」。
        """
        facts = set()
        for _bid, (get, _bl) in BOX_REGISTRY.items():
            d = get()
            facts |= {d.display_name, d.value_stream, d.role}
        facts = {f for f in facts if f}

        offenders = []
        for path in sorted(KANBAN_DIR.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            docs = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.FunctionDef,
                                     ast.AsyncFunctionDef, ast.ClassDef)):
                    d = ast.get_docstring(node, clean=False)
                    if d is not None:
                        docs.add(d)
            for node in ast.walk(tree):
                if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                        and node.value not in docs and node.value in facts):
                    offenders.append(f"{path.name}:{node.lineno} {node.value!r}")
        assert not offenders, (
            "看板层又敲了一遍业务事实的值：\n  " + "\n  ".join(offenders)
            + "\n它们应该只住在各盒 definition 里"
        )

    def test_the_kanban_holds_no_per_box_table(self):
        """看板层不许再出现「一张按 box_id 索引的表」

        以前 BOX_META 就是这么一张表。守卫盯的是**形状**：
        模块级赋值成 dict，键全是 box_id，值又是 dict——
        这正是那张表的形状，不管它叫什么名字。
        """
        offenders = []
        for path in sorted(KANBAN_DIR.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            box_ids = {bid for bid in BOX_REGISTRY}
            for node in ast.walk(tree):
                # **Assign 和 AnnAssign 都要认**：原来那张表写的是
                # `BOX_META: dict[str, ...] = {...}`，带注解，是 AnnAssign。
                # 只认 Assign 的话守卫一声不响——写守卫时漏了带注解这一类，
                # 守卫就等于没写。回退验证逮到的就是它。
                if isinstance(node, ast.AnnAssign):
                    targets = [node.target] if isinstance(node.target, ast.Name) else []
                elif isinstance(node, ast.Assign):
                    targets = [t for t in node.targets if isinstance(t, ast.Name)]
                else:
                    continue
                if not isinstance(node.value, ast.Dict):
                    continue
                keys = [k.value for k in node.value.keys
                        if isinstance(k, ast.Constant) and isinstance(k.value, str)]
                if keys and set(keys) <= box_ids and len(keys) > 1:
                    for t in targets:
                        # BOX_REGISTRY / METRIC_COMPUTERS / RUNNER_REGISTRY 是
                        # 按 box_id 索引没错，但值是注册元组 / 算法表，不是归属。
                        # PLUGIN_CONTEXT_REGISTRY 同理：值是**这只盒子装配时冻结的
                        # 插件上下文**（指向盒子自己的东西），不是业务归属事实。
                        if t.id in (
                            "BOX_REGISTRY",
                            "METRIC_COMPUTERS",
                            "RUNNER_REGISTRY",
                            "PLUGIN_CONTEXT_REGISTRY",
                        ):
                            continue
                        offenders.append(f"{path.name}:{node.lineno} {t.id}")
        assert not offenders, (
            "看板层又出现一张按 box_id 索引的归属表：\n  " + "\n  ".join(offenders)
            + "\n它应该住在各盒 definition 里"
        )

    @pytest.mark.parametrize("box_id", ALL_BOXES)
    def test_meta_fields_are_actually_filled(self, box_id):
        """归属字段留空串，跟没声明一样——铭牌照样显示「—」

        **这条现在顺带顶着 `test_every_registered_box_has_meta` 的活**：
        以前 BOX_META 漏一只盒子，那只盒子的三个字段全是空，
        而只遍历 BOX_META 的测试看不见这个缺失。BOX_META 没了之后，
        漏填变成展示位落回默认值——同样是三个空字段，
        这条按注册表逐只检查，照样能逮住。
        """
        _assert_pass(box_id, "display_fields_filled")

    def test_dashboard_and_workshop_share_the_declared_metadata(self, pg_service):
        """两端展示的价值流和成熟度均来自盒子声明。"""
        from kanban.read_model import build_dashboard
        from runtime.persistence import RuntimeReadModel

        read_model = RuntimeReadModel(
            pg_service.database, pg_service.artifact_store
        )
        data = build_dashboard(read_model)
        stats = {b["box_id"]: b for b in data["box_stats"]}
        boxes = {b["box_id"]: b for b in workshop_payload(read_model)["boxes"]}
        for box_id, (definition, _) in BOX_REGISTRY.items():
            declared = definition()
            assert declared.value_stream
            assert stats[box_id]["meta"]["value_stream"] == boxes[box_id]["value_stream"] == declared.value_stream
            assert stats[box_id]["maturity"] == boxes[box_id]["maturity"] == declared.result.maturity

@requires_checkout
def test_the_frontend_names_no_box():
    """前端无需引用任何特定的盒子 ID。"""
    frontend = REPO / "frontend" / "src"
    files = sorted(frontend.rglob("*.ts")) + sorted(frontend.rglob("*.tsx"))
    assert files
    for path in files:
        source = path.read_text(encoding="utf-8")
        offenders = [box_id for box_id in BOX_REGISTRY if box_id in source]
        assert not offenders, f"{path.name} 写死了盒子 ID {offenders}"




# 注：这一组守卫以前自己带了一套条件解析的小工具
# （_split_comparison / _value_satisfying / _literal_type / _types_compatible）。
# 它们已经搬进 `runtime/support/box_health.py`——**判定住在检查器里**，
# 守卫和工作台页面读同一份。两处各抄一份 = 两份事实 = 漂。


class TestBoxRegistration:
    """统一注册必须完整成功，冲突或缺失时保留原有绑定。"""

    @pytest.fixture()
    def indexes(self, monkeypatch):
        from kanban import trigger

        tables = ("BOX_REGISTRY", "RUNNER_REGISTRY", "METRIC_COMPUTERS", "PLUGIN_CONTEXT_REGISTRY")
        for name in tables:
            monkeypatch.setattr(trigger, name, {})
        return [getattr(trigger, name) for name in tables]

    def test_duplicate_keeps_original_binding(self, indexes):
        from boxes import project_archive
        from kanban.trigger import register_box, resolve_box_binding

        register_box(project_archive)
        box = project_archive.BOX
        box_id = box.definition.id
        original = [index[box_id] for index in indexes]
        with pytest.raises(ValueError, match=box_id):
            register_box(project_archive)
        for index, value in zip(indexes, original, strict=True):
            assert index[box_id] is value
        binding = resolve_box_binding(box_id, box.contract.task[0].type)
        assert binding.definition is box.definition
        assert binding.beeline is box.beeline
        assert binding.plugin_context is box.plugin_context
        assert binding.runner.handlers == box.handlers

    @pytest.mark.parametrize("missing", [True, False])
    def test_missing_or_unknown_computer_never_partially_registers(self, indexes, missing):
        from types import SimpleNamespace

        from boxes import project_archive
        from kanban.trigger import register_box

        computers = dict(project_archive.COMPUTERS)
        key, fn = next(iter(computers.items()))
        if missing:
            del computers[key]
        else:
            computers["extra_metric"] = fn
        with pytest.raises(ValueError, match=key if missing else "extra_metric"):
            register_box(SimpleNamespace(BOX=project_archive.BOX, COMPUTERS=computers))
        assert all(not index for index in indexes)
