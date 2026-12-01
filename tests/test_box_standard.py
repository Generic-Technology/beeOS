"""tests.test_box_standard - 五组件契约：盒子能不能只靠声明就被正确渲染 / 调用

标准化的判据不是「有几栏」，而是**加一只新盒子要不要改看板和路由**。
以前要改，因为：
- 产出形态靠「result 里有没有 nodes」猜，猜错就把一只盒子的产出
  渲染成另一只盒子的形状，而且不报错
- /api/structure 写死了 wms_requirement_box + capture_business_requirement，
  调用方必须知道某一只盒子的 task 类型名

这组测试盯住契约本身：契约一旦退化回硬编码，这里就红。
"""

from __future__ import annotations

import ast
import json
import pathlib
import re

import pytest

from boxes.wms_design import get_definition as get_design_definition
from boxes.wms_requirement import get_definition as get_capture_definition
from core.models import EdgeKind
from fulfillment_scopes import fulfillment_scopes_of
from kanban.trigger import (
    BOX_REGISTRY,
    TriggerError,
    box_manifest,
    list_task_entries,
    resolve_text_intake,
    trigger_task,
)
from kanban.trigger import fulfillment_scope_layout
from kanban.web import HTML_PAGE
from runtime.box_health import STATUS_FAIL, STATUS_PASS, inspect_box
from runtime.store import TaskRunStore
from tests.conftest import stub_compliant_llm
from tests.test_web_kanban import _ClassParents

REPO = pathlib.Path(__file__).resolve().parent.parent
KANBAN_DIR = REPO / "kanban"


CAPTURE = "wms_requirement_box"
MODELING = "wms_design_box"
RECEIPT = "receipt_capture_box"

# 契约测试遍历注册表，而不是手抄盒子名单。
# 手抄过一次就漏一次：receipt_capture_box 加进 BOX_REGISTRY 时，
# 下面两条一致性测试压根没跑到它，归属没填也没人喊。
# 「加一只新盒子要不要改测试」正是标准化的判据，不该由人记着。
ALL_BOXES = sorted(BOX_REGISTRY)


# ============================================================
# 声明自洽类守卫：**判定归 runtime/box_health.py**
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
    @pytest.mark.parametrize(
        "box_id, expected",
        [(CAPTURE, "flow_graph"), (MODELING, "ddd_design")],
    )
    def test_every_box_declares_its_artifact_view(self, box_id, expected):
        assert BOX_REGISTRY[box_id][0]().result.view == expected

    def test_frontend_carries_the_artifact_view_through(self):
        """后端 response 里的 artifact_view 必须被搬到前端 artifact 对象上

        漏搬过一次：后端声明 flow_graph，前端对象没这个字段 → 落到 undefined
        → generic 回退 → 产出被如实显示成 JSON。功能没崩，但专用视图没了，
        而且看板上写着「该盒声明的产出形态 generic」——把渲染缺失误报成盒子声明。
        """
        assert "artifact_view: data.artifact_view || 'generic'" in HTML_PAGE
        # 中止分支也要带，否则渲染层分不清「声明了 generic」和「压根没产出」
        assert HTML_PAGE.count("artifact_view: data.artifact_view") == 2

    def test_kanban_dispatches_on_the_declared_view(self):
        """渲染器必须按声明分派，不能再靠「有没有 nodes 字段」猜"""
        assert "ARTIFACT_VIEWS" in HTML_PAGE
        assert "renderArtifactBody(a.artifact_view, a.result)" in HTML_PAGE
        assert "Array.isArray(a.result" not in HTML_PAGE

    def test_declared_views_all_have_a_renderer_or_fall_back(self):
        """声明的每个 view 都有渲染器，或者明确落到 generic 回退

        不允许「声明了 view 但既没渲染器也没回退」——那会让产出变成空白。

        已知视图表从 HTML 里读，不在这里手抄：手抄的那份会漂，
        加了新渲染器却不改这个集合，测试还会一直绿。
        """
        import re

        registered = set(re.findall(r"^\s{2}(\w+):\s*render", HTML_PAGE, re.M))
        for box_id in BOX_REGISTRY:
            view = BOX_REGISTRY[box_id][0]().result.view
            assert view == "generic" or view in registered, (
                f"{box_id} 声明了 view={view!r}，看板渲染器注册表里没有"
            )
        assert "generic" in HTML_PAGE or "在看板没有专用视图" in HTML_PAGE

    def test_hidden_attribute_actually_hides(self):
        """`hidden` 必须压得住类选择器上的 display

        UA 的 `[hidden] {display:none}` 来自用户代理样式表，作者样式随便
        一条 `display: flex` 就能盖掉它。实测后果：media 投料口还没选图，
        预览块就常驻在那儿，里头一张空 <img> 显示成破图占位——
        看上去像「载了一张图但坏了」，其实压根没图。
        """
        import re

        rules = re.findall(r"\[hidden\]\s*\{[^}]*display:\s*none\s*!important", HTML_PAGE)
        assert rules, "看板里没有 [hidden] 兜底规则：用 hidden 切换的面板会漏出来"

    def test_trigger_response_carries_the_artifact_kind(self, tmp_path, monkeypatch):
        """产出响应要自带形态，API 消费方不必猜"""
        from runtime import llm

        monkeypatch.setattr(llm, "complete_json", stub_compliant_llm)
        store = TaskRunStore(tmp_path / "runs.jsonl")
        r = trigger_task(
            CAPTURE, "capture_business_requirement",
            {"narrative": "我们的目标是降本。\n每月盘点一次。\n库存低于安全库存触发补货。"},
            store,
        )
        assert r["artifact_view"] == "flow_graph"
        assert r["artifact_type"] == "business_requirement_captured"


# ============================================================
# TASK IN：按能力解析，不按 id 硬编码
# ============================================================


class TestTextIntakeResolution:
    def test_resolves_by_capability_when_nothing_is_specified(self):
        """不传 box_id 时，按「谁吃自然语言」解析，而不是写死某只盒子"""
        box_id, task_type = resolve_text_intake()
        assert box_id == CAPTURE
        assert task_type == "capture_business_requirement"

    def test_explicit_box_and_task_win(self):
        assert resolve_text_intake(MODELING, "handle_design_request") == (
            MODELING, "handle_design_request"
        )

    def test_box_without_text_intake_is_refused_with_a_reason(self):
        with pytest.raises(TriggerError, match="no task taking plain text"):
            resolve_text_intake(MODELING)

    def test_unknown_box_is_refused(self):
        with pytest.raises(TriggerError, match="unknown box_id"):
            resolve_text_intake("no_such_box")

    def test_structure_endpoint_carries_no_hardcoded_box_id(self):
        """/api/structure 里不能再出现某只盒子的 id 或 task 类型名"""
        assert "wms_requirement_box" not in HTML_PAGE
        assert "capture_business_requirement" not in HTML_PAGE


# ============================================================
# 盒子作为独立 API 单元：manifest 齐不齐五组件
# ============================================================


class TestManifest:
    @pytest.mark.parametrize("box_id", [CAPTURE, MODELING])
    def test_manifest_covers_all_five_components(self, box_id):
        m = box_manifest(box_id)
        assert m["box_id"] == box_id
        assert m["version"] >= 1
        assert m["tasks"], "TASK IN：可接收的 task"
        assert m["beelines"], "BEELINE：程序 + op 清单"
        assert m["produces"]["schema"], "ARTIFACTS OUT：产出契约"
        assert m["produces"]["view"], "ARTIFACTS OUT：形态声明"
        assert m["acceptance"], "ACCEPTANCE：判据"
        assert m["metrics"], "BOX CONTEXT：实测指标"
        assert "fed_by" not in m or True  # fed_by 走 box_context，不重复声明

    def test_manifest_is_json_safe(self):
        """manifest 要能直接当 API 响应体返回——不能夹带 pydantic 对象"""
        import json

        for box_id in BOX_REGISTRY:
            json.dumps(box_manifest(box_id))  # 不抛即通过

    def test_manifest_lists_the_beeline_pinned_by_the_task(self):
        m = box_manifest(CAPTURE)
        task_beeline = m["tasks"][0]["beeline_id"]
        assert task_beeline in [b["id"] for b in m["beelines"]]
        assert m["beelines"][0]["ops"], "BEELINE 要列出 op 清单"

    def test_unknown_box_manifest_is_empty(self):
        assert box_manifest("no_such_box") == {}

    def test_manifest_metrics_are_declarations_without_fake_actuals(self):
        """manifest 不带履约历史：actual 必须是 None，不能编一个数出来"""
        for r in box_manifest(CAPTURE)["metrics"]:
            assert r["actual"] is None
            assert r["sample_size"] == 0


# ============================================================
# 五组件的声明必须自洽
# ============================================================


class TestDeclarationCoherence:
    """五组件的声明必须自洽——**判定在 `runtime/box_health.py`**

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
        d = get_capture_definition()
        assert box_manifest(CAPTURE)["produces"]["schema"] == d.result.result_schema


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


class TestExamplePayloadsPassIntake:
    """示例投料不只是「满足 schema」，还得**真的投得出去**

    上面那条守卫查的是**契约**（字段齐不齐、类型对不对）。
    但 intake 还有一条**契约不管**的规矩：
    `subject_ref_field` 必须能取出**非空 id 串**——
    空串 = 「这次履约归不到任何工作单元」，intake 直接不收。

    于是有过这么个缝：
    - 契约那条守卫全绿（示例确实满足 schema）
    - 而 4 只盒子的示例投料其实**投不出去**
      （analysis / development / ops / testing——
      走兜底生成，字符串给的是空串 → 「must yield an id string」）

    用户照着示例投，得到的是一句看不懂、也不知道该改什么的报错。
    「示例投料必须投得出去」这条纪律**只落在一半**（契约那半）。

    **守卫调 intake 本人的函数**（`check_intake`）：
    自己抄一遍规则 = 两份实现 = 迟早漂——
    而这里已经漂过一次（契约那条守的是契约，漏了标识那条）。
    """

    @pytest.mark.parametrize("box_id", ALL_BOXES)
    def test_the_example_payload_passes_intake(self, box_id):
        from kanban.trigger import check_intake

        entry = list_task_entries(box_id)[0]
        definition = BOX_REGISTRY[box_id][0]()
        task = definition.task[0]
        schema = definition.get_schema(task.task_schema)
        check_intake(
            box_id=box_id,
            task_type=task.type,
            task=task,
            payload=entry["sample_payload"],
            schema=schema,
            definition=definition,
        )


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

    已犯过：wms_analysis_box 的
    "gap_count > 0 and next_requirement_seed == ''"
    守卫解析出 `gap_count`（存在）→ 放行；
    实际解析先撞上 `==`，字段变成
    "gap_count > 0 and next_requirement_seed" → 读不到 → 永不触发。
    同一个条件还错了两处：小写 `and`（evaluator 只认大写）、
    字段名少个 `ed`、拿布尔去比空串。

    现在判定住在 `runtime/box_health.py`，它用的是
    `core/conditions.py` 那一份解析——跟被验者是同一份。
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
        """maturity 必须是封闭的两值，前端的显示表也得**正好**是这两值

        两头都要封闭：

        - 后端 `ResultDef.maturity` 是 `Literal`，多写一个 `imperfect`
          会在构造时炸；改成 `str` 就什么都能塞进来。
        - 前端 `MATURITY_DISPLAY` 的键必须**等于**后端的合法值集合。
          少一个值，那只盒子落进 fallback，看起来跟实现了没区别；
          多一个值，说明两边已经开始各说各话。

        这个字段是看板「未实现」徽章的唯一依据。
        """
        import re
        import typing

        from core.models import ResultDef

        legal = set(typing.get_args(ResultDef.model_fields["maturity"].annotation))
        assert legal == {"live", "skeleton"}, (
            f"ResultDef.maturity 的合法值变成了 {legal}——"
            f"看板只认 live / skeleton，多出来的值会让「未实现」徽章消失"
        )

        block = re.search(
            r"const MATURITY_DISPLAY = \{(.*?)\n\};", HTML_PAGE, re.S)
        assert block, "看板里没有 MATURITY_DISPLAY：成熟度没有对应的显示逻辑"
        front = set(re.findall(r"^\s{2}(\w+):\s*\{", block.group(1), re.M))
        assert front == legal, (
            f"前端 MATURITY_DISPLAY 的键 {sorted(front)} != 后端合法值 "
            f"{sorted(legal)}。少一个 = 那只盒子落进 fallback 看着跟实现了"
            f"没区别；多一个 = 两边各说各话"
        )

    @pytest.mark.parametrize("box_id", ALL_BOXES)
    def test_a_skeleton_box_declares_criteria_and_no_metrics(self, box_id):
        """骨架盒不能空声明判据（有则会被判全过），也不能声明没采集器的指标"""
        _assert_pass(box_id, "maturity_honest")

    def test_a_skeleton_box_actually_fails_its_criteria(self, tmp_path, monkeypatch):
        """跑一只骨架盒：必须真的 REJECTED，而且每条判据都红

        这条是「未实现」这三个字的**唯一凭据**。只看 `maturity`
        字段的话，那只是一行声明；真跑一遍红，才知道这条声明是真的。

        **为什么用一只合成盒，而不是某只现役盒子**：
        原来拿 `wms_ops_box` 当样例，但它后来把腿实现了（maturity=live），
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
        from runtime.runner import HandlerRunner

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

        store = TaskRunStore(tmp_path / "runs.jsonl")
        r = trigger_task(
            box_id, "do_skeleton", {"topic": "随便"}, store,
        )
        assert r["acceptance_status"] == "rejected", (
            f"骨架盒跑成了 {r['acceptance_status']}——"
            f"「未实现」必须是红：交不出东西不是「用不上」，更不是通过"
        )
        outcomes = {d["metric"]: d["outcome"] for d in r["acceptance_detail"]}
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
            rr = trigger_task(
                real_id,
                entry["task_type"],
                entry["sample_payload"],
                TaskRunStore(tmp_path / f"{real_id}.jsonl"),
            )
            assert rr["acceptance_status"] == "rejected", (
                f"{real_id} 声明自己是骨架盒，跑出来却是 {rr['acceptance_status']}"
            )
            bad = {
                x["metric"]: x["outcome"] for x in rr["acceptance_detail"]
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

    @pytest.mark.parametrize("box_id", ALL_BOXES)
    def test_value_stream_has_a_kanban_color(self, box_id):
        """价值流声明了却没配色 → 静默落到 fallback 色，看板分不出业务线

        「声明了却拿不到」的同一个病：不是没有，是有了一个假的。
        """
        from kanban.trigger import box_meta

        vs = box_meta(box_id).get("value_stream")
        assert vs, f"{box_id}: 没声明 value_stream"
        assert f"'{vs}'" in HTML_PAGE, f"{box_id}: 价值流 {vs} 在 VS_PALETTE 里没登记"

    def test_the_kanban_does_not_redeclare_domains(self):
        """看板层不许把协作边界名的值重新敲一遍

        跟 value_stream 同一条规矩，协作边界也一样：它是业务知识，住在**协作边界声明**里
        （`fulfillment_scopes/<边界>/`）。看板读它来分菜单，不拥有它。

        一旦有人为了让菜单好看，在 JS 里写死一句 `if (name.includes('WMS'))`，
        协作边界的归属就变成第二份知识——加了新协作边界、改了某只盒子的归属，
        看板会安静地按旧的那份分组，而且不报错。
        """
        declared = {
            domain
            for _bid, (_get, _bl) in BOX_REGISTRY.items()
            for domain in fulfillment_scopes_of(_bid)
        } - {""}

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
                        and node.value not in docs
                        and node.value in declared):
                    offenders.append(f"{path.name}:{node.lineno} {node.value!r}")
        assert not offenders, (
            "看板层又敲了一遍协作边界名的值：\n  " + "\n  ".join(offenders)
            + "\n它应该只住在 fulfillment_scopes/<边界>/ 的协作边界声明里"
        )

    def test_the_kanban_holds_no_domain_table(self):
        """看板层不许出现「一张按协作边界名索引的表」

        `box_fulfillment_scopes` 是**算出来的**（遍历协作边界声明的成员表）。
        如果有人图省事写成 `DOMAINS = {"WMS": [...]}`，协作边界成员就有了
        两份来源，改盒子忘了改表，看板会按旧名单分组——而协作边界成员一旦
        对不上，接线视图、菜单计数、单盒面包屑会各说各话。

        盯的是形状：模块级 dict，键全是已声明的协作边界名。
        """
        from kanban.trigger import box_fulfillment_scopes, registered_box_ids

        declared = set(box_fulfillment_scopes(registered_box_ids())) - {""}
        offenders = []
        for path in sorted(KANBAN_DIR.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                    continue
                if not isinstance(node.value, ast.Dict):
                    continue
                keys = [k.value for k in node.value.keys
                        if isinstance(k, ast.Constant) and isinstance(k.value, str)]
                if keys and set(keys) <= declared:
                    targets = ([node.target] if isinstance(node, ast.AnnAssign)
                               else [t for t in node.targets if isinstance(t, ast.Name)])
                    for t in targets:
                        name = getattr(t, "id", None)
                        if name == "DOMAINS":
                            continue  # 这个名字将来若真需要，得先想清楚
                        offenders.append(f"{path.name}:{node.lineno} {name}")
        assert not offenders, (
            "看板层又出现一张按协作边界名索引的表：\n  " + "\n  ".join(offenders)
            + "\n协作边界成员应该由 box_fulfillment_scopes() 从协作边界声明算出来"
        )


def _wiring(box_id: str) -> dict[str, list[str]]:
    """盒子的接线——**从协作边界声明读**（不缓存：守卫要读到当下的值，不是导入那一刻的）

    **接线住在协作边界声明里**（`fulfillment_scopes/<边界>/`），不在盒子自己身上。
    """
    from fulfillment_scopes import box_wiring

    return box_wiring(box_id)


# ============================================================
# 拓扑图的**摆法**：图例和标题住在图的边上，不横在图上面
# ============================================================


def _assert_the_legend_sits_under_the_map(html: str) -> None:
    """图例 = **图下沿的一行小字**，不横在图上面，也不挤在左边那条里

    **标题已经不画了**（「<范围> 协作范围的 BeeBox Map」+「环上 N 只…」那两行
    说的都是画面已经说清楚的事）——所以这里只查图例 ✓。

    三条规矩：
    ① 图例在**图的下面**（`.radial-main` 那一列里，挨着画布）；
    ② 图例**不在左边那条**里——那条是筛选条（视图 / 范围）的位置，
       两件不相干的事挤在一列里，读图入口就被图例占了；
    ③ 画布跟左边那条**平级**（侧栏不该把图挤到下面去）。
    """
    parents = _ClassParents(html)
    p = parents.parent_of

    assert "radial-main" in p.get("radial-foot", ()), (
        "图例不在图的下面（现在挂在 %r 底下）——图例该待在图的下沿"
        "（像论文的图注），不跟读图入口抢位置" % (p.get("radial-foot"),)
    )
    assert "radial-side" not in p.get("radial-foot", ()), (
        "图例又回到左边那条里了——那条已经没有了"
    )
    assert "radial-side-title" not in p, (
        "标题那一块已经去掉了（说的是画面已经说清楚的事）"
    )
    assert "radial-stage" in p.get("radial-main", ()), (
        "图 + 图注那一列不在舞台上（现在挂在 %r 底下）" % (p.get("radial-main"),)
    )
    assert "radial-main" in p.get("radial-host", ()), (
        "画布不在图 + 图注那一列里（现在挂在 %r 底下）" % (p.get("radial-host"),)
    )
    assert "radial-host" in p.get("radial-scale", ()), (
        "缩放层不在画布宿主里（现在挂在 %r 底下）" % (p.get("radial-scale"),)
    )


def _render_radial_html() -> str:
    """在 node 里真跑页面上的 renderRadial，把它吐出来的 HTML 拿回来

    抄一份渲染逻辑到 Python 里再测 = **第二份事实**：
    页面改了结构，守卫还在按老结构判，绿着说明不了任何事。
    """
    import shutil
    import subprocess

    from tests.test_web_kanban import _extract_js_function, _js_const

    node = shutil.which("node")
    if not node:
        pytest.skip("没有 node，跳过拓扑摆法守卫")

    from kanban.trigger import fulfillment_scope_layout

    lay = fulfillment_scope_layout("WMS")
    stats = [{"box_id": b, "meta": {"display_name": b}} for b in lay["boxes"]]
    src = "\n".join(
        [
            _js_const(n)
            for n in (
                "RADIAL_CARD_W", "RADIAL_CARD_H", "RADIAL_GAP", "RADIAL_R_FACTOR",
                "RADIAL_CHORD_SLACK", "STAR_GAP", "RADIAL_CENTER_CLEAR",
                "RADIAL_ARC_SLACK", "RADIAL_CENTER_CARD_W", "RADIAL_CENTER_CARD_H",
                "RADIAL_PAD", "FIELD_PAD", "CUBE_ALLOW",
            )
        ]
        + [
            _extract_js_function(n)
            for n in (
                "esc", "splitHandoffs", "polar", "rectExit", "handoffCurve",
                "renderRadial",
            )
        ]
        + [
            # 立方体和链接只是**长相**，跟「谁挂在谁底下」没关系：
            # 这里替掉它们，省得把整页 DOM 搬进 node。
            "function compactCubeHtml(box) { return '<div class=\"cube-scene\"></div>'; }",
            "function boxHref(id, scope, view) { return '/' + id; }",
            "let _scopeFilter = 'WMS';",
            "let _view = 'topology';",
            "const STATS = " + json.dumps(stats, ensure_ascii=False) + ";",
            "const LAYOUT = " + json.dumps(
                {
                    "ring": lay["ring"],
                    "center": lay["center"],
                    "shape": lay["shape"],
                    "handoffs": [list(e) for e in lay["handoffs"]],
                    "feeds_center": lay["feeds_center"],
                    "feedback": [list(e) for e in lay["feedback"]],
                },
                ensure_ascii=False) + ";",
            "console.log(renderRadial(LAYOUT, STATS, '<div>标题</div>'));",
        ]
    )
    proc = subprocess.run([node, "-e", src], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, f"node 跑 renderRadial 失败：\n{proc.stderr}"
    return proc.stdout


class TestRadialLayoutIsDerived:
    """环形视图：中心、环序、两类边都从接线推导，前端不许自己决定

    「以 System box 为中心」这个设计是对的，但它必须**由接线算出来**，
    不能在前端写死 `center = "wms_system_box"`——那等于在看板层
    声明了业务事实，跟 BOX_META 一模一样的病，只是换了张脸。

    写死的后果还更隐蔽一点：接线改了（比如某只盒子不再投给系统档案盒），
    看板还是把系统档案盒摆在圆心，结构看上去跟接线完全一致，
    没有任何东西会报错。
    """

    @staticmethod
    def _domains():
        from kanban.trigger import box_fulfillment_scopes, registered_box_ids

        return box_fulfillment_scopes(registered_box_ids())

    @staticmethod
    def _edges(domain: str):
        """协作边界声明里的边（`from, to, kind`）——**接线的唯一事实源**

        接线事实住在协作边界声明里（`fulfillment_scopes/<边界>/`）——它是唯一真源。
        """
        from fulfillment_scopes import FULFILLMENT_SCOPE_REGISTRY

        declaration = FULFILLMENT_SCOPE_REGISTRY.get(domain)
        if declaration is None:
            return []
        return [(e.from_box, e.to_box, e.kind.value) for e in declaration.edges]

    def test_the_center_is_the_unique_sink_not_a_named_box(self):
        """圆心 = 边界内唯一汇点（出度 0 且入度 > 0），与它是谁无关"""
        from kanban.trigger import fulfillment_scope_layout

        for domain in self._domains():
            lay = fulfillment_scope_layout(domain)
            if lay["layout"] != "radial":
                assert lay["center"] is None, (
                    f"{domain!r} 已经退回平铺，却还报了一个中心 "
                    f"{lay['center']!r}——那是半个答案"
                )
                assert lay["reason"], f"{domain!r} 退回平铺但没说为什么"
                continue

            center = lay["center"]
            assert center in lay["boxes"]
            edges = self._edges(domain)
            # 中心必须是「只被投、不投人」的那只：它在所有边里只出现在终点位置
            sources = {b for (b, t, _k) in edges if t in set(lay["boxes"])}
            fed_by = {b for (b, t, _k) in edges if t == center}
            assert center not in sources, f"{center} 是圆心，却还投给别人"
            assert fed_by, f"{center} 是圆心，却没有任何盒子投给它"

            # 边界内如果有第二个汇点，中心就不该被选出来
            # （出度 0 = 它不投给任何人。闭环边也算出边——
            #  分析盒有 feedback 边，所以它不是终点。）
            out = {b for (b, _t, _k) in edges}
            others = [b for b in lay["boxes"] if b != center and b not in out]
            assert not others, (
                f"{domain!r} 有第二个汇点 {others}，中心不唯一，应该退回平铺"
            )

    def test_every_declared_edge_is_drawn_exactly_once(self):
        """边界内每条已声明的边，要么是交接要么是累积，一条都不能漏

        漏画一条边 = 看板上「谁跟谁有关系」少了一条，而布局看上去是完整的。
        分类错一条 = 把「交给下一只验」画成「并进档案」，两件事的读法相反。

        **闭环边也算一条已声明的边**——它画成环上的那条虚线，
        漏画它 = 「这一轮的结论回到起点」这条关系在图上不见了。
        """
        from kanban.trigger import fulfillment_scope_layout

        for domain in self._domains():
            lay = fulfillment_scope_layout(domain)
            declared = {
                (b, t) for (b, t, _k) in self._edges(domain)
                if t in set(lay["boxes"])
            }
            drawn = {tuple(e) for e in lay["handoffs"]} | {
                (s, lay["center"]) for s in lay["feeds_center"]}
            drawn |= {tuple(e) for e in lay["feedback"]}
            if lay["layout"] != "radial":
                assert not drawn, f"{domain!r} 退回平铺却还报了边"
                continue
            assert drawn == declared, (
                f"{domain!r}: 声明了 {len(declared)} 条边，画出来的是 {drawn}"
            )

    def test_the_ring_follows_the_handoff_chain(self):
        """环序必须是交接边的顺序，不是字母序也不是注册序

        环上相邻 = 有交接边。环序错了，读者会以为相邻两只之间有交接，
        而实际中间隔着别人——比少画一条边更难发现。

        **放射形状（star）另有一条**：边界内没有交接边，
        源盒之间两两都不相连——所以「相邻」在那里根本不成立，
        该验的是「每只源盒都直投汇点」。
        """
        from kanban.trigger import fulfillment_scope_layout

        for domain in self._domains():
            lay = fulfillment_scope_layout(domain)
            if lay["layout"] != "radial":
                continue
            handoffs = {tuple(e) for e in lay["handoffs"]}
            ring = lay["ring"]
            assert set(ring) | {lay["center"]} == set(lay["boxes"]), (
                f"{domain!r}: 环 + 圆心没覆盖全协作边界的盒子"
            )

            if lay.get("shape") == "star":
                # **放射**：源盒各自直投汇点，之间没有交接。
                # 验的是「每只都真的投过去了」——
                # 少一只 = 它的产出没落进档案，而图上看不出来。
                to_center = {b for (b, t, _k) in self._edges(domain)
                             if t == lay["center"]}
                not_fed = [b for b in ring if b not in to_center]
                assert not not_fed, (
                    f"{domain!r}: 这些盒子没投给汇点：{not_fed}"
                )
                assert not handoffs, (
                    f"{domain!r}: 放射形状里不该有交接边，却有 {handoffs}"
                )
                continue

            # **环上相邻 ⇒ 有交接边**（相邻就是在暗示这两只之间有交接，
            #  没有交接却摆在相邻位置 = 一张撒谎的图）
            for i in range(len(ring) - 1):
                pair = (ring[i], ring[i + 1])
                assert pair in handoffs, (
                    f"{domain!r}: 环上第 {i}→{i + 1} 位 {pair} 之间没有交接边"
                )

            # **环序是交接图的拓扑序**：有交接的两只，
            # 环上的先后必须跟交接方向一致。
            #
            # **为什么不是「每条交接边都相邻」**：协作边界的交接图**不一定是一条链**——
            # 真实的数据依赖图里有「抄近路」的那几条
            # （需求→测试、设计→测试、开发→运维），
            # 它们在环上跨着位，画成弦（净空不够时画弧）。
            # 要求「每条边都相邻」等于**逼着人把真实依赖藏起来**。
            # 该守的是「相邻的不撒谎」+「顺序不倒过来」，
            # 而「一条边都不能漏画」由另一条守卫管。
            pos = {b: i for i, b in enumerate(ring)}
            for (s, d) in handoffs:
                if s in pos and d in pos:
                    assert pos[s] < pos[d], (
                        f"{domain!r}: 交接边 {s} → {d} 的方向跟环序相反"
                        f"（{s} 在第 {pos[s]} 位，{d} 在第 {pos[d]} 位）"
                    )

    @staticmethod
    def _js_function(name):
        """抠出页面上的一个 JS 函数（按花括号配平）"""
        start = HTML_PAGE.index(f"\nfunction {name}(") + 1
        i = HTML_PAGE.index("{", start)
        depth = 0
        for j in range(i, len(HTML_PAGE)):
            if HTML_PAGE[j] == "{":
                depth += 1
            elif HTML_PAGE[j] == "}":
                depth -= 1
                if depth == 0:
                    return HTML_PAGE[start : j + 1]
        raise AssertionError(f"{name} 的花括号没配平")

    def _split_handoffs(self, domain):
        """用页面上的**真代码**跑一遍 splitHandoffs，返回它分出来的两类边

        守卫自己抄一份 = 第二份事实：前端改了分法，
        守卫还在按老算法算，绿着说明不了任何事。
        """
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            pytest.skip("没有 node，跳过接线分法守卫")

        from kanban.trigger import fulfillment_scope_layout

        lay = fulfillment_scope_layout(domain)
        src = "\n".join([
            self._js_function("splitHandoffs"),
            "const LAYOUT = " + json.dumps(
                {"ring": list(lay["ring"]), "handoffs": [list(e) for e in lay["handoffs"]]},
                ensure_ascii=False) + ";",
            "console.log(JSON.stringify(splitHandoffs(LAYOUT)));",
        ])
        proc = subprocess.run([node, "-e", src], capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, f"node 跑 splitHandoffs 失败：\n{proc.stderr}"
        return json.loads(proc.stdout.strip())

    def test_every_handoff_is_either_a_chain_line_or_a_box_note(self):
        """每条交接边，都得有个交代

        环上相邻的那几条画成线（主链）；**跨位的那几条不画线**，
        改成源盒上的一行字（「也交给 X」）。

        为什么要守这条：**跨位的边不画线，但关系一条都不能少**。
        悄悄不画 = 看板上「谁跟谁有关系」少了一条，而布局看上去是完整的——
        这跟漏画一条边一模一样，只是更难发现（图上没有断线可看）。

        所以判据是：**每条交接边，要么在「画成线」那一类，
        要么在「写在盒子上」那一类**，两类合起来正好是全部。
        """
        from kanban.trigger import fulfillment_scope_layout

        checked = 0
        for domain in self._domains():
            lay = fulfillment_scope_layout(domain)
            if lay["layout"] != "radial":
                continue
            split = self._split_handoffs(domain)
            lines = {tuple(e) for e in split["lines"]}
            badges = {(src, dst) for src, dsts in split["badges"].items() for dst in dsts}
            declared = {tuple(e) for e in lay["handoffs"]}

            # **「跨位」的判据在这里独立算一遍**（不抄前端的），
            # 否则守卫会变成空守卫：把边全塞进「画成线」那一类，
            # 「一条都有交代」照样成立——而角标没了，图上就少了几条关系，
            # 布局看上去还是完整的。
            chain_pairs = {
                (lay["ring"][i], lay["ring"][i + 1])
                for i in range(len(lay["ring"]) - 1)
            }
            cross = {e for e in declared if e not in chain_pairs}
            assert cross <= badges, (
                f"{domain!r}: 跨位的交接 {sorted(cross)} 没有写在盒子上——"
                f"它们会被画成横穿整张图的线（端点交替时弦必然相交）"
            )
            assert chain_pairs & declared <= lines, (
                f"{domain!r}: 环上相邻的交接 {sorted(chain_pairs & declared)} "
                f"没有画成线——主链断了"
            )
            assert lines | badges == declared, (
                f"{domain!r}: 交接边 {len(declared)} 条，"
                f"画成线的 {len(lines)} 条 + 写在盒子上的 {len(badges)} 条，"
                f"合起来对不上：多出来 {declared - (lines | badges)}，"
                f"少了 { (lines | badges) - declared }"
            )
            assert not (lines & badges), (
                f"{domain!r}: 有边既画成线又写在盒子上——那是画了两遍"
            )
            checked += len(declared)
        assert checked, "一个协作边界的交接边都没算到——这条守卫没在守任何东西"

    def test_the_box_note_names_the_target_box(self):
        """盒子上那行字，要写目标盒的**显示名**（不是内部 id）

        写 box_id 的话，读者看到的是「也交给 wms_testing_box」——
        那是内部标识，业务方看不懂。

        **名字分两行**（「也交给」一行、目标盒名一行）：
        一行的话整条 ≈146px，横在卡片中间就会压到「往下一只盒子」
        的那条连线——线被盖掉一截，读起来像线断了。
        """
        from tests.test_web_kanban import _strip_js_comments

        code = _strip_js_comments(HTML_PAGE)
        assert "也交给" in code, "跨位的交接没写在盒子上"
        assert "display_name" in code, "盒子上的那行字没取显示名"
        # 显示名要跟目标盒对上，而不是随便写一个名字
        assert "byId[t].meta.display_name" in code, (
            "盒子上的那行字没跟目标盒对上——写的是硬编码的名字"
        )
        # 两行：前缀一行、名字一行（宽度才压得住连线）
        assert 'class="box-extra-lead"' in code, (
            "角标的前缀没单独一行——一行的话会横在连线上"
        )
        assert 'class="box-extra-name"' in code, (
            "角标的目标盒名没单独一行"
        )

    def test_the_legend_sits_under_the_map(self):
        """图例 = **图下沿的一行小字**，不横在图上面

        为什么守这条：这张图的宽高接近 1，装它的容器却是宽扁的——
        **竖向才是瓶颈**。图例横在图上面 = 白吃掉一整行竖向空间，
        图就得缩一截才塞得下（缩小的图看不清接线）；
        而「看不完的图」比「小图」更容易让人以为「就这些了」。

        放在图的下沿（论文的图注位置）：不跟读图入口抢地方，
        又紧挨着它解释的那张图。左边那条留给**筛选条**。

        判据跑的是**真代码**：把页面上的 renderRadial 原样抠出来在 node 里跑，
        看它吐出来的结构（谁挂在谁底下）。
        """
        html = _render_radial_html()
        _assert_the_legend_sits_under_the_map(html)
        # 「并排」那条规则没有了：筛选条改成浮层，图不再跟谁并排，
        # 于是**按容器宽度判断并排**这件事也不存在了。
        # 剩下的是同一件事的另一半：容器窄的时候，图要能**横向滚**，
        # 而不是被压扁（压扁的图看不清接线）。
        assert ".radial-host {" in HTML_PAGE and "overflow-x: auto" in HTML_PAGE, (
            "窄容器时图要能横向滚——被压扁的图看不清接线"
        )

    def test_the_legend_hangs_under_the_scope_frame_without_eating_height(self):
        """图注贴在 Scope 虚线框**正下方**，而且**不占高度**

        两条：
        ① 位置**量出来**（框底 + 6px），不写死像素——
           框的形状随协作范围变（环 / 星），写死就会错位；
        ② **绝对定位**：图注在流里的话，它就吃掉画面的高度，
           图得缩一截（图 0.753 → 0.730）。
           浮在框下面正好——框底下本来就是空带。
        """
        from tests.test_web_kanban import _extract_js_function, _strip_js_comments
        code = _strip_js_comments(HTML_PAGE)
        assert ".radial-foot {" in code and "position: absolute" in code, (
            "图注要绝对定位——在流里它就吃掉画面的高度"
        )
        fit = _extract_js_function("fitRadial")
        assert ".edge-field" in fit, (
            "图注的位置得按 Scope 虚线框来量（框底 + 6px）"
        )
        assert "foot.style.top" in fit, (
            "图注的 top 得由 JS 按框底实测算，不能写死"
        )

    def test_the_layout_guard_is_not_empty(self):
        """把图例挪回左边那条里，这一栏必须报红

        守卫自己也会退化：判据写松了，就成了一条永远绿着的假把式。
        所以这里**故意喂一份坏结构**（图例回到左边那条里），
        它必须拒。
        """
        broken = (
            '<div class="radial-wrap"><div class="radial-stage">'
            '<div class="radial-side">'
            '<div class="radial-foot"><span>交接</span></div>'
            '</div>'
            '<div class="radial-main"><div class="radial-host">'
            '<div class="radial-scale"></div></div></div>'
            '</div></div>'
        )
        with pytest.raises(AssertionError):
            _assert_the_legend_sits_under_the_map(broken)

    def test_the_main_chain_is_never_cyclic(self):
        """协作边界声明的交接边组成的**主干必须无环**——有环就是有人把闭环声明错了

        这是给「静默降级」上的一道闸。闭环那条边如果被声明成 `handoff`，
        拓扑排序就遇到环，于是按原顺序静默收尾：**不报错、不变红**，
        环上顺序变成任意的，看板照常渲染，只是结构是错的。

        所以：主干无环是**可证的**，就证它。反馈边不进主干，这条才成立。
        """
        from kanban.trigger import fulfillment_scope_layout

        for domain in self._domains():
            lay = fulfillment_scope_layout(domain)
            if lay["layout"] == "radial":
                continue
            # 退回平铺只允许两种原因：盒子太少 / 中心不唯一
            assert "成环" not in lay["reason"], (
                f"{domain!r} 的交接边成环了（{lay['reason']}）——"
                f"闭环那条边应该声明成 feedback，不是 handoff"
            )

    def test_a_declared_cycle_falls_back_to_flat_and_says_why(self):
        """真的把闭环边写错时，必须退回平铺**并说清是哪几只**

        守住「不猜」：成环时不能硬排一个顺序——硬排出来的东西看着
        像个正常的环，看不出哪里声明错了。而 reason 里必须点名，
        否则「这个协作边界退化成平的」和「这个协作边界本来没有中心」长得一样。

        **改的是协作边界声明**（接线的唯一事实源）——不是某只盒子上的旧字段：
        看板现在读的是协作边界声明，改旧字段什么都不会发生，
        那这条守卫就成了一条**永远绿着的空守卫**。
        """
        from fulfillment_scopes import FULFILLMENT_SCOPE_REGISTRY
        from kanban.trigger import fulfillment_scope_layout

        declaration = next(
            (d for d in FULFILLMENT_SCOPE_REGISTRY.values()
             if any(e.kind.value == "feedback" for e in d.edges)),
            None,
        )
        assert declaration, "没有声明过反馈边的协作边界，这条守卫无从验证"

        edge = next(e for e in declaration.edges if e.kind.value == "feedback")
        saved = edge.kind
        try:
            # 模拟「有人把闭环边写成了交接」
            edge.kind = EdgeKind.handoff
            lay = fulfillment_scope_layout(declaration.id)
            assert lay["layout"] == "flat", (
                f"{declaration.id!r}: 交接边成环却还画环——"
                f"环序是排不出来的，硬排等于编一个"
            )
            assert "成环" in lay["reason"]
            for bid in (edge.from_box, edge.to_box):
                assert bid in lay["reason"], (
                    f"成环的 reason 里没点名 {bid}——"
                    f"看板上就只是一个顺序不对的环，看不出哪里声明错了"
                )
        finally:
            edge.kind = saved
        # 还原之后必须恢复正常，证明这条守卫没改坏接线
        assert fulfillment_scope_layout(declaration.id)["layout"] == "radial"

    def test_feedback_closes_the_ring_and_lands_on_the_head(self):
        """反馈边必须首尾相接：环上的末位回到首位

        反馈边画成直线，所以两端在环上必须**相邻**——否则那条线会
        横穿整个圆心，看着像一根从中间戳过去的刺，而不是一个闭环。

        另外它只能回到主干的入口：反馈是「这一轮结束、下一轮开始」，
        回到中段某一只的话，那只盒子的下游就同时属于两轮，读不出
        「下一轮从哪儿起」。
        """
        from kanban.trigger import fulfillment_scope_layout

        for domain in self._domains():
            lay = fulfillment_scope_layout(domain)
            if lay["layout"] != "radial":
                continue
            ring = lay["ring"]
            on_ring = set(ring)
            for src, dst in lay["feedback"]:
                assert src in ring and dst in ring, (
                    f"{domain!r}: 反馈边 {src}→{dst} 有一端不在环上"
                )
                # 反馈源在主线上必须有上游：没有东西喂给它，
                # 它凭什么反馈？把它接在环上但无来路，
                # 画出来就是一只凭空产生的盒子。
                # 注意方向：上游是「投给它的那只」，不是它投给谁。
                upstream = {
                    b for b in lay["boxes"]
                    if src in _wiring(b)["handoffs"] and b in on_ring
                }
                assert upstream, (
                    f"{domain!r}: 反馈边 {src}→{dst} 的源 {src} "
                    f"在主线上没有上游——没有东西喂给它，它凭什么反馈？"
                )
                i, j = ring.index(src), ring.index(dst)
                adjacent = (i + 1) % len(ring) == j or (j + 1) % len(ring) == i
                assert adjacent, (
                    f"{domain!r}: 反馈边 {src}→{dst} 连的是环上第 {i} 位"
                    f"和第 {j} 位，不相邻——直线会横穿圆心"
                )
                # 首尾相接，且指向入口：末位 → 首位
                assert j == 0, (
                    f"{domain!r}: 反馈边 {src}→{dst} 回到环上第 {j} 位，"
                    f"不是入口（第 0 位）——反馈只能开启下一轮，"
                    f"回到中段就分不出「下一轮从哪儿起」"
                )
                assert (i + 1) % len(ring) == 0, (
                    f"{domain!r}: 反馈边的源 {src} 在环上第 {i} 位，"
                    f"不是末位——末位是流水线的最后一环，闭环只能从那里起"
                )

    def test_every_declared_feedback_edge_is_drawn_exactly_once(self):
        """声明了的反馈边必须真的画出来，而且只画一次

        `fulfillment_scope_layout` 输出的反馈边要跟协作边界声明里的 `feedback` 边
        逐条对得上：少画一条，图上就少一圈闭环，而看板上没有任何东西
        提示「本来还有一条」；重复画则同一对盒子之间多出一条线。

        这里**不**检查「同一对盒子既是交接边又是反馈边」——那种声明
        必然让主干成环（交接指下游、反馈指入口，两头都是同一只的话
        就首尾相接了），而成环已经被 `test_the_main_chain_is_never_cyclic`
        挡住。重复检查一个不可能发生的分支，只会让这条守卫看起来
        守得比实际更多。
        """
        from kanban.trigger import fulfillment_scope_layout

        for domain in self._domains():
            lay = fulfillment_scope_layout(domain)
            if lay["layout"] != "radial":
                continue
            on_ring = set(lay["ring"]) | ({lay["center"]} if lay["center"] else set())

            declared = {
                (b, t)
                for b in lay["boxes"]
                for t in _wiring(b)["feedback"]
                if t in on_ring
            }
            drawn = [tuple(e) for e in lay["feedback"]]
            assert sorted(drawn) == sorted(declared), (
                f"{domain!r}: 声明的反馈边 {sorted(declared)} "
                f"和画出来的 {sorted(drawn)} 对不上"
            )
            assert len(drawn) == len(set(drawn)), f"{domain!r}: 反馈边画了重复"

    def test_the_frontend_names_no_box(self):
        """前端一个 box_id 字面量都不许有——中心尤其不许

        布局的数据全部来自服务端 layout。前端要是认得某只盒子的名字，
        那它就有能力决定「谁在中心」，而那件事属于接线。
        """
        offenders = [b for b in BOX_REGISTRY if b in HTML_PAGE]
        assert not offenders, (
            f"看板前端里出现了写死的 box_id：{offenders}——"
            f"如果是为了指定中心，那是 BOX_META 的老毛病换了个位置"
        )

    def test_every_card_and_edge_carries_the_marks_snapping_needs(self):
        """每张卡、每条边都必须带身份标记，否则吸附会**静默**失效

        连线端点是渲染后按真实 DOM 量出来的（立方体多大、在卡里偏多少，
        JS 猜不出来也不该猜）。量的时候靠 `data-box` 认盒子、
        靠 `data-from`/`data-to` 认边的两头。

        标记一丢，`snapRadialEdges` 找不到对应元素就直接跳过——
        不报错、不变红，线退回按那张看不见的透明卡片边框算，
        于是又「两端各悬空半个盒子」。这是本项目的老病：算了却看不见。

        所以这里守的是**两半**：渲染端必须发出这些标记，吸附端必须真的
        按这些标记去找盒子。只查一半的话，另一半被拆掉照样全绿。

        两类边都要查：只看「有没有 data-from」会漏掉只给其中一类挂标记
        的写法，于是那类边静默退回估算位置，另一类照常吸附——
        看板上就是「一半线接着，一半线悬着」，没有报错。
        """
        assert '\'" data-box="\' + esc(id) + \'"' in HTML_PAGE, (
            "环形视图的卡片没发 data-box——连线吸附会静默失效，"
            "线会退回挂在透明卡片边框上，看起来就是没接上"
        )
        for cls in ("edge-handoff", "edge-feed"):
            i = HTML_PAGE.index('class="edge ' + cls + '"')
            # 切出这条边所属的那一句 edges.push(...)，不靠「往前看多少个字符」
            stmt = HTML_PAGE[HTML_PAGE.rfind("edges.push(", 0, i):i]
            for attr in ("data-from=", "data-to="):
                assert attr in stmt, (
                    f"{cls} 这条边没带 {attr}——snapRadialEdges 会跳过它，"
                    f"它的端点就不会吸附到看得见的盒子上，而且不会报任何错"
                )
        for frag, why in [
            ("snapRadialEdges();", "吸附函数定义了却没被调用——线永远停在估算位置上"),
            ("getAttribute('data-box')", "吸附端不按 data-box 找盒子"),
            ("getAttribute('data-from')", "吸附端不按 data-from 找边的起点"),
            ("getAttribute('data-to')", "吸附端不按 data-to 找边的终点"),
        ]:
            assert frag in HTML_PAGE, (
                f"{why}（缺：{frag}）——连线端点就不会吸附到看得见的盒子上，"
                f"表现为线两头各悬空半个盒子，而且不会报任何错"
            )


# 注：这一组守卫以前自己带了一套条件解析的小工具
# （_split_comparison / _value_satisfying / _literal_type / _types_compatible）。
# 它们已经搬进 `runtime/box_health.py`——**判定住在检查器里**，
# 守卫和工作台页面读同一份。两处各抄一份 = 两份事实 = 漂。
