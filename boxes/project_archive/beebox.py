"""项目档案盒的身份、履约政策、度量目标和装配入口。"""

from core import BeeBox, assemble
from core.beebox import (
    BoxDeclaration,
    MetricDef,
    MetricsDef,
    PluginSpec,
    QueenAuthorization,
    QueenDef,
    QueenRules,
)

from .beeline import COMPONENTS
from .contract import CONTRACT_FIELDS
from .internal.handlers import HANDLERS
from .internal.schemas import ALL_SCHEMAS

DECLARATION = BoxDeclaration(
    id="project_archive_box",
    version=1,
    description=(
        "把运营提供的项目档案录入万鑫内网业务系统，并通过官网发布链路把项目上线，回读核验两端结果。\n\n"
        "第一版对象是**项目档案**，渠道是**官网**；内网写入走业务系统自己的接口"
        "（权限、留痕、校验都在那里），官网发布走既有的导出/构建/上线脚本。"
    ),

    # ---- 归属：这只盒子在企业里站在哪 ----
    display_name="项目档案盒",
    value_stream="档案运营",
    role="项目档案录入与官网发布",

    **CONTRACT_FIELDS,

    # 履约路线
    beeline_id="beeline_project_archive_v1",
    beeline_version=1,
    beeline_description=(
        "项目档案盒 履约作业路线：project_archive_intake → project_archive_record → project_archive_publish → project_archive_packager"
    ),

    # ---- 履约政策（Policy）----
    queen=QueenDef(
        authorization=QueenAuthorization(
            task_routing="allow",
            exception_handling="allow",
            continuous_improvement="observe_only",
        ),
        rules=QueenRules(
            task_routing={},
            exception_handling={},
            continuous_improvement={"monitor_metrics": ["project_archive_pass_rate"]},
        ),
    ),

    # ---- 盒级插件：升级决策 ----
    # 例外要求升级（escalate）时，由这只插件按产出字段决定升级口径。
    # 规则只针对「已经动过内网/已录入、但回读不一致」这两种脏现场：
    # 两者都交给人核对；`recorded == false` 且没动过内网走 no_deliver，不需要升级。
    plugins=[
        PluginSpec(
            id="queen_escalation",
            extension_point="box.escalate",
            params={
                "escalation_rules": [
                    {
                        "trigger": "intranet_touched == true AND recorded == false",
                        "action": "escalate_to_human",
                    },
                    {
                        "trigger": "publish_verified == false AND recorded == true",
                        "action": "escalate_to_human",
                    },
                ],
            },
        ),
    ],

    # ---- 履约度量（Metrics）----
    metrics=MetricsDef(
        quality=[
            MetricDef(
                name="project_archive_pass_rate",
                definition="项目档案盒验收通过率（recorded 与 publish_verified 都通过）",
                target=100.0,
                unit="pct",
                direction="higher_is_better",
            ),
        ],
        latency=[
            MetricDef(
                name="project_archive_duration_s",
                definition="单次履约耗时（内网录入 + 官网发布 + 回读）",
                target=120.0,
                unit="s",
                direction="lower_is_better",
            ),
        ],
    ),
)

BOX: BeeBox = assemble(DECLARATION, COMPONENTS, schemas=ALL_SCHEMAS, handlers=HANDLERS)
