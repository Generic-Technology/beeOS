"""生成按统一入口注册的业务 BeeBox。

beebox.py 用 assemble() 校验契约、路线和实现，包对外提供 BOX 和 COMPUTERS。
骨架盒声明验收判据，业务未实现前执行结果应被拒绝。

用法：
    python scripts/new_box.py picking_box --out /tmp/boxes
    python scripts/new_box.py picking_box --apply --integrations
"""

from __future__ import annotations

import argparse
import ast
import json
import keyword
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

BOXES_DIR = REPO_ROOT / "boxes"
ENABLED_PATH = BOXES_DIR / "enabled.py"
ROOT_README = REPO_ROOT / "README.md"
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"


@dataclass
class BoxSpec:
    """一只新盒子的「身份 + 骨架参数」

    **这些名字全是机械推导的**：从 box_id 推出模块名、op 前缀、schema id。
    推导是为了**唯一**：同一只盒子只有一个名字，不靠人记两套。
    """

    box_id: str
    module: str
    prefix: str
    const: str
    display_name: str
    value_stream: str
    role: str
    description: str

    # op / schema / 判据的名字
    op_intake: str = field(init=False)
    op_work: str = field(init=False)
    op_packager: str = field(init=False)
    schema_input: str = field(init=False)
    schema_plan: str = field(init=False)
    schema_observation: str = field(init=False)
    schema_output: str = field(init=False)
    metric_ok: str = field(init=False)
    task_type: str = field(init=False)
    beeline_id: str = field(init=False)
    beeline_version: int = 1
    integrations: bool = False

    def __post_init__(self) -> None:
        self.op_intake = f"{self.prefix}_intake"
        self.op_work = f"{self.prefix}_work"
        self.op_packager = f"{self.prefix}_packager"
        self.schema_input = f"schema_{self.module}_input"
        self.schema_plan = f"schema_{self.module}_plan"
        self.schema_observation = f"schema_{self.module}_observation"
        self.schema_output = f"schema_{self.module}_output"
        self.metric_ok = f"{self.prefix}_ok"
        self.task_type = f"run_{self.prefix}"
        self.beeline_id = f"beeline_{self.module}_v{self.beeline_version}"


def parse_box_id(box_id: str) -> tuple[str, str]:
    """box_id → (模块名, op 前缀)

    **为什么这么推**：模块名 = box_id 去掉 `_box` 后缀，op 前缀 = 模块名最后一段。
    例如 `picking_box` → (`picking`, `picking`)。

    推导出来的好处是**唯一**：不存在「盒子叫 A、op 叫 B」这种要人记的对应关系。
    """
    box_id = box_id.strip()
    if not box_id:
        raise ValueError("box_id 不能为空")
    if not re.fullmatch(r"[a-z][a-z0-9_]*", box_id):
        raise ValueError(
            f"box_id {box_id!r} 不合法：只许小写字母、数字、下划线，且以字母开头"
        )
    if not box_id.endswith("_box"):
        raise ValueError(
            f"box_id {box_id!r} 不合法：必须以 `_box` 结尾"
        )
    module = box_id[: -len("_box")]
    if module == "enabled":
        raise ValueError("enabled 是盒子启用清单的模块名")
    if keyword.iskeyword(module):
        raise ValueError(f"盒子模块名 {module!r} 是 Python 关键字")
    prefix = module.split("_")[-1]
    if not prefix or prefix[0].isdigit():
        raise ValueError("box_id 的最后一段必须能作 handler 函数名的前缀")
    return module, prefix


def build_spec(args: argparse.Namespace) -> BoxSpec:
    module, prefix = parse_box_id(args.box_id)
    return BoxSpec(
        box_id=args.box_id.strip(),
        module=module,
        prefix=prefix,
        const=module.upper(),
        display_name=args.display_name or args.box_id.replace("_", " ").title(),
        value_stream=args.value_stream,
        role=args.role,
        description=args.description,
        integrations=getattr(args, "integrations", False),
    )


# ============================================================
# 模板
# ============================================================
#
# 用 __TOKEN__ 占位而不是 f-string：生成的代码里有大量 { } （dict 字面量），
# f-string 里每处都要双写，可读性会塌掉。

_INIT_TEMPLATE = '''\
from .beebox import BOX
from .internal.measure import COMPUTERS

__all__ = ["BOX", "COMPUTERS"]
'''

_SCHEMAS_TEMPLATE = '''\
"""本盒的输入、中间数据和交付结果。验收判据读取产出字段。"""

from __future__ import annotations

from core.contract import FieldDef, SchemaDef


__CONST___INPUT_SCHEMA = SchemaDef(
    id="__SCHEMA_INPUT__",
    description="投料：__DESCRIPTION__",
    fields=[
        FieldDef(
            name="subject_ref",
            type="string",
            required=False,
            description="这次履约针对哪个业务对象（留空则本盒自己判定）",
        ),
    ],
)

__CONST___PLAN_SCHEMA = SchemaDef(
    id="__SCHEMA_PLAN__",
    description="计划：这一跳要做什么",
    fields=[
        FieldDef(
            name="plan",
            type="string",
            required=False,
            description="这一跳打算做什么（人话一句，够定位就行）",
        ),
    ],
)

__CONST___OBSERVATION_SCHEMA = SchemaDef(
    id="__SCHEMA_OBSERVATION__",
    description="观测：这一跳真的看到了什么",
    fields=[
        FieldDef(
            name="observed",
            type="string",
            required=False,
            description="这一跳**真的**观测到的东西（没观测到就留空，别填推测）",
        ),
    ],
)

__CONST___OUTPUT_SCHEMA = SchemaDef(
    id="__SCHEMA_OUTPUT__",
    description="产出：__DESCRIPTION__ 的结果",
    fields=[
        FieldDef(
            name="__METRIC_OK__",
            type="boolean",
            required=False,
            description="判据要读的实测值：这次真的做成了吗",
        ),
    ],
)

ALL_SCHEMAS = [
    __CONST___INPUT_SCHEMA,
    __CONST___PLAN_SCHEMA,
    __CONST___OBSERVATION_SCHEMA,
    __CONST___OUTPUT_SCHEMA,
]
'''

_BEELINE_TEMPLATE = '''\
"""履约路线。每一步的实现见 internal/handlers.py。"""

from __future__ import annotations

from core.beeline import Component, Idempotency


# 同一任务重复执行必须产出同一份结果
IDEMPOTENT_BY_TASK = Idempotency(mode="required", key="task_id")


COMPONENTS: list[Component] = [
    Component(
        op_id="__OP_INTAKE__",
        type="__OP_INTAKE__",
        input_from="external",
        input="__SCHEMA_INPUT__",
        output="__SCHEMA_PLAN__",
        next=["__OP_WORK__"],
        bee_type="__OP_INTAKE___handler",
        idempotency=IDEMPOTENT_BY_TASK,
    ),

    Component(
        op_id="__OP_WORK__",
        type="__OP_WORK__",
        input_from="__OP_INTAKE__",
        input="__SCHEMA_PLAN__",
        output="__SCHEMA_OBSERVATION__",
        next=["__OP_PACKAGER__"],
        bee_type="__OP_WORK___handler",
        idempotency=IDEMPOTENT_BY_TASK,
    ),

    Component(
        op_id="__OP_PACKAGER__",
        type="__OP_PACKAGER__",
        input_from="__OP_WORK__",
        input="__SCHEMA_OBSERVATION__",
        output="__SCHEMA_OUTPUT__",
        next=[],
        bee_type="__OP_PACKAGER___handler",
        idempotency=IDEMPOTENT_BY_TASK,
    ),
]
'''

_CONTRACT_TEMPLATE = '''\
"""履约契约。输入、交付结果和验收规则通过 BoxDeclaration 校验。"""

from core.contract import AcceptanceRule, ExceptionRule


CONTRACT_FIELDS = {
    "task_type": "__TASK_TYPE__",
    "task_schema": "__SCHEMA_INPUT__",
    "task_trigger": "__DESCRIPTION__",
    "result_type": "__MODULE___result",
    "result_schema": "__SCHEMA_OUTPUT__",
    "maturity": "skeleton",
    "artifact_view": "generic",
    "acceptance": [
        AcceptanceRule(metric="__METRIC_OK__", op="eq", value=True),
    ],
    "exceptions": [
        ExceptionRule(condition="__METRIC_OK__ == false", action="escalate"),
    ],
}
'''

_BEEBOX_TEMPLATE = '''\
"""履约单元。导入时装配并检查契约、路线和处理函数。"""

from core import BeeBox, assemble
from core.beebox import (
    BoxDeclaration,
    MetricsDef,
    QueenAuthorization,
    QueenDef,
    QueenRules,
)

from .beeline import COMPONENTS
from .contract import CONTRACT_FIELDS
from .internal.handlers import HANDLERS
from .internal.schemas import ALL_SCHEMAS


DECLARATION = BoxDeclaration(
    id="__BOX_ID__",
    version=1,
    description="__DESCRIPTION__",
    display_name="__DISPLAY__",
    value_stream="__VALUE_STREAM__",
    role="__ROLE__",
    **CONTRACT_FIELDS,
    beeline_id="__BEELINE_ID__",
    beeline_version=__BEELINE_VERSION__,
    beeline_description="__OP_INTAKE__ → __OP_WORK__ → __OP_PACKAGER__",
    queen=QueenDef(
        authorization=QueenAuthorization(
            task_routing="allow",
            exception_handling="allow",
            continuous_improvement="observe_only",
        ),
        rules=QueenRules(
            task_routing={},
            exception_handling={},
            continuous_improvement={},
        ),
    ),
    # 转成 live 后，在 internal/measure.py 提供每个指标的采集算法。
    metrics=MetricsDef(),
)

BOX: BeeBox = assemble(
    DECLARATION,
    COMPONENTS,
    schemas=ALL_SCHEMAS,
    handlers=HANDLERS,
)
'''

_HANDLERS_TEMPLATE = '''\
"""各个 op 的业务实现。骨架尚未观测到验收所需的结果。"""

from __future__ import annotations

from typing import Any


def __OP_INTAKE___handler(input_data: dict[str, Any]) -> dict[str, Any]:
    """校验输入，生成作业计划。"""
    subject = input_data.get("subject_ref")
    return {"plan": f"处理 {subject}" if subject else "处理这次投料"}


def __OP_WORK___handler(input_data: dict[str, Any]) -> dict[str, Any]:
    """待实现的业务动作，应记录实际观测结果。"""
    return {"observed": ""}


def __OP_PACKAGER___handler(input_data: dict[str, Any]) -> dict[str, Any]:
    """业务尚未实现，因此暂不返回 __METRIC_OK__ 的值。"""
    return {"note": "骨架盒尚未实现业务动作。"}


HANDLERS = {
    "__OP_INTAKE__": __OP_INTAKE___handler,
    "__OP_WORK__": __OP_WORK___handler,
    "__OP_PACKAGER__": __OP_PACKAGER___handler,
}
'''

_MEASURE_TEMPLATE = '''\
"""按指标名称登记采集算法。骨架盒尚未声明业务指标。"""

from core import metrics


COMPUTERS: dict[str, metrics.Computer] = {}
'''

_BOX_README_TEMPLATE = '''# __DISPLAY__

__DESCRIPTION__

| 属性 | 取值 |
|---|---|
| box_id | `__BOX_ID__` |
| 价值流 | __VALUE_STREAM__ |
| 成熟度 | `skeleton`（业务尚未实现，验收应失败） |
| 判据 | 1 条（`__METRIC_OK__`） |
| 例外 | 1 条（`__METRIC_OK__ == false` → escalate） |

## 履约过程

`contract.py` 声明任务 `__TASK_TYPE__` 及其输入 `__SCHEMA_INPUT__`、交付和验收标准。
`beebox.py` 把契约、路线和处理函数装配成 `BOX`。包入口导出 `BOX` 和 `COMPUTERS`。

`beeline.py` 定义履约路线 `__BEELINE_ID__`，共 3 个 op，使用 4 个 schema。

1. `__OP_INTAKE__` 校验输入并生成计划。
2. `__OP_WORK__` 执行业务动作并记录观测结果。
3. `__OP_PACKAGER__` 组装 `__SCHEMA_OUTPUT__`。

## 实现业务

1. 在 `internal/schemas.py` 细化字段，同步调整契约和路线。
2. 在 `internal/handlers.py` 实现业务动作和结果组装，按实际观测值填入 `__METRIC_OK__`。
   如需外部系统，将接口调用封装到 `integrations/`。
3. 在 `beebox.py` 声明指标，在 `internal/measure.py` 为各指标提供采集算法。
4. 测试真实交付及异常路径，完成后把 `contract.py` 的 `maturity` 改为 `live`，同步更新盒子清单和本说明。
'''


def render(spec: BoxSpec) -> dict[str, str]:
    """生成这只盒子的所有文件内容（文件名 → 正文）"""
    tokens = {
        "__BOX_ID__": spec.box_id,
        "__MODULE__": spec.module,
        "__PREFIX__": spec.prefix,
        "__CONST__": spec.const,
        "__DISPLAY__": spec.display_name,
        "__VALUE_STREAM__": spec.value_stream,
        "__ROLE__": spec.role,
        "__DESCRIPTION__": spec.description,
        "__OP_INTAKE__": spec.op_intake,
        "__OP_WORK__": spec.op_work,
        "__OP_PACKAGER__": spec.op_packager,
        "__SCHEMA_INPUT__": spec.schema_input,
        "__SCHEMA_PLAN__": spec.schema_plan,
        "__SCHEMA_OBSERVATION__": spec.schema_observation,
        "__SCHEMA_OUTPUT__": spec.schema_output,
        "__METRIC_OK__": spec.metric_ok,
        "__TASK_TYPE__": spec.task_type,
        "__BEELINE_ID__": spec.beeline_id,
        "__BEELINE_VERSION__": str(spec.beeline_version),
    }
    templates = {
        "__init__.py": _INIT_TEMPLATE,
        "beebox.py": _BEEBOX_TEMPLATE,
        "contract.py": _CONTRACT_TEMPLATE,
        "beeline.py": _BEELINE_TEMPLATE,
        "internal/__init__.py": '"""内部实现。"""\n',
        "internal/handlers.py": _HANDLERS_TEMPLATE,
        "internal/schemas.py": _SCHEMAS_TEMPLATE,
        "internal/measure.py": _MEASURE_TEMPLATE,
        "README.md": _BOX_README_TEMPLATE,
    }
    if spec.integrations:
        templates["integrations/__init__.py"] = '"""外部系统集成。"""\n'

    # 业务描述可以包含引号、换行和占位符文本。只替换一轮，保留原始文案。
    pattern = re.compile("|".join(tokens))
    python_tokens = {key: json.dumps(value, ensure_ascii=False)[1:-1] for key, value in tokens.items()}
    out: dict[str, str] = {}
    for filename, template in templates.items():
        values = python_tokens if filename.endswith(".py") else tokens
        out[filename] = pattern.sub(lambda match, values=values: values[match.group()], template)
    return out


def write_box(spec: BoxSpec, out_dir: Path, *, force: bool = False) -> list[Path]:
    """把盒子写到磁盘。**已存在就拒绝**（不许冲掉已交付的盒子）"""
    target = out_dir / spec.module
    if target.exists() and not force:
        raise SystemExit(
            f"{target} 已经存在——脚手架不覆盖已交付的盒子。"
            "要重来就先把那个目录挪走。"
        )
    target.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for filename, content in render(spec).items():
        path = target / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        written.append(path)
    return written


# ============================================================
# 注册
# ============================================================


def registration_snippet(spec: BoxSpec) -> str:
    """启用清单只包含盒子的包名。"""
    return f'    "{spec.module}",'


def apply_registration(
    spec: BoxSpec,
    *,
    enabled_path: Path,
    readme_path: Path,
    pyproject_path: Path,
) -> list[str]:
    """更新启用清单、文档和打包清单，所有检查均通过后再写文件。"""
    enabled = enabled_path.read_text(encoding="utf-8")
    assignments = [
        node for node in ast.parse(enabled).body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "ENABLED_BOXES" for t in node.targets)
    ]
    if len(assignments) != 1 or not isinstance(assignments[0].value, ast.Tuple):
        raise SystemExit(f"{enabled_path} 需要唯一的 ENABLED_BOXES 元组")
    value = assignments[0].value
    names = ast.literal_eval(value)
    if spec.module in names:
        raise SystemExit(f"{spec.box_id} 已经注册过了")
    # 只变更启用清单，禁止拼接 import 或可执行语句。
    lines = enabled.splitlines(keepends=True)
    if value.lineno == value.end_lineno:
        items = "".join(f'    "{name}",\n' for name in (*names, spec.module))
        lines[value.lineno - 1] = f"ENABLED_BOXES = (\n{items})\n"
    else:
        lines.insert(value.end_lineno - 1, registration_snippet(spec) + "\n")
    enabled = "".join(lines)
    compile(enabled, str(enabled_path), "exec")

    readme = readme_path.read_text(encoding="utf-8")
    # 首个盒子注册前表中只有标题与分隔行，后续注册追加在已有行末尾。
    table = re.search(
        r"^  \| 目录 \| box_id \|.*\n  \|(?:---\|){5}(?:\n  \| .*)*",
        readme,
        re.MULTILINE,
    )
    if not table:
        raise SystemExit(f"{readme_path} 找不到盒子清单表格")
    row = (
        f"  | [`{spec.module}/`](boxes/{spec.module}/README.md) | "
        f"`{spec.box_id}` | 1 | 1 | skeleton |"
    )
    pos = table.end()
    readme = readme[:pos] + "\n" + row + readme[pos:]

    pyproject = pyproject_path.read_text(encoding="utf-8")
    anchor = re.search(r'^([ \t]*)"boxes",$', pyproject, re.MULTILINE)
    if not anchor:
        raise SystemExit(f"{pyproject_path} 找不到 boxes 打包清单")
    package = f"boxes.{spec.module}"
    packages = [package, f"{package}.internal"]
    if spec.integrations:
        packages.append(f"{package}.integrations")
    additions = "".join(
        f'\n{anchor[1]}"{name}",' for name in packages if f'"{name}"' not in pyproject
    )
    pyproject = pyproject[:anchor.end()] + additions + pyproject[anchor.end():]

    enabled_path.write_text(enabled, encoding="utf-8")
    readme_path.write_text(readme, encoding="utf-8")
    pyproject_path.write_text(pyproject, encoding="utf-8")
    return [
        f"{enabled_path.name} 已注册 {spec.box_id}",
        f"{readme_path.name} 已更新盒子清单",
        f"{pyproject_path.name} 已登记 {', '.join(packages)}",
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="生成 BeeBox 骨架，包含契约、履约路线和待实现的业务处理函数。",
    )
    parser.add_argument("box_id", help="盒子 id，必须以 _box 结尾，如 picking_box")
    parser.add_argument("--display-name", default="", help="看板上显示的名字")
    parser.add_argument(
        "--value-stream", default="Software Delivery",
        help="价值流（看板按它配色；填一个看板没登记的名字会红）",
    )
    parser.add_argument("--role", default="", help="它在价值流里的角色")
    parser.add_argument(
        "--description", default="", help="这只盒子干什么（业务话）",
    )
    parser.add_argument(
        "--out", default=None,
        help="生成到哪个目录（默认 = 仓里的 boxes/）",
    )
    parser.add_argument(
        "--integrations", action="store_true",
        help="生成 integrations/ 子包，用于外部系统集成",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="注册盒子，并同步根 README 和 pyproject.toml",
    )
    args = parser.parse_args(argv)

    args.description = args.description or args.display_name or args.box_id
    if not args.role:
        args.role = f"{args.display_name or args.box_id} 的履约"

    try:
        spec = build_spec(args)
    except ValueError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 2
    out_dir = Path(args.out) if args.out else BOXES_DIR
    if args.apply and out_dir.resolve() != BOXES_DIR.resolve():
        print("✗ --apply 仅适用于仓库内的 boxes/ 目录", file=sys.stderr)
        return 2
    written = write_box(spec, out_dir)
    print(f"✓ 生成了 {len(written)} 个文件 → {out_dir / spec.module}")
    for path in written:
        print(f"    {path.relative_to(out_dir / spec.module)}")

    if args.apply:
        for note in apply_registration(
            spec,
            enabled_path=ENABLED_PATH,
            readme_path=ROOT_README,
            pyproject_path=PYPROJECT_PATH,
        ):
            print(f"✓ {note}")
    else:
        print("\n请将下面一行添加到 boxes/enabled.py 的 ENABLED_BOXES 元组。")
        print(registration_snippet(spec))
        print("请同步根 README 的盒子清单和 pyproject.toml 的子包列表。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
