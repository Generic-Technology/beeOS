"""boxes.project_archive - 项目档案盒

把运营提供的项目档案录入万鑫内网业务系统，并通过官网发布链路把项目上线，回读核验两端结果。

**成熟度：live（腿已实现）**。四跳：
`project_archive_intake` → `project_archive_record` → `project_archive_publish` → `project_archive_packager`。

| 文件 | 装什么 |
| --- | --- |
| `definition.py` | `DECLARATION`——这只盒子是什么（声明） |
| `beeline.py` | `COMPONENTS`——每一跳的形状（组件链） |
| `runner.py` | 每一跳的实现（handler）+ handler 表 |
| `schemas.py` | 业务 schema（契约） |
| `intranet.py` | 万鑫内网业务系统的 HTTP 客户端（登录 + CSRF + 项目档案接口） |
| `publish.py` | 官网发布链路（导出快照 → 构建 → 上线 → 回读） |
| `measure.py` | 指标采集算法 |

**装配在这里发生**：

```python
ASSEMBLED = assemble(DECLARATION, COMPONENTS, schemas=ALL_SCHEMAS, handlers=PROJECT_ARCHIVE_HANDLERS)
```

声明自相矛盾的话，装配这一步就抛出来——**装配期就报错**，
不用等到履约跑起来才发现「判据读不到字段」「例外永远不触发」。
"""

from __future__ import annotations

from core.beeline_models import Beeline
from core.models import BeeBoxDefinition
from core.scaffold import assemble

from boxes.project_archive.beeline import COMPONENTS
from boxes.project_archive.definition import DECLARATION
from boxes.project_archive.runner import RUNNER, PROJECT_ARCHIVE_HANDLERS
from boxes.project_archive.schemas import ALL_SCHEMAS


# **装配在这一步发生。** 声明自相矛盾 → 这里抛 AssemblyError，
# 带着「是哪个 op、哪个 schema、现在是什么、应该是什么」。
ASSEMBLED = assemble(
    DECLARATION,
    COMPONENTS,
    schemas=ALL_SCHEMAS,
    handlers=PROJECT_ARCHIVE_HANDLERS,
)

PROJECT_ARCHIVE_BOX: BeeBoxDefinition = ASSEMBLED.definition
PROJECT_ARCHIVE_BEELINE: Beeline = ASSEMBLED.beeline


def get_definition() -> BeeBoxDefinition:
    return ASSEMBLED.definition


def get_beeline() -> Beeline:
    return ASSEMBLED.beeline


__all__ = [
    "ASSEMBLED",
    "PROJECT_ARCHIVE_BOX",
    "get_definition",
    "PROJECT_ARCHIVE_BEELINE",
    "get_beeline",
    "RUNNER",
    "PROJECT_ARCHIVE_HANDLERS",
    "DECLARATION",
    "COMPONENTS",
]
