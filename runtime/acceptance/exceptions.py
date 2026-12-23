"""异常条件求值、匹配和失败归因。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from core.contract import ExceptionRule
from core.internal.conditions import COMPARISON_PATTERN
from core.internal.conditions import (
    condition_fields as _condition_fields,
)
from core.internal.conditions import (
    condition_parts as _condition_parts,
)
from runtime.execution.context import RejectionClass


@dataclass
class ConditionOutcome:
    """一条条件的求值结果——**成立 / 不成立 / 用不上 / 为什么**

    **为什么要多一个「用不上」**（2026-11-01 实测撞出来的）：
    条件引用的字段在产出里根本没有、或者拿数组跟数字比——
    这两种情况**永远不成立**。以前一律返回 False，
    于是「规则指向一个盒子根本没算的量」= **静默失效**：
    读者以为规则在守着，其实它一次都没触发过。

    这种「声明了却拿不到」必须**看得见**，所以求值结果要带原因。
    """
    matched: bool
    usable: bool = True
    reason: str = ""
    field: str = ""


def evaluate_condition(
    condition: str, result: dict[str, Any],
) -> ConditionOutcome:
    """求值一条条件，**并说清是「不成立」还是「用不上」**

    与 `_evaluate_condition` 的区别只有一个：**带 detail**。
    求值口径完全一样（同一个函数，`_evaluate_condition` 是它的薄包装）——
    两套求值口径 = 迟早漂，所以不另写一份。
    """
    parts = condition_parts(condition)
    if not parts:
        return ConditionOutcome(False, usable=False, reason="条件是空的")
    if len(parts) > 1:
        # AND：每一段都要成立。
        # **每一段都要求值**（不短路）——不然后面某段指向一个不存在的量时，
        # 这次求值看不出「有一条规则用不上」。
        outcomes = [evaluate_condition(part, result) for part in parts]
        unusable = [o for o in outcomes if not o.usable]
        if unusable:
            return ConditionOutcome(
                False, usable=False, reason=unusable[0].reason, field=unusable[0].field,
            )
        return ConditionOutcome(all(o.matched for o in outcomes), usable=True)

    cond = parts[0]
    matches = list(COMPARISON_PATTERN.finditer(cond))
    if not matches:
        # 裸标识符：一个 op 都匹配不上 → 永不触发。
        # 这里返回 False 是刻意的（见 _evaluate_rule 的注释），
        # 所以「有没有 op」必须由守卫提前拦住。
        return ConditionOutcome(
            False, usable=False, reason=f"条件里没有比较符：{cond!r}",
        )
    if len(matches) > 1:
        # 一段里塞了两个比较符（多半是漏了 AND）。
        # 硬跑下去会在比较时抛 TypeError——那会把整个 acceptance 评估
        # 掀翻，看板上这只盒子直接 500，比规则不触发还糟。
        # 守卫会提前拦住这种写法，这里只是不让它炸。
        return ConditionOutcome(
            False, usable=False,
            reason=f"一段里塞了两个比较符（多半是漏了 AND）：{cond!r}",
        )
    match = matches[0]

    op = match.group(1)
    field = cond[: match.start()].strip()
    value = cond[match.end():].strip()

    op_fns = {
        ">=": lambda a, b: a >= b,
        "<=": lambda a, b: a <= b,
        "==": lambda a, b: a == b,
        "!=": lambda a, b: a != b,
        ">": lambda a, b: a > b,
        "<": lambda a, b: a < b,
    }
    # 尝试转换 value
    try:
        if value in ("true", "false"):
            value = value == "true"
        else:
            value = float(value) if "." in value else int(value)
    except (ValueError, TypeError):
        value = value.strip('"').strip("'")

    if field not in result:
        return ConditionOutcome(
            False, usable=False,
            reason=f"产出里没有「{field}」这个量", field=field,
        )
    actual = result.get(field)
    if actual is None:
        return ConditionOutcome(
            False, usable=False,
            reason=f"「{field}」这次是空值（算不出来）", field=field,
        )
    try:
        return ConditionOutcome(bool(op_fns[op](actual, value)), usable=True, field=field)
    except TypeError:
        # 类型对不上（比如拿数组跟数字比、拿字符串跟数字比）。
        # 同样是「这条规则这次用不上」，不是「整个评估崩掉」。
        return ConditionOutcome(
            False, usable=False,
            reason=(
                f"「{field}」的类型（{type(actual).__name__}）"
                f"跟 {value!r} 对不上"
            ),
            field=field,
        )


def _evaluate_condition(condition: str, result: dict[str, Any]) -> bool:
    """条件成不成立（只有成立 / 不成立）

    想要「用不上」的原因，用 `evaluate_condition`。
    """
    return evaluate_condition(condition, result).matched


def _find_exception_rule(
    exceptions: list[ExceptionRule],
    result: dict[str, Any],
) -> ExceptionRule | None:
    """按 result 数据找触发的 exception 规则（第一条匹配）"""
    for rule in exceptions:
        # PoC 简化：condition 是 "field op value" 形式（如 "refund_amount > 500"）
        # 更复杂的用真实 expression engine
        if _evaluate_condition(rule.condition, result):
            return rule
    return None


def condition_parts(condition: str) -> list[str]:
    """把一个 condition 按 AND 切成若干段

    **实现搬到 `core/internal/conditions.py` 了**（2026-11-03 架构升级）。

    为什么搬：这段解析是**协议**，不是执行。声明里写的例外条件，
    装配期要按同一套解析验「这条规则真的能触发」，运行期也要按同一套
    解析去读值。两处各写一份 = 两份事实 = 漂。

    装配器在 `core/` 里，而 `core/` 是底层，不该反向依赖执行层——
    所以语法归 core，这里继续导出，**现有 import 路径不用改**。

    搬之前踩过的坑（原样留着，别删）：
    守卫原来用 `re.split(r"(>=|<=|==|!=|>|<)", cond, maxsplit=1)` 取**位置最靠前**的
    比较符，被验的代码按 `(">=", "<=", "==", "!=", ">", "<")` 的**优先级顺序**
    找第一个出现的。条件里有两个比较符时两边选到**不同的字段**——
    守卫验的是它自己那套解析，于是放行了一条实际永远不触发的规则。
    """
    return _condition_parts(condition)


def condition_fields(condition: str) -> list[str]:
    """这个条件实际会去读哪些字段

    **必须和 `_evaluate_condition` 用同一套解析**——见 `core/internal/conditions.py`。
    """
    return _condition_fields(condition)


def _classify_failure(
    failed: list[dict[str, Any]],
    result: dict[str, Any],
    empty_input_metric: Optional[str] = None,
) -> RejectionClass:
    """给 REJECTED 归因——区分"投料没东西" / "模型没覆盖" / "规则打架" / 其余结构问题

    判据（按优先级，先看是否根本没东西可建）：
    1. 所有失败判据的 actual 都是 None——评测器一个值都没取到，
       说明上游没产出这些量（典型：0 条需求 → 没有任何设计元素 → 没有覆盖率）
    2. **盒子声明的投料条数为 0**——明确没投料
       （字段名由**盒子自己声明**（`ResultDef.empty_input_metric`），
       runtime 不写死任何一个盒子的字段名——业务知识不进内核）
    3. rule_consistency 判定为 false——规则自相矛盾（优先级高于覆盖率，
       因为规则矛盾时先修规则，补覆盖率没有意义）
    4. 有覆盖率判据失败且取到了具体数值——没覆盖全（判据名含 coverage 即可，
       不同盒子叫法不同：requirement_coverage / source_coverage）
    5. 其余（引用 / 结构 / 指标）
    """
    # 1 + 2：什么都没取到 / 明确没投料
    if empty_input_metric and result.get(empty_input_metric) == 0:
        return RejectionClass.EMPTY_INPUT
    if failed and all(f.get("actual") is None for f in failed):
        return RejectionClass.EMPTY_INPUT

    metrics_failed = {f.get("metric") for f in failed}

    # 3：规则矛盾优先归因
    if "rule_consistency" in metrics_failed and result.get("rule_consistency") is False:
        return RejectionClass.CONFLICT

    # 4：覆盖率有值但不够。
    #    按名字找 coverage 判据，不写死某一个：设计盒叫 requirement_coverage，
    #    捕获盒叫 source_coverage。写死一个名字 = 别的盒子全部落进 STRUCTURAL，
    #    归因错了比不归因更坏——人会被引去改错的东西。
    for metric in sorted(metrics_failed):
        if metric and "coverage" in metric and result.get(metric) is not None:
            return RejectionClass.INSUFFICIENT_COVERAGE

    # 5：其余结构性判据
    return RejectionClass.STRUCTURAL
