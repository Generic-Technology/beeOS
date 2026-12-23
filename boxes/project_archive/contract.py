"""项目档案盒履约契约。两端的回读结果共同决定是否通过验收。

装配时由 BoxDeclaration 校验这些字段，完整契约通过 BOX.contract 读取。
"""

from core.contract import AcceptanceRule, ExceptionRule

CONTRACT_FIELDS = {
    # 任务输入与业务对象
    "task_type": "run_project_archive",
    "task_schema": "schema_project_archive_input",
    "task_trigger": "运营提供项目档案字段（项目号、名称、介绍、实景图、出处、公开 slug），要求录入内网并发布到官网",
    "subject_ref_field": "code",
    "subject_kind": "wanxin_project",

    # 产出、验收判据和例外规则
    "result_type": "project_archive_result",
    "result_schema": "schema_project_archive_output",
    "result_description": "项目档案录入内网与官网发布的结论（含项目 id、公开链接、失败原因清单）",
    "maturity": "live",
    "artifact_view": "generic",
    "acceptance": [
        AcceptanceRule(metric="recorded", op="eq", value=True),
        AcceptanceRule(metric="publish_verified", op="eq", value=True),
    ],
    "exceptions": [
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
}
