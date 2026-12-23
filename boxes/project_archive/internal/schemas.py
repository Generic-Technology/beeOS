"""boxes.project_archive.internal.schemas - 项目档案盒 的业务 schemas

**schema 归消费者所有**：本盒自己声明自己吃什么、吐什么。
别的盒子要投料给我，得按**我的** schema 来，
而不是照它自己的习惯另立一套同形状的定义。

## 五个 schema 对应作业路线的四跳

| schema | 谁产出 | 装什么 |
|---|---|---|
| `schema_project_archive_input` | 外部投料 | 运营给的项目档案字段（与内网 `ProjectSaveRequest` 对齐） |
| `schema_project_archive_plan` | `project_archive_intake` | 校验并归一化后的字段 + 能不能执行 |
| `schema_project_project_archive_record_result` | `project_archive_record` | 内网录入结果（含回读比对） |
| `schema_project_project_archive_publish_result` | `project_archive_publish` | 官网发布与上线回读结果 |
| `schema_project_archive_output` | `project_archive_packager` | 这次履约的最终产出（判据读这里） |

## 判据 metric 名就是本文件的字段名

`acceptance` 读 `recorded` 与 `publish_verified`；例外条件读
`intranet_touched` / `recorded` / `publish_verified`。这些名字都必须是
`schema_project_archive_output` 里的字段——否则判据永远读不到值、例外永远不触发
（`tests/test_box_standard.py::TestDeclarationCoherence` 会红）。
"""

from __future__ import annotations

from core.contract import FieldDef, SchemaDef


def _string_list(name: str, description: str, *, required: bool = False) -> FieldDef:
    return FieldDef(
        name=name,
        type="array",
        required=required,
        items=FieldDef(name=name[:-1] if name.endswith("s") else "item", type="string"),
        description=description,
    )


# ---------------------------------------------------------------- 投料

PROJECT_ARCHIVE_INPUT_SCHEMA = SchemaDef(
    id="schema_project_archive_input",
    description=(
        "投料：把一条项目档案录入万鑫内网业务系统，并通过官网发布链路把该项目发布上线，"
        "最后回读核验内网与官网两端结果。"
    ),
    fields=[
        FieldDef(
            name="code",
            type="string",
            description="项目号（唯一，如 PR-042）；也是本次履约的业务对象标识",
        ),
        FieldDef(
            name="name",
            type="string",
            description="项目名（官网展示名，如「杭州·某某酒店」）",
        ),
        FieldDef(
            name="intro",
            type="string",
            description="项目介绍原文（官网详情页展示；不能为空）",
        ),
        FieldDef(
            name="materials",
            type="string",
            description=(
                "现有资料/出处；须含「公司画册第 N 页」（N = 实景图所在画册页码，"
                "官网出处栏据此导出）"
            ),
        ),
        FieldDef(
            name="images",
            type="array",
            items=FieldDef(name="image", type="string"),
            description=(
                "实景图路径列表（相对官网静态目录，如 cases/PR-042-1.jpg；第一张为封面）。"
                "图片文件须已放入发布素材目录 system/frontend/public/cases/"
            ),
        ),
        FieldDef(
            name="slug",
            type="string",
            description=(
                "官网公开 slug（小写字母、数字、连字符，如 xxx-hotel）；"
                "一经发布不应更改"
            ),
        ),
        FieldDef(
            name="alias",
            type="string",
            required=False,
            description="别名（可选；不传 = 新建时不填、更新时不改）",
        ),
        FieldDef(
            name="space_type_id",
            type="string",
            required=False,
            description="空间分类的二级分类 UUID（须为叶子；可选，不传 = 不改）",
        ),
        FieldDef(
            name="scope",
            type="string",
            required=False,
            description="万鑫承接范围（可选）",
        ),
        FieldDef(
            name="owner",
            type="string",
            required=False,
            description="负责人（可选）",
        ),
        FieldDef(
            name="pending_note",
            type="string",
            required=False,
            description="待补说明（可选）",
        ),
    ],
)


# ---------------------------------------------------------------- 第一跳：计划

PROJECT_ARCHIVE_PLAN_SCHEMA = SchemaDef(
    id="schema_project_archive_plan",
    description="计划：投料校验/归一化后的项目字段，以及是否可以继续执行",
    fields=[
        FieldDef(name="plan", type="string", required=False),
        FieldDef(name="ready", type="boolean", description="投料校验通过 = true"),
        _string_list("reasons", "投料校验没通过的原因（空数组 = 通过）", required=True),
        FieldDef(name="code", type="string"),
        FieldDef(name="name", type="string"),
        FieldDef(name="intro", type="string"),
        FieldDef(name="materials", type="string"),
        FieldDef(name="slug", type="string"),
        FieldDef(
            name="images",
            type="array",
            items=FieldDef(name="image", type="string"),
            description="归一化后的实景图路径列表",
        ),
        FieldDef(name="alias", type="string", required=False),
        FieldDef(name="space_type_id", type="string", required=False),
        FieldDef(name="scope", type="string", required=False),
        FieldDef(name="owner", type="string", required=False),
        FieldDef(name="pending_note", type="string", required=False),
    ],
)


# ---------------------------------------------------------------- 第二跳：内网录入

PROJECT_ARCHIVE_RECORD_SCHEMA = SchemaDef(
    id="schema_project_project_archive_record_result",
    description="观测：内网录入 + 回读比对的结果",
    fields=[
        FieldDef(name="plan", type="string", required=False),
        FieldDef(name="ready", type="boolean"),
        FieldDef(name="code", type="string"),
        FieldDef(name="name", type="string"),
        FieldDef(name="intro", type="string"),
        FieldDef(name="slug", type="string"),
        FieldDef(
            name="images",
            type="array",
            items=FieldDef(name="image", type="string"),
        ),
        FieldDef(
            name="recorded",
            type="boolean",
            description="内网回读的项目字段与投料一致 = true",
        ),
        FieldDef(
            name="intranet_touched",
            type="boolean",
            description="是否成功向内网写入过（新建或修改返回成功）",
        ),
        FieldDef(name="project_id", type="string", required=False, description="内网项目 UUID"),
        _string_list("errors", "到目前为止的失败原因（含投料校验原因）", required=True),
    ],
)


# ---------------------------------------------------------------- 第三跳：官网发布

PROJECT_ARCHIVE_PUBLISH_SCHEMA = SchemaDef(
    id="schema_project_project_archive_publish_result",
    description="观测：官网发布（导出 → 构建 → 上线）与回读核验的结果",
    fields=[
        FieldDef(name="code", type="string"),
        FieldDef(name="recorded", type="boolean"),
        FieldDef(name="intranet_touched", type="boolean"),
        FieldDef(name="project_id", type="string", required=False),
        FieldDef(
            name="publish_verified",
            type="boolean",
            description="官网已上线且回读核验通过 = true",
        ),
        FieldDef(name="published_slug", type="string", required=False),
        FieldDef(name="published_url", type="string", required=False),
        FieldDef(name="release_id", type="string", required=False),
        _string_list("errors", "到目前为止的失败原因", required=True),
    ],
)


# ---------------------------------------------------------------- 第四跳：产出

PROJECT_ARCHIVE_OUTPUT_SCHEMA = SchemaDef(
    id="schema_project_archive_output",
    description="产出：本次档案录入与官网发布的最终结论与证据",
    fields=[
        FieldDef(name="code", type="string", required=False, description="项目号"),
        FieldDef(
            name="recorded",
            type="boolean",
            description="判据：内网项目档案回读一致 = true",
        ),
        FieldDef(
            name="intranet_touched",
            type="boolean",
            description="是否向内网写入过（用于区分「没写进去」与「写了但回读不一致」）",
        ),
        FieldDef(
            name="publish_verified",
            type="boolean",
            description="判据：官网已上线且回读核验通过 = true",
        ),
        FieldDef(name="project_id", type="string", required=False),
        FieldDef(name="published_slug", type="string", required=False),
        FieldDef(name="published_url", type="string", required=False),
        FieldDef(name="release_id", type="string", required=False),
        _string_list("errors", "失败原因清单（空数组 = 没有失败）", required=False),
    ],
)


ALL_SCHEMAS = [
    PROJECT_ARCHIVE_INPUT_SCHEMA,
    PROJECT_ARCHIVE_PLAN_SCHEMA,
    PROJECT_ARCHIVE_RECORD_SCHEMA,
    PROJECT_ARCHIVE_PUBLISH_SCHEMA,
    PROJECT_ARCHIVE_OUTPUT_SCHEMA,
]
