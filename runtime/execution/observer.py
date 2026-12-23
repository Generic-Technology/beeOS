"""将执行器的每次尝试写入过程记录。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from runtime.persistence.cas import (
    ContentAddressedStore,
    pack_json_value,
)
from runtime.persistence.errors import (
    StateConflict,
)
from runtime.persistence.repository import RuntimeRepository


class ProcessRecordObserver:
    """执行器尝试观察者：把每次 op 尝试落成一行过程记录"""

    def __init__(
        self,
        repository: RuntimeRepository,
        order_id: Any,
        artifact_store: Optional[ContentAddressedStore],
    ) -> None:
        self.repository = repository
        self.order_id = order_id
        self.artifact_store = artifact_store
        self.current: dict[str, Any] = {}

    def on_attempt_started(
        self, op_id: str, input_data: dict[str, Any], started_at: datetime
    ) -> None:
        packed = pack_json_value(input_data, self.artifact_store)
        row = self.repository.start_process_record(
            self.order_id,
            op_id,
            input=packed,
            started_at=started_at,
        )
        self.current[op_id] = row["process_record_id"]

    def on_attempt_finished(
        self,
        op_id: str,
        outcome: str,
        *,
        output: Any = None,
        error_code: Optional[str] = None,
        error_msg: Optional[str] = None,
        finished_at: Optional[datetime] = None,
    ) -> None:
        record_id = self.current.pop(op_id, None)
        if record_id is None:
            raise StateConflict(
                f"过程记录观察者收到 op {op_id!r} 的收口，但没有对应的开始记录"
            )
        status = "succeeded" if outcome == "succeeded" else "failed"
        ext_patch = None
        if output is not None:
            ext_patch = {"output": pack_json_value(output, self.artifact_store)}
        self.repository.finish_process_record(
            record_id,
            status=status,
            error_code=error_code,
            error_msg=error_msg,
            ext_patch=ext_patch,
            allowed_from=("running",),
            finished_at=finished_at,
        )
