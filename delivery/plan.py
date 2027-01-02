"""受理时选择已登记的步骤。只生成任务图，不生成命令或可执行代码。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import coding, scaffold, workspace

STEPS = {
    "requirement": ("需求规划", "确定系统模板、交付范围和验收步骤"),
    "system_analysis": ("已有系统分析", "核对已有工程的来源、模板与文件完整性"),
    "system_scaffold": ("系统生成", "从指定模板生成可独立构建的工程"),
    "development": ("功能开发", "按业务需求定制源码并执行开发自检"),
    "verification": ("构建验收", "在干净的工程副本上独立构建和验证"),
    "deployment": ("本地发布", "将已验收的源码归档为本地发布包"),
    "inspection": ("发布包巡检", "逐文件比对发布包与验收版本"),
}
BOX_IDS = frozenset(f"{step}_box" for step in STEPS)


def task_type(step: str) -> str:
    return "plan_system" if step == "requirement" else f"delivery_{step}"


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str
    requirement: str = Field(min_length=1, max_length=4000)
    template: str
    goal: Literal["generate", "verify", "release"]
    customize: bool = False
    base_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return scaffold.validate_name(value)

    @field_validator("requirement")
    @classmethod
    def validate_requirement(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("请填写有效的业务需求")
        return value.strip()

    @model_validator(mode="after")
    def validate_route(self):
        if self.template not in scaffold.TEMPLATES:
            raise ValueError("系统模板不可用")
        if self.base_id and not self.customize:
            raise ValueError("已有工程仅用于定制开发")
        if self.customize and self.goal == "generate":
            raise ValueError("定制开发必须包含独立验收")
        return self

    def steps(self) -> list[str]:
        steps = [
            "requirement",
            "system_analysis" if self.base_id else "system_scaffold",
        ]
        if self.customize:
            steps.append("development")
        if self.goal != "generate":
            steps.append("verification")
        if self.goal == "release":
            steps.extend(["deployment", "inspection"])
        return steps

    def preflight(self, tenant: str) -> None:
        scaffold.ensure_configured(self.template, verify=self.goal != "generate")
        if self.customize:
            coding.ensure_configured()
        if self.base_id:
            workspace.base(tenant, self.base_id, self.template)

    def items(self, tenant: str) -> list[dict]:
        items = []
        for step in self.steps():
            item = {
                "item_key": step,
                "box_id": f"{step}_box",
                "box_task": task_type(step),
                "item_name": STEPS[step][0],
                "item_desc": STEPS[step][1],
                "payload": {},
            }
            if not items:
                item["payload"] = dict(
                    self.model_dump(exclude_none=True), tenant=tenant
                )
            else:
                previous = items[-1]["item_key"]
                item.update(pre_item=[previous], handoff={"previous": previous})
            items.append(item)
        return items
