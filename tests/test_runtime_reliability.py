"""tests/test_runtime_reliability.py - 执行内核的可靠性守卫

**这组测试守的不是「功能对不对」**，是「出事的时候能不能查清」。

2026-10-30 一次真跑链实测到的三件事，每一件都对应下面一组守卫：

1. **一次网络抖动杀死整轮作业**
   开发盒跑了 30 轮（每轮编译 + 前后端构建，几十分钟量级），
   模型正答着的时候 `SSL: UNEXPECTED_EOF_WHILE_READING` →
   整轮当场归零，前面写的代码全成孤儿。
   → 守卫 1~3：传输类故障必须重试，凭证错才不重试。

2. **失败但查无此事**
   executor 的 try 只包着 `runner.run(op)`；链上别的几处异常
   （`_pick_next` 的 when、`dict(op_output)`、非法状态转移）
   会冒到调用方，**直接跳过落盘** →
   这次履约在看板里根本不存在。
   → 守卫 4：任何异常路径都要落成一条 failed 记录。

**每条守卫都必须能独立触发它要守的那个失败**：
别的闸先拦下来 = 这条守卫不承重。所以每条都带注入。
"""
from __future__ import annotations

from typing import Any

import httpx
import pytest

from runtime.support.llm import (
    LLMError,
    LLMParseError,
    TRANSPORT_RETRIES,
    _backoff_delay,
    complete,
)


# ============================================================
# 1) 传输层重试：瞬时故障不杀整轮
# ============================================================

class _FakeResponse:
    def __init__(self, status_code: int = 200, text: str = "", payload: Any = None):
        self.status_code = status_code
        self.text = text
        self._payload = payload

    def json(self) -> Any:
        if self._payload is not None:
            return self._payload
        return {"choices": [{"message": {"content": "ok"}}]}


def _ok_payload(content: str = "hello") -> dict[str, Any]:
    return {"choices": [{"message": {"content": content}}]}


@pytest.fixture()
def no_sleep(monkeypatch):
    """退避别真等（否则测试会慢）"""
    slept: list[float] = []
    monkeypatch.setattr("runtime.support.llm.time.sleep", lambda s: slept.append(s))
    return slept


def test_ssl_eof_is_retried_and_then_succeeds(monkeypatch, no_sleep):
    """**SSL EOF 要重试**——它是一次网络抖动，不是「这次任务失败」

    **注入**：前两次抛 httpx.ReadError（模拟实测的 SSL EOF），
    第三次成功。断言：调了 3 次、拿到了结果、**没有抛异常**。
    """
    calls = {"n": 0}

    def fake_post(*_a, **_kw):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise httpx.ReadError("SSL: UNEXPECTED_EOF_WHILE_READING")
        return _FakeResponse(payload=_ok_payload("成了"))

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr("runtime.support.llm._resolve_endpoint", lambda: ("http://x/v1", "k"))

    assert complete("hi") == "成了"
    assert calls["n"] == 3, f"应该重试到第 3 次，实际调了 {calls['n']} 次"


def test_transient_status_is_retried(monkeypatch, no_sleep):
    """**503 要重试**（服务端临时过载）"""
    calls = {"n": 0}

    def fake_post(*_a, **_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return _FakeResponse(status_code=503, text="overloaded")
        return _FakeResponse(payload=_ok_payload())

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr("runtime.support.llm._resolve_endpoint", lambda: ("http://x/v1", "k"))

    assert complete("hi") == "hello"
    assert calls["n"] == 2


def test_credential_error_is_not_retried(monkeypatch, no_sleep):
    """**401 不重试**——凭证错，重试多少次都一样，只是白等

    **注入**：401 一直返回，断言只调了 1 次。
    """
    calls = {"n": 0}

    def fake_post(*_a, **_kw):
        calls["n"] += 1
        return _FakeResponse(status_code=401, text="invalid api key")

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr("runtime.support.llm._resolve_endpoint", lambda: ("http://x/v1", "k"))

    with pytest.raises(LLMError):
        complete("hi")
    assert calls["n"] == 1, f"401 不该重试，实际调了 {calls['n']} 次"


def test_retries_are_bounded(monkeypatch, no_sleep):
    """**重试有上限**——一直失败就明确失败，不许无限打

    一直抛 ReadError，断言调用次数 == TRANSPORT_RETRIES + 1。
    """
    calls = {"n": 0}

    def fake_post(*_a, **_kw):
        calls["n"] += 1
        raise httpx.ReadError("boom")

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr("runtime.support.llm._resolve_endpoint", lambda: ("http://x/v1", "k"))

    with pytest.raises(LLMError):
        complete("hi")
    assert calls["n"] == TRANSPORT_RETRIES + 1


def test_backoff_is_bounded_and_jittered():
    """退避要**有上限**（不能等两分钟）且**带抖动**（避免惊群）"""
    import random

    delays = [_backoff_delay(i) for i in range(10)]
    assert all(d <= 30 for d in delays), f"退避没封顶：{delays}"
    # 抖动：同一 attempt 连取多次不该全一样
    samples = {_backoff_delay(2) for _ in range(20)}
    assert len(samples) > 1, "退避没有抖动 —— 并发调用方会一起失败一起重试"
    assert random is not None


# ============================================================
# 2) 空输出：它是 parse 类问题，不该伪装成「响应形状不对」
# ============================================================

def test_empty_output_is_a_parse_error(monkeypatch):
    """**整轮空输出 = LLMParseError**（可重试），不是「响应形状不对」

    **为什么**：模型 think 吃满额度时会输出空串（实测过）。
    报成「unexpected response shape」会把运维引去查提示词——
    而真相是「模型这轮没说话」，该重试。

    **注入**：返回 content 为空的合法响应。
    """
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: _FakeResponse(
        payload={"choices": [{"message": {"content": ""}}]}
    ))
    monkeypatch.setattr("runtime.support.llm._resolve_endpoint", lambda: ("http://x/v1", "k"))

    with pytest.raises(LLMParseError):
        complete("hi")


# ============================================================
# 3) executor 兜底：异常也必须落成一条 failed 记录
# ============================================================

def test_op_output_not_dict_still_produces_a_failed_record():
    """**op 输出不是 dict 时，履约要落成 failed 记录**（不是查无此事）

    **注入**：让 runner 返回一个列表而不是 dict ——
    `dict(op_output)` 会抛 TypeError，而它发生在
    `runner.run(op)` 的 try **之外** → 异常会一路冒到 trigger.py，
    **跳过 store.append** → 这次履约在看板里根本不存在。
    """
    from core.beeline_models import Bee, Beeline, NextRef, Operation
    from runtime.execution.executor import BeelineExecutor
    from runtime.execution.context import ExecutionStatus, create_execution_context

    class _BadOutputRunner:
        def run(self, op_type: str, op_input: dict[str, Any]) -> Any:
            # 不是 dict → 下一轮 `dict(op_output)` 抛 TypeError
            return ["不是", "一个", "dict"]

    beeline = Beeline(
        id="b1", version=1, description="bad output chain",
        operations=[
            Operation(op_id="op1", type="noop", input_from="external",
                      input="s_in", output="s_out",
                      next=[NextRef(op_id="op2")], bee=Bee(type="t")),
            Operation(op_id="op2", type="noop", input_from="op1",
                      input="s_out", output="s_out2",
                      bee=Bee(type="t")),
        ],
    )
    execution = create_execution_context("o", "i", "c", "r", "b1", 1, "rt", "in")

    result = BeelineExecutor(_BadOutputRunner()).execute(execution, beeline, {})

    # **关键断言**：状态说的是实话，**不是「记录不存在」**
    #
    # **为什么是 failed 而不是 partially_completed**：
    # op1 是这个假 beeline 的第一跳，它**没有声明留下东西**
    # （`Operation.leaves_artifact` 默认 False）——
    # runtime 判「部分完成」问的是「有没有哪一跳动了真实世界」，
    # 不是「跑完了几跳」。这跳只是把输入传下去，什么都没留下。
    #
    # **这条守卫的意图**：异常路径必须落成一条**看得见的**记录，
    # 且失败原因要能查清。
    assert result.status == ExecutionStatus.FAILED, \
        f"异常没有落成一条说得清状态的记录：status={result.status}"
    # 而且失败原因要能查清
    reasons = [
        str((e.detail or {}).get("reason") or "")
        for e in result.event_log.entries
        if e.event == "status_change"
    ]
    assert any("履约异常中断" in r for r in reasons), \
        f"失败原因没落进事件流：{reasons}"


def test_executor_records_failure_when_op_raises():
    """**op 抛异常 → 落成 failed 记录，带 op 级归因**

    这条是基线（原来就有），留着当对照：
    兜底加进来之后，它不能被兜底吃掉。
    """
    from core.beeline_models import Bee, Beeline, Operation
    from runtime.execution.executor import BeelineExecutor
    from runtime.support.llm import LLMParseError
    from runtime.execution.context import ExecutionStatus, create_execution_context

    class _Runner:
        def run(self, op_type: str, op_input: dict[str, Any]) -> Any:
            raise LLMParseError("模型答的不是 JSON")

    beeline = Beeline(
        id="b1", version=1, description="failing chain",
        operations=[Operation(op_id="op1", type="noop", input_from="external",
                              input="s_in", output="s_out", bee=Bee(type="t"))],
    )
    execution = create_execution_context("o", "i", "c", "r", "b1", 1, "rt", "in")

    result = BeelineExecutor(_Runner()).execute(execution, beeline, {})

    assert result.status == ExecutionStatus.FAILED
    op = list(result.operations.values())[0]
    assert op.error_kind == "llm_parse", (
        f"解析类失败应归因为 llm_parse，实际 {op.error_kind}"
    )
