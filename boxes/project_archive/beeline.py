"""boxes.project_archive.beeline - 项目档案盒 的作业路线（组件链）

op 链（v1）：
  1. `project_archive_intake`      投料校验与归一化 → 计划（能不能执行）
  2. `project_archive_record`      调内网 API 新建/修改项目档案，再回读详情逐字段比对
  3. `project_archive_publish`     官网发布链路：导出快照 → 构建 → 上线 → 回读核验
  4. `project_archive_packager`    装配最终产出（判据读这里）

**为什么把录入和发布分成两跳**：两件事各自有副作用，失败后的现场不同
（内网写没写进去、官网有没有切版本）。分开声明，op_trace 上才看得出
停在哪一步；`leaves_artifact` 也才能如实标出哪几跳动过真实世界。

**为什么是「组件链」而不是一份 `Beeline(...)`**：
盒子不手写 `Operation` / `NextRef` / `Bee` 那套样板——
它只声明每一跳的**形状**（吃什么、吐什么、数据从哪来、下一步去哪），
由 `core/scaffold.py` 的装配器把它组装成作业路线**并当场校验**。

beeline 跟盒子是 1:1 且不可分割的：它引用的 schema id 全部来自本盒的
`schemas.py`，每个 op 的 handler 都在本盒的 `runner.py` 里。
"""

from __future__ import annotations

from core.beeline_models import Idempotency
from core.scaffold import Component


# 同一任务重复执行必须产出同一份结果（按项目号 upsert + 重跑导出/构建/上线是幂等的）
IDEMPOTENT_BY_TASK = Idempotency(mode="required", key="task_id")


COMPONENTS: list[Component] = [
    Component(
        op_id="project_archive_intake",
        type="project_archive_intake",
        input_from="external",
        input="schema_project_archive_input",
        output="schema_project_archive_plan",
        next=["project_archive_record"],
        bee_type="project_archive_intake_handler",
        idempotency=IDEMPOTENT_BY_TASK,
        leaves_artifact=False,
    ),

    Component(
        op_id="project_archive_record",
        type="project_archive_record",
        input_from="project_archive_intake",
        input="schema_project_archive_plan",
        output="schema_project_project_archive_record_result",
        next=["project_archive_publish"],
        bee_type="project_archive_record_handler",
        idempotency=IDEMPOTENT_BY_TASK,
        leaves_artifact=True,
    ),

    Component(
        op_id="project_archive_publish",
        type="project_archive_publish",
        input_from="project_archive_record",
        input="schema_project_project_archive_record_result",
        output="schema_project_project_archive_publish_result",
        next=["project_archive_packager"],
        bee_type="project_archive_publish_handler",
        idempotency=IDEMPOTENT_BY_TASK,
        leaves_artifact=True,
    ),

    Component(
        op_id="project_archive_packager",
        type="project_archive_packager",
        input_from="project_archive_publish",
        input="schema_project_project_archive_publish_result",
        output="schema_project_archive_output",
        next=[],
        bee_type="project_archive_packager_handler",
        idempotency=IDEMPOTENT_BY_TASK,
        leaves_artifact=False,
    ),
]
