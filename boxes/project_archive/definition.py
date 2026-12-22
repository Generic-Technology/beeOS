"""boxes.project_archive.definition - 项目档案盒 的声明

把运营提供的项目档案录入万鑫内网业务系统，并通过官网发布链路把项目上线，回读核验两端结果。

按 Fulfillment 5 维度 + 度量组织：
- 基础元信息 + 归属（价值流 / 角色）
- 履约意图 Intent（task）
- 履约合同 Contract（result + acceptance + exceptions）
- 履约政策 Policy（queen）
- 履约度量 Metrics

**成熟度：live**。四跳的腿都实现了：
`project_archive_intake`（投料校验）→ `project_archive_record`（内网 API 写入 + 回读比对）
→ `project_archive_publish`（官网导出/构建/上线/回读）→ `project_archive_packager`（装配产出）。

判据只有两条，都是**回读出来的事实**，不是「调用没报错」：
- `recorded`：重新拉一次内网项目详情，字段与投料逐项一致；
- `publish_verified`：导出快照含该项目、构建成功、上线后页面 200 且内容对得上。
"""

from __future__ import annotations

from core.models import (
    AcceptanceRule,
    ExceptionRule,
    MetricDef,
    MetricsDef,
    QueenAuthorization,
    QueenDef,
    QueenRules,
)
from core.plugins import PluginSpec
from core.scaffold import BoxDeclaration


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

    # ---- 投料入口（Intent）----
    task_type="run_project_archive",
    task_schema="schema_project_archive_input",
    task_trigger="运营提供项目档案字段（项目号、名称、介绍、实景图、出处、公开 slug），要求录入内网并发布到官网",
    subject_ref_field="code",
    subject_kind="wanxin_project",

    # ---- 产出契约（Contract）----
    result_type="project_archive_result",
    result_schema="schema_project_archive_output",
    result_description="项目档案录入内网与官网发布的结论（含项目 id、公开链接、失败原因清单）",
    maturity="live",
    artifact_view="generic",
    acceptance=[
        AcceptanceRule(metric="recorded", op="eq", value=True),
        AcceptanceRule(metric="publish_verified", op="eq", value=True),
    ],
    exceptions=[
        ExceptionRule(
            condition="intranet_touched == true AND recorded == false",
            action="escalate",
            reason="已经写入过内网但回读不一致——内网有残留，需要人工核对档案后再决定怎么处理",
        ),
        ExceptionRule(
            condition="recorded == false",
            action="no_deliver",
            reason="档案没有录入内网（投料不合格、登录/接口失败或权限不足），这次不交付",
        ),
        ExceptionRule(
            condition="publish_verified == false",
            action="escalate",
            reason="档案已写入内网，但官网发布或上线回读没通过——内网已有改动，需要人工处理",
        ),
    ],

    # ---- 作业路线（Procedure）----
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
