"""系统交付盒子的共同契约。工作区标识由接入层注入，后续只走产物交接。"""

from core.plugins import PluginSpec

from core import metrics
from core.beebox import MetricDef, MetricsDef
from core.beeline import Component, Idempotency
from core.contract import AcceptanceRule, ExceptionRule, FieldDef, SchemaDef
from runtime.plugins.queen import EXTENSION_ESCALATE, QUEEN_ESCALATION_PLUGIN

from .plan import STEPS, task_type
from .scaffold import PROFILES, TEMPLATES


def strings(name, required=True):
    return FieldDef(
        name=name,
        type="array",
        items=FieldDef(name="value", type="string"),
        required=required,
    )


REQUEST = [
    FieldDef(name="name", type="string", description="系统名称"),
    FieldDef(name="requirement", type="string", description="业务需求"),
    FieldDef(name="template", type="enum", values=list(TEMPLATES)),
    FieldDef(
        name="profile",
        type="enum",
        values=list(PROFILES),
        required=False,
        description="基础系统的业务项目清单",
    ),
    FieldDef(name="goal", type="enum", values=["generate", "verify", "release"]),
    FieldDef(name="customize", type="boolean", required=False),
    FieldDef(name="base_id", type="string", required=False),
    FieldDef(name="preview_sha256", type="string", required=False),
    FieldDef(
        name="tenant",
        type="string",
        required=False,
        description="服务端注入的工程归属标识",
    ),
]
RESULT = SchemaDef(
    id="delivery_result",
    fields=[
        *REQUEST,
        FieldDef(name="project_id", type="string"),
        FieldDef(name="stage", type="enum", values=list(STEPS)),
        strings("steps"),
        FieldDef(name="ok", type="boolean", description="本阶段是否成功"),
        FieldDef(name="summary", type="string"),
        FieldDef(name="scaffold_version", type="string", required=False),
        FieldDef(name="source_sha256", type="string", required=False),
        FieldDef(name="attempts", type="integer", required=False),
        strings("changed_files", required=False),
        FieldDef(name="scope", type="string", required=False),
        FieldDef(name="archive_sha256", type="string", required=False),
    ],
)


def _pass_rate(records):
    return metrics.ratio_pct(
        records, lambda r: r.get("acceptance_status") == "accepted"
    )


def input_schema(step: str):
    fields = (
        REQUEST
        if step == "requirement"
        else [FieldDef(name="previous", type="ref:delivery_result")]
    )
    return SchemaDef(id=f"{step}_input", fields=fields)


def contract(step: str):
    title, role = STEPS[step]
    return {
        "id": f"{step}_box",
        "task_type": task_type(step),
        "display_name": title,
        "role": role,
        "value_stream": "系统交付",
        "description": role,
        "task_trigger": "提交系统构建需求"
        if step == "requirement"
        else "交付计划中的前序步骤已验收",
        "task_schema": f"{step}_input",
        "result_schema": RESULT.id,
        "result_type": RESULT.id,
        "result_description": role,
        "artifact_view": "system_delivery",
        "beeline_id": f"{step}_flow",
        "beeline_description": role,
        "acceptance": [AcceptanceRule(metric="ok", op="eq", value=True)],
        "exceptions": [
            ExceptionRule(
                condition="ok == false",
                action="no_deliver",
                reason=f"{title}未通过，请核对本阶段的交付摘要",
            )
        ],
        "plugins": [
            PluginSpec(
                id=QUEEN_ESCALATION_PLUGIN,
                extension_point=EXTENSION_ESCALATE,
                params={"escalation_rules": []},
            )
        ],
        "metrics": MetricsDef(
            quality=[
                MetricDef(
                    name=f"{step}_pass_rate",
                    definition=f"{title}验收通过率",
                    target=100,
                )
            ]
        ),
    }


def computers(step: str):
    return {f"{step}_pass_rate": _pass_rate}


def component(step, handler):
    return Component(
        op_id=f"delivery_{step}_run",
        input=f"{step}_input",
        output=RESULT.id,
        handler=handler,
        idempotency=Idempotency(mode="forbidden"),
        leaves_artifact=step not in {"requirement", "inspection"},
    )
