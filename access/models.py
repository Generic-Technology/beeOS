"""接入参数只包含调用方可以指定的值。业务投料由盒子契约校验。"""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Task(Request):
    biz_type: str
    biz_id: str
    task_type: str
    task_name: str
    task_content: str


class Item(Request):
    box_id: str
    box_task: str
    payload: dict[str, Any]
    item_key: str = "default"
    item_type: str | None = None
    item_name: str | None = None
    item_desc: str | None = None
    expected_result: Any = None
    beebox_version: int | None = None
    beeline_version: int | None = None


class DirectTask(Task, Item):
    pass


class PlanItem(Item):
    item_key: str = Field(...)
    pre_item: list[str] = Field(default_factory=list)
    handoff: dict[str, str] = Field(default_factory=dict)


class TaskPlan(Task):
    items: list[PlanItem] = Field(min_length=1)


class Note(Request):
    note: str = ""


class Decision(Note):
    decision: Literal["approve", "reject"]
    result_record_id: str | None = None


class Cancellation(Request):
    reason: str = ""


class Refill(Request):
    box_task: str | None = None
    beebox_version: int | None = None
    beeline_version: int | None = None
