"""tests.test_new_box_scaffold - 脚手架生成的盒子必须真的过真守卫

**为什么这条守卫不是「抄一份检查项」**：抄的那份必然漂。
这里**调用真守卫**——`tests/test_box_standard.py` 里的那些方法
本来就是按 `box_id` 参数化的，传新盒子的 id 进去就行；
`tests/test_docs_match_code.py` 的条数解析也直接拿来用。

**为什么值得这么较真**：脚手架的全部价值就是
「接入一只新盒子只写业务，不写样板」。它值不值这个钱，
取决于它生成的盒子**是不是真的合规**——不是「看起来像」。

**不许真的往仓里写**：盒子生成在临时目录，靠给 `boxes.__path__`
加一条临时路径让它能被 import（不动真的 `boxes/` 目录，
也不碰 `boxes/enabled.py`）。
"""

from __future__ import annotations

import argparse
import ast
import importlib
import pathlib
import runpy
import shutil
import sys
import tomllib

import pytest

from bootstrap import build_registry, catalog, registry
from runtime.catalog import BoxCatalog
from scripts.new_box import (
    apply_registration,
    build_spec,
    main,
    parse_box_id,
    render,
    write_box,
)
from tests.conftest import requires_checkout
from tests.pg_support import clean_db, pg_database  # noqa: F401

REPO = pathlib.Path(__file__).resolve().parent.parent


def _spec(box_id: str = "fixture_probe_box"):
    """按脚手架的**真实入口**造一份 spec（不手搓字段）"""
    return build_spec(argparse.Namespace(
        box_id=box_id,
        display_name="脚手架样例盒",
        value_stream="Software Delivery",
        role="样例盒的履约",
        description="脚手架自测用的一只盒子",
    ))


@pytest.fixture()
def generated_package(tmp_path, monkeypatch):
    """临时扩展 boxes 包路径，每次都从当前用例生成的文件导入。"""
    import boxes

    monkeypatch.setattr(
        boxes, "__path__", [*boxes.__path__, str(tmp_path / "boxes")],
    )
    yield
    for path in (tmp_path / "boxes").glob("*/"):
        prefix = f"boxes.{path.name}"
        for name in list(sys.modules):
            if name == prefix or name.startswith(prefix + "."):
                del sys.modules[name]
        if hasattr(boxes, path.name):
            delattr(boxes, path.name)


@pytest.fixture()
def scaffolded(tmp_path, generated_package):
    """在临时目录创建盒子，调用实际的统一注册入口。"""
    spec = _spec()
    write_box(spec, tmp_path / "boxes")
    module = importlib.import_module(f"boxes.{spec.module}")
    assert spec.box_id not in registry
    registry.register(module)
    try:
        yield spec
    finally:
        registry._entries.pop(spec.box_id)


class TestTheScaffoldedBoxPassesTheRealGuards:
    """**调用真守卫**，不抄一份检查项"""

    def test_it_passes_the_declaration_guards(self, scaffolded):
        from tests.test_box_standard import TestDeclarationCoherence

        guard = TestDeclarationCoherence()
        guard.test_task_schemas_exist_and_beelines_are_pinned(scaffolded.box_id)
        guard.test_every_acceptance_metric_has_a_value_in_result(scaffolded.box_id)
        guard.test_beeline_only_names_schemas_the_box_declares(scaffolded.box_id)

        # manifest 里也得指向同一个产出 schema
        # （标准里那条守卫是写死在需求盒上的，所以这里对**新盒子**自己查一遍）
        definition = registry[scaffolded.box_id].definition
        assert catalog.box_manifest(scaffolded.box_id)["produces"]["schema"] \
            == definition.result.result_schema

    def test_it_passes_the_exception_guards(self, scaffolded):
        from tests.test_box_standard import TestExceptionConditionsAreReachable

        guard = TestExceptionConditionsAreReachable()
        guard.test_condition_names_a_field_the_result_can_carry(scaffolded.box_id)
        guard.test_every_condition_part_can_actually_be_read(scaffolded.box_id)
        guard.test_every_condition_can_actually_fire(scaffolded.box_id)
        guard.test_condition_value_type_matches_the_field_type(scaffolded.box_id)

    def test_it_passes_the_skeleton_guards(self, scaffolded):
        from tests.test_box_standard import TestSkeletonIsHonest

        guard = TestSkeletonIsHonest()
        guard.test_every_box_declares_a_maturity_it_actually_has(scaffolded.box_id)
        guard.test_a_skeleton_box_declares_criteria_and_no_metrics(scaffolded.box_id)

    def test_its_example_payload_is_really_submittable(self, scaffolded):
        from tests.test_box_standard import TestExamplePayloadsAreSubmittable

        TestExamplePayloadsAreSubmittable().test_the_example_payload_satisfies_the_task_schema(
            scaffolded.box_id,
        )

    def test_the_kanban_still_accepts_it(self, scaffolded):
        """新盒子注册后，清单和体检台都应提供声明的产物视图，执行器也应可用。"""
        from tests.test_box_standard import (
            TestArtifactView,
            TestManifest,
            TestRegistryCoverage,
        )

        TestArtifactView().test_manifest_and_workshop_expose_the_declared_artifact_view()
        TestManifest().test_manifest_covers_all_five_components(scaffolded.box_id)
        TestRegistryCoverage().test_every_registered_box_has_a_runner()

    def test_its_readme_counts_match_its_definition(self, scaffolded, tmp_path):
        """盒子 README 里写的条数必须等于实际的条数

        **复用文档守卫自己的解析器**（`COUNT_PHRASE` / `_COUNT_KIND`）——
        抄一份解析规则，必然跟真的那份漂。
        """
        from tests.test_docs_match_code import _COUNT_KIND, COUNT_PHRASE

        definition = registry[scaffolded.box_id].definition
        acc_n = len(definition.result.acceptance)
        exc_n = len(definition.result.exceptions or [])
        allowed = {0: {acc_n}, 1: {exc_n}}

        readme = (tmp_path / "boxes" / scaffolded.module / "README.md").read_text(
            encoding="utf-8",
        )
        bad = []
        for lineno, line in enumerate(readme.splitlines(), 1):
            for number, word in COUNT_PHRASE.findall(line):
                kind = _COUNT_KIND.get(word.lower().strip())
                if kind is None:
                    continue
                if int(number) not in allowed[kind]:
                    bad.append(f"第 {lineno} 行：「{number} {word}」")
        assert not bad, (
            f"盒子 README 的条数对不上（实际 {acc_n} 条判据 / {exc_n} 条例外）：{bad}"
        )


class TestTheScaffoldedBoxIsHonestlyRed:
    def test_it_really_fails_its_criteria(self, scaffolded, clean_db, tmp_path):  # noqa: F811
        """骨架盒必须**真的红**

        「未实现」这三个字的唯一凭据是跑一遍红。
        只看 `maturity` 字段的话，那只是一行声明。
        """
        from kanban.trigger import resolve_box_binding, trigger_task_direct
        from runtime.persistence import ContentAddressedStore, RuntimeReadModel
        from runtime.service import RuntimeService

        entry = catalog.list_task_entries(scaffolded.box_id)[0]
        service = RuntimeService(
            clean_db, resolve_box_binding, ContentAddressedStore(tmp_path / "cas")
        )
        result = trigger_task_direct(
            biz_source="human",
            biz_type="probe_job",
            biz_id="PROBE-1",
            task_type="probe_job",
            task_name="骨架盒验证",
            task_content="骨架盒验证",
            box_id=scaffolded.box_id,
            box_task=entry["task_type"],
            payload=entry["sample_payload"],
            execute=True,
            service=service,
        )
        record = RuntimeReadModel(
            service.database, service.artifact_store
        ).get_order_record(result["order"]["order_id"])
        assert record["acceptance_status"] == "rejected", (
            f"骨架盒跑成了 {record['acceptance_status']}——"
            "「交不出东西」不是「用不上」，更不是通过"
        )
        outcomes = {
            d["metric"]: d["outcome"] for d in record["acceptance_detail"]
        }
        assert outcomes and all(v == "failed" for v in outcomes.values()), (
            f"骨架盒不该有判据通过或被判不适用：{outcomes}"
        )


class TestANewBoxGoesThroughTheAssembler:
    """**新盒子必须走装配器**——这条靠脚手架保证，不靠人记着

    以前新盒子是**手抄一份样板**：抄错了就得到一只
    「看起来注册了、其实哪儿都不对」的盒子——判据读不到字段、
    例外永远不触发、op 的数据来源指了个不存在的 op，
    而这一切要等履约跑起来才炸（或者更糟——永远不炸）。

    现在盒子只提供**声明 + 组件链**，由 `core/internal/assembly.py` 的装配器
    组装并当场校验。所以「新盒子走新路径」不是纪律，是**脚手架的输出**。
    """

    def test_the_generated_box_declares_rather_than_hand_writes(self, tmp_path):
        spec = _spec()
        write_box(spec, tmp_path / "boxes")
        src = (tmp_path / "boxes" / spec.module / "beebox.py").read_text(
            encoding="utf-8",
        )
        assert "BoxDeclaration(" in src, "生成的盒子没有用 BoxDeclaration 声明"
        assert "BeeBoxDefinition(" not in src, (
            "生成的盒子不该手写 BeeBoxDefinition——"
            "手写的那份不会被装配器校验"
        )

    def test_the_generated_beeline_is_a_component_chain(self, tmp_path):
        spec = _spec()
        write_box(spec, tmp_path / "boxes")
        src = (tmp_path / "boxes" / spec.module / "beeline.py").read_text(
            encoding="utf-8",
        )
        assert "Component(" in src, "生成的作业路线该是组件链"
        assert "Operation(" not in src, (
            "生成的作业路线不该手写 Operation——"
            "手写的那份不会被装配器校验"
        )

    def test_the_generated_package_actually_assembles(self, tmp_path):
        spec = _spec()
        write_box(spec, tmp_path / "boxes")
        src = (tmp_path / "boxes" / spec.module / "beebox.py").read_text(
            encoding="utf-8",
        )
        assert "assemble(" in src, "生成的盒子没有调用装配器"

    def test_the_generated_box_really_assembles(self, scaffolded):
        """**装得出来**——而且装配器真的验了东西

        这一条是前面几条的**结果**：装配在 import 时发生，
        装不上就是 import 就炸。所以「装得上」= 声明 + 组件链 + 实现表
        三者自洽。
        """
        module = importlib.import_module(f"boxes.{scaffolded.module}")
        report = module.BOX.report
        assert report.checks, "装配报告是空的 = 什么都没验"
        assert report.op_count == 3, f"跳数不对：{report.op_count}"
        assert report.schema_count == 4, f"schema 数不对：{report.schema_count}"

    def test_the_assembled_beeline_matches_the_declared_components(self, scaffolded):
        """装出来的作业路线 == 声明的组件链（不多不少、顺序不变）"""
        module = importlib.import_module(f"boxes.{scaffolded.module}")
        declared = [c.op_id for c in module.beeline.COMPONENTS]
        assembled = [op.op_id for op in module.BOX.beeline.operations]
        assert assembled == declared, (
            f"装出来的作业路线跟组件链不一致：{assembled} vs {declared}"
        )

    def test_the_assembled_definition_matches_the_declaration(self, scaffolded):
        """装出来的声明 == 声明里写的东西（不多不少）"""
        module = importlib.import_module(f"boxes.{scaffolded.module}")
        declaration = module.beebox.DECLARATION
        definition = module.BOX.definition
        assert definition.id == declaration.id
        assert definition.result.result_schema == declaration.result_schema
        assert len(definition.result.acceptance) == len(declaration.acceptance)
        assert len(definition.result.exceptions) == len(declaration.exceptions)
        assert definition.task[0].task_schema == declaration.task_schema
        assert definition.task[0].beeline_id == declaration.beeline_id

    def test_the_generated_readme_scale_numbers_match_the_box(self, scaffolded, tmp_path):
        """生成的 README 里的规模数字必须等于实际

        **复用文档守卫自己的正则**（`_HOPS_RE` / `_OPS_RE` / `_SCHEMA_RE`）——
        抄一份必然漂：文档守卫改了正则，这里就成了一条永远绿的空话。

        """
        from tests.test_docs_match_code import _HOPS_RE, _OPS_RE, _SCHEMA_RE

        module = importlib.import_module(f"boxes.{scaffolded.module}")
        ops_n = len(module.BOX.beeline.operations)
        schemas_n = len(module.BOX.definition.schemas)
        allowed = {"跳": {ops_n}, "op": {ops_n}, "schema": {schemas_n}}
        patterns = (("跳", _HOPS_RE), ("op", _OPS_RE), ("schema", _SCHEMA_RE))

        readme = (
            tmp_path / "boxes" / scaffolded.module / "README.md"
        ).read_text(encoding="utf-8")

        bad = []
        for lineno, line in enumerate(readme.splitlines(), 1):
            for kind, pattern in patterns:
                for number in pattern.findall(line):
                    if int(number) not in allowed[kind]:
                        bad.append(f"第 {lineno} 行：「{number}」（{kind}）")
        assert not bad, (
            f"生成的 README 的规模数字对不上"
            f"（实际 {ops_n} 跳 / {ops_n} 个 op / {schemas_n} 个 schema）：{bad}"
        )


class TestTheScaffoldItself:
    def test_it_refuses_to_overwrite_a_delivered_box(self, tmp_path):
        """**不许冲掉已交付的盒子**——那比没有脚手架更糟"""
        spec = _spec()
        write_box(spec, tmp_path / "boxes")
        with pytest.raises(SystemExit, match="已经存在"):
            write_box(spec, tmp_path / "boxes")

    def test_box_id_must_follow_the_convention(self):
        """box_id 不合约定就当场说清楚，不生成半只盒子"""
        for bad in ["Wms_Box", "wms-probe-box", "wmsprobe", "", "1wms_box",
                    "class_box", "part_1_box", "part__box"]:
            with pytest.raises(ValueError):
                parse_box_id(bad)

    def test_integrations_are_optional(self, tmp_path):
        spec = _spec()
        assert set(render(spec)) == {
            "__init__.py", "README.md", "beebox.py", "contract.py", "beeline.py",
            "internal/__init__.py", "internal/handlers.py",
            "internal/schemas.py", "internal/measure.py",
        }
        assert main([spec.box_id, "--integrations", "--out", str(tmp_path)]) == 0
        assert (tmp_path / spec.module / "integrations" / "__init__.py").is_file()

    def test_metadata_is_preserved_in_python_and_markdown(self, tmp_path, generated_package):
        spec = _spec()
        spec.description = '在 "验收" 中使用 __MODULE__ 和 \\sku\n多行描述'
        write_box(spec, tmp_path / "boxes")
        package = importlib.import_module(f"boxes.{spec.module}")
        assert package.BOX.contract.task[0].trigger == spec.description
        readme = tmp_path / "boxes" / spec.module / "README.md"
        assert spec.description in readme.read_text(encoding="utf-8")

    def test_the_names_are_derived_not_hand_written(self):
        """模块名 / op 前缀 / schema id 全部**推导**出来

        推导 = 唯一：不存在「盒子叫 A、op 叫 B」这种要人记的对应关系。
        """
        module, prefix = parse_box_id("wms_picking_box")
        assert module == "wms_picking"
        assert prefix == "picking"

        spec = _spec("wms_picking_box")
        assert spec.schema_input == "schema_wms_picking_input"
        assert spec.schema_output == "schema_wms_picking_output"
        assert spec.beeline_id == "beeline_wms_picking_v1"
        assert spec.op_intake == "picking_intake"
        assert spec.op_work == "picking_work"
        assert spec.op_packager == "picking_packager"
        assert spec.metric_ok == "picking_ok"

    def test_the_generated_box_imports_no_other_box(self, tmp_path):
        """盒子之间不许互相 import（`tests/test_layering.py` 管着这条）"""
        spec = _spec()
        write_box(spec, tmp_path / "boxes")
        box_dir = tmp_path / "boxes" / spec.module

        offenders = []
        for path in sorted(box_dir.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module \
                        and node.module.startswith("boxes."):
                    target = node.module.split(".")[1]
                    if target != spec.module:
                        offenders.append(f"{path.name} → {node.module}")
        assert not offenders, f"生成的盒子 import 了别家盒子：{offenders}"

    def test_the_generated_box_never_writes_into_core(self, tmp_path):
        """生成的盒子只许**从** core 导入，不许**往** core 里写

        业务知识住在盒子里；`core/` 是内核。
        """
        spec = _spec()
        write_box(spec, tmp_path / "boxes")
        box_dir = tmp_path / "boxes" / spec.module

        # 只许导入 core 的**模型与协议**（数据形状 / 装配协议），不许别的
        allowed_core = {"core.beebox", "core.beeline", "core.contract"}
        imported: set[str] = set()
        writes = []
        for path in sorted(box_dir.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    if node.module == "core":
                        assert {n.name for n in node.names} <= {"BeeBox", "Beeline", "Contract", "assemble", "metrics"}
                    if node.module.startswith("core."):
                        imported.add(node.module)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                        and node.func.id == "open":
                    writes.append(f"{path.name}: open(...)")
        assert imported <= allowed_core, (
            f"生成的盒子 import 了 core 里不该进盒子的东西：{sorted(imported - allowed_core)}"
        )
        assert not writes, f"生成的盒子里有写文件的动作：{writes}"


class TestTheGeneratedBoxDeclaresNoWiringOfItsOwn:
    """生成出来的盒子**不声明与其他盒子的固定依赖**

    盒子在任务编排层面是原子履约单元；谁承接、先后由任务的
    `task_item` 图（`beebox_id` / `pre_item`）决定，不在盒子身上。
    """

    def test_the_generated_box_declares_no_wiring_of_its_own(self):
        spec = _spec("qa_probe_box")
        out = render(spec)

        text = out["beebox.py"]
        assert "feeds_into" not in text
        assert "feedback_into" not in text
        assert "placement" not in text


@requires_checkout
class TestTheRegistrationInsertion:
    """只在仓库副本上插入，检验当前工作树中的注册方式。"""

    def _copies(self, tmp_path):
        paths = (REPO / "boxes" / "enabled.py", REPO / "README.md", REPO / "pyproject.toml")
        return tuple(shutil.copyfile(path, tmp_path / path.name) for path in paths)

    def test_first_box_starts_an_empty_catalog(self, tmp_path):
        enabled, readme, pyproject = self._copies(tmp_path)
        enabled.write_text("ENABLED_BOXES = ()\n", encoding="utf-8")
        header = "  | 目录 | box_id | 判据 | 例外 | 状态 |\n  |---|---|---|---|---|\n"
        readme.write_text(header + "\n下一节\n", encoding="utf-8")
        spec = _spec()
        apply_registration(
            spec, enabled_path=enabled, readme_path=readme, pyproject_path=pyproject
        )
        assert runpy.run_path(str(enabled))["ENABLED_BOXES"] == (spec.module,)
        assert readme.read_text(encoding="utf-8") == (
            header + f"  | [`{spec.module}/`](boxes/{spec.module}/README.md) | "
            f"`{spec.box_id}` | 1 | 1 | skeleton |\n\n下一节\n"
        )

    def test_the_inserted_file_still_parses(self, tmp_path):
        spec = _spec()
        enabled_copy, readme_copy, pyproject_copy = self._copies(tmp_path)
        apply_registration(
            spec,
            enabled_path=enabled_copy,
            readme_path=readme_copy,
            pyproject_path=pyproject_copy,
        )

        # **插错位置 = 语法错误 = 注册表挂掉 = 整个看板起不来**
        ast.parse(enabled_copy.read_text(encoding="utf-8"))

    def test_it_never_writes_into_the_real_repo(self, tmp_path):
        """跑这段插入**不许碰真的仓文件**

        这三个都是真仓文件。守卫要在副本上跑——
        否则每跑一次测试，仓里就多一行 `boxes.<新盒子>`。
        """
        spec = _spec()
        enabled_copy, readme_copy, pyproject_copy = self._copies(tmp_path)
        before = {
            p: p.read_text(encoding="utf-8")
            for p in (
                REPO / "boxes" / "enabled.py",
                REPO / "README.md",
                REPO / "pyproject.toml",
            )
        }
        apply_registration(
            spec,
            enabled_path=enabled_copy,
            readme_path=readme_copy,
            pyproject_path=pyproject_copy,
        )
        for path, text in before.items():
            assert path.read_text(encoding="utf-8") == text, (
                f"{path.name} 被这段插入改了——它必须是副本上的实验"
            )

    @pytest.mark.parametrize("integrations", [True, False])
    def test_the_packaging_list_gets_the_new_package(self, tmp_path, integrations):
        spec = _spec()
        spec.integrations = integrations
        enabled_copy, readme_copy, pyproject_copy = self._copies(tmp_path)
        apply_registration(
            spec,
            enabled_path=enabled_copy,
            readme_path=readme_copy,
            pyproject_path=pyproject_copy,
        )
        settings = tomllib.loads(pyproject_copy.read_text(encoding="utf-8"))
        packages = settings["tool"]["setuptools"]["packages"]
        assert f"boxes.{spec.module}" in packages
        assert f"boxes.{spec.module}.internal" in packages
        assert (f"boxes.{spec.module}.integrations" in packages) == integrations
        assert spec.box_id in readme_copy.read_text(encoding="utf-8")

    def test_auto_registration_resolves_a_complete_box(self, tmp_path, generated_package):
        """加载注册后的启用清单，确认冻结的插件、度量和执行器都属于生成的盒子。"""
        spec = _spec()
        write_box(spec, tmp_path / "boxes")
        enabled_copy, readme_copy, pyproject_copy = self._copies(tmp_path)
        apply_registration(
            spec,
            enabled_path=enabled_copy,
            readme_path=readme_copy,
            pyproject_path=pyproject_copy,
        )
        local = build_registry(runpy.run_path(str(enabled_copy))["ENABLED_BOXES"])
        package = importlib.import_module(f"boxes.{spec.module}")
        binding = local.resolve_box_binding(spec.box_id, spec.task_type)
        assert binding.definition is package.BOX.definition
        assert binding.beeline is package.BOX.beeline
        assert binding.plugin_context is package.BOX.plugin_context
        assert local[spec.box_id].computers == package.COMPUTERS
        assert binding.runner.handlers == package.BOX.handlers
        assert binding.runner.run(spec.op_intake, {"subject_ref": "PROBE-1"})["plan"] == "处理 PROBE-1"
        assert spec.box_id not in registry

    def test_cli_registers_multiple_boxes_without_name_collisions(self, tmp_path, generated_package, monkeypatch):
        from scripts import new_box

        enabled_copy, readme_copy, pyproject_copy = self._copies(tmp_path)
        monkeypatch.setattr(new_box, "BOXES_DIR", tmp_path / "boxes")
        monkeypatch.setattr(new_box, "ENABLED_PATH", enabled_copy)
        monkeypatch.setattr(new_box, "ROOT_README", readme_copy)
        monkeypatch.setattr(new_box, "PYPROJECT_PATH", pyproject_copy)

        assert main(["register_box_box", "--integrations", "--apply"]) == 0
        assert main(["box_meta_box", "--apply"]) == 0
        local = build_registry(runpy.run_path(str(enabled_copy))["ENABLED_BOXES"])
        assert {"register_box_box", "box_meta_box"} <= set(local)
        assert callable(local.register)
        assert BoxCatalog(local).box_meta("box_meta_box")["display_name"] == "Box Meta Box"

    def test_it_refuses_to_register_twice(self, tmp_path):
        spec = _spec()
        enabled_copy, readme_copy, pyproject_copy = self._copies(tmp_path)
        apply_registration(
            spec,
            enabled_path=enabled_copy,
            readme_path=readme_copy,
            pyproject_path=pyproject_copy,
        )
        with pytest.raises(SystemExit, match="已经注册过"):
            apply_registration(
                spec,
                enabled_path=enabled_copy,
                readme_path=readme_copy,
                pyproject_path=pyproject_copy,
            )


def test_box_name_cannot_shadow_the_enable_list():
    with pytest.raises(ValueError, match="enabled"):
        parse_box_id("enabled_box")
