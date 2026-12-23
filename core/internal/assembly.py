"""根据业务盒子声明编译定义和作业路线，集中报告装配期的校验错误。"""

from __future__ import annotations

from typing import Optional

from core.beebox import (
    AssemblyError,
    AssemblyReport,
    BeeBox,
    BeeBoxDefinition,
    BoxDeclaration,
)
from core.beeline import (
    Bee,
    Beeline,
    Component,
    CompositeComponent,
    Handler,
    Idempotency,
    NextRef,
    Operation,
)
from core.contract import ResultDef, SchemaDef, TaskDef
from core.internal.plugins import (
    check_host_plugins,
    compile_bindings,
    freeze_plugin_context,
)
from core.internal.validation import (
    check_acceptance_metrics,
    check_exception_conditions,
    check_maturity,
    check_op_schema_refs,
    check_schema_refs,
    check_subject_ref,
)

# ============================================================
# 装配
# ============================================================


# ============================================================
# 形状相容：上一跳的产出能不能喂给下一跳
# ============================================================
#
# ## 为什么不是「id 相等」
#
# 装配器原来判「上一跳的 output == 下一跳的 input」——**字符串相等**。
# 那比运行时严：
#
# - 运行时下一跳收到的是上一跳的**整个产出**（`runtime/execution/executor.py`
#   的 `op_input = dict(op_output)`），
# - 而契约校验只查 schema **声明过的**字段（`runtime/support/validation.py`
#   的 `validate_payload` 遍历 `schema.fields`），
# - 所以「上一跳多吐几个字段」在运行时**完全合法**。
#
# 装配期却会为它报红——**假红**：一只盒子装不上，
# 而它跑起来好好的。这类假红最坏：人会以为「装配器挑刺」，
# 于是把多出来的字段删掉去迁就检查器，而不是把检查器改对。
#
# ## 这里判的是「**保证**喂得进」，不是「形状对得上」
#
# 下一跳要一个必填字段，上游有它——**还不够**：
# 上游那个字段必须是**必填**的。上游声明成可选 = 它**可能不给**，
# 那这条边就不保证喂得进（运行时可能真的缺）。
#
# 这正是「泛型约束」在 Python 里该有的语义——
# **结构化子类型（协变）**：下游要的，上游**保证**给；
# 上游多给的，下游可以不要。
# Python 的泛型是擦除的、只在静态检查期起作用；
# 而这一条能在**装配期**算出来，所以它在装配期算，不在类型检查期算。
#
# 判不了的时候（schema 压根不存在）返回 None：
# 那由 C6/C7 报「schema 不存在」，别在这儿重复报一遍。


def _types_compatible(out_type: str, in_type: str) -> bool:
    """上一跳吐的类型，下一跳吃不吃得下"""
    if out_type == in_type:
        return True
    if in_type == "number_or_na":
        # 下游接受「数字或 n/a」——上游给数字就行
        return out_type in ("number", "integer")
    if in_type == "object":
        return out_type == "object" or out_type.startswith("ref:")
    if in_type.startswith("ref:"):
        # ref 装的是整份上游产出；上游给个对象也接得住
        return out_type.startswith("ref:") or out_type == "object"
    return False


def _shape_gaps(
    schema_by_id: dict[str, SchemaDef],
    from_id: str,
    to_id: str,
) -> Optional[list[str]]:
    """from 的产出能不能喂给 to

    Returns:
        None = 相容（或判不了，交给别的检查报）
        list[str] = 不相容，每条说清**差在哪**（缺哪个字段 / 类型对不上）
    """
    from_schema = schema_by_id.get(from_id)
    to_schema = schema_by_id.get(to_id)
    if from_schema is None or to_schema is None:
        return None

    from_fields = {f.name: f for f in from_schema.fields}
    gaps: list[str] = []
    for want in to_schema.fields:
        if not want.required:
            # 下游自己要的可选字段，上游不给也接得住
            continue
        got = from_fields.get(want.name)
        if got is None:
            gaps.append(f"要必填字段 {want.name!r}（{want.type}），上游没吐")
            continue
        if not got.required:
            # **上游声明成可选 = 它可能不给**——
            # 「可能给」不等于「保证给」。这条边不保证喂得进。
            gaps.append(
                f"要必填字段 {want.name!r}（{want.type}），"
                f"上游那个字段是**可选**的——上游可能不给，这条边喂不进去"
            )
            continue
        if not _types_compatible(got.type, want.type):
            gaps.append(
                f"要必填字段 {want.name!r} 是 {want.type}，上游吐的是 {got.type}"
            )
            continue
        if want.type == "enum" and want.values and got.values:
            if not set(got.values) <= set(want.values):
                gaps.append(
                    f"要必填字段 {want.name!r} 只接受 {want.values}，"
                    f"上游可能吐 {sorted(set(got.values) - set(want.values))}"
                )
    return gaps


def _all_nodes(nodes: list[Component | CompositeComponent]):
    """整棵树的**所有**节点（叶子 + 复合）"""
    for node in nodes:
        yield node
        if isinstance(node, CompositeComponent):
            yield from _all_nodes(list(node.children))


def _build_operations(
    nodes: list[Component | CompositeComponent],
) -> list[Operation]:
    """声明树 → 运行时树（beeline 的节点）

    **复合节点的三个属性是推导出来的**（`_derive_composite`），
    不是它自己声明的——父与子不能给出两个答案 ✓
    """
    out: list[Operation] = []
    for node in nodes:
        if isinstance(node, CompositeComponent):
            idem, leaves, timeout = _derive_composite(
                node, scope_label=f"复合组件 {node.op_id!r}", problems=[],
            )
            children = _build_operations(list(node.children))
            out.append(Operation(
                op_id=node.op_id,
                type=node.resolved_type(),
                input_from=node.input_from,
                input=node.input,
                output=node.output,
                next=[NextRef(op_id=t) for t in node.next],
                # **复合组件没有实现**（它的实现就是 children）✓
                bee=None,
                external_system=None,
                idempotency=idem,
                leaves_artifact=leaves,
                timeout_seconds=timeout,
                plugins=compile_bindings(list(node.plugins)),
                children=children,
            ))
            continue
        out.append(Operation(
            op_id=node.op_id,
            type=node.resolved_type(),
            input_from=node.input_from,
            input=node.input,
            output=node.output,
            next=[NextRef(op_id=t) for t in node.next],
            bee=Bee(type=node.resolved_bee_type()),
            external_system=node.external_system,
            idempotency=node.idempotency,
            leaves_artifact=node.leaves_artifact,
            timeout_seconds=node.timeout_seconds,
            plugins=compile_bindings(list(node.plugins)),
        ))
    return out


def _iter_leaves(nodes: list[Component | CompositeComponent]):
    """整棵树的**叶子**（作业组件）——复合组件自己不执行"""
    for node in nodes:
        if isinstance(node, CompositeComponent):
            yield from _iter_leaves(list(node.children))
        else:
            yield node


def _derive_composite(
    node: CompositeComponent,
    *,
    scope_label: str,
    problems: list[str],
) -> tuple[Optional[Idempotency], bool, Optional[float]]:
    """复合组件的三个「由子节点推导」的属性

    **子节点说了才算**——否则父与子会给出两个答案（两份事实）。

    | 属性 | 推导规则 |
    | --- | --- |
    | `leaves_artifact` | 任一后代声明了就是（孩子在真实世界里留了东西，父不可能「没留」） |
    | `idempotency.mode` | 任一后代 `forbidden` → 父 `forbidden`；否则全部 `required` → 父 `required`；再否则 `optional` |
    | `timeout_seconds` | 父自己声明的（子节点的预算不得大于它——子预算永远不触发 = 声明了却没人执行） |

    **父的幂等 key 只能来自孩子的 key**（不能另起一份）：
    孩子 key 不一样 → **装配期报错**，不默默给父造一个假 key ✓
    """
    leaves = list(_iter_leaves(list(node.children)))

    # ---- leaves_artifact ----
    derived_leaves = any(leaf.leaves_artifact for leaf in leaves)
    if node.leaves_artifact is not None and node.leaves_artifact != derived_leaves:
        problems.append(
            f"{scope_label} 声明 leaves_artifact={node.leaves_artifact!r}，"
            f"但它的子节点推导出来是 {derived_leaves!r}——"
            "父不能跟子给出两个答案（两份事实）。"
            "要么改子节点的声明，要么把父这一项去掉（让它听子节点的）"
        )
    leaves_artifact = derived_leaves

    # ---- idempotency ----
    modes = [
        (leaf.idempotency.mode if leaf.idempotency else "optional")
        for leaf in leaves
    ]
    required_keys = {
        leaf.idempotency.key
        for leaf in leaves
        if leaf.idempotency and leaf.idempotency.mode == "required" and leaf.idempotency.key
    }
    if "forbidden" in modes:
        derived_mode = "forbidden"
    elif modes and all(m == "required" for m in modes):
        derived_mode = "required"
    else:
        derived_mode = "optional"
    derived_key: Optional[str] = None
    if derived_mode == "required":
        if len(required_keys) > 1:
            problems.append(
                f"{scope_label} 的子节点都是 required，但它们的幂等 key 不一样"
                f"（{sorted(required_keys)}）——"
                "父的 key 只能来自孩子的 key，推不出一个合法的父。"
                "要么让孩子的 key 一样，要么别声明 required"
            )
        elif required_keys:
            derived_key = next(iter(required_keys))
    derived_idem = (
        Idempotency(mode=derived_mode, key=derived_key)
        if derived_mode == "required"
        else Idempotency(mode=derived_mode)
    )
    if node.idempotency is not None:
        declared_mode = node.idempotency.mode
        if declared_mode != derived_mode:
            problems.append(
                f"{scope_label} 声明 idempotency.mode={declared_mode!r}，"
                f"但子节点推导出来是 {derived_mode!r}——"
                "**父不能比子更宽松**（子声明了「不许重放」，父却声明「可重放」"
                "→ 重放会重做子节点的副作用）"
            )
        elif derived_mode == "required" and node.idempotency.key != derived_key:
            problems.append(
                f"{scope_label} 声明的幂等 key 与子节点的 key 不一致"
                f"（{node.idempotency.key!r} vs {derived_key!r}）——"
                "key 只能来自孩子的 key，不能另起一份"
            )

    # ---- timeout ----
    timeout = node.timeout_seconds
    if timeout is not None:
        for leaf in leaves:
            if leaf.timeout_seconds is not None and leaf.timeout_seconds > timeout:
                problems.append(
                    f"{scope_label} 的预算 {timeout}s，"
                    f"但它的子节点 {leaf.op_id!r} 声明了 {leaf.timeout_seconds}s——"
                    "子预算比父大 = 子预算**永远不触发**（声明了却没人执行）"
                )
    return derived_idem, leaves_artifact, timeout


def _check_scope(
    nodes: list[Component | CompositeComponent],
    *,
    scope_label: str,
    scope_input: str,
    scope_output: str,
    schema_by_id: dict[str, SchemaDef],
    handler_types: set[str],
    problems: list[str],
    all_ids: dict[str, str],
    scope_input_label: str = "输入契约",
) -> None:
    """判**一个作用域**（盒 or 复合组件）——递归调用

    | 检查 | 作用域内怎么判 |
    | --- | --- |
    | C1 每跳有实现 | **每个叶子**都要有（复合组件没有实现，它自己就是「一段」） |
    | C2 数据来源自洽 | `input_from` 指向**同作用域**的真实 op |
    | C3 入口吃的就是投料 | 入口的 input 必须能吃下**本作用域的输入** |
    | C4 执行顺序上的数据形状 | 上一跳的产出喂得进下一跳（同作用域内） |
    | C5 唯一入口、无孤岛、无环 | **本作用域内**恰好一个入口、走得到、无环 |
    | C10 末跳产出 == 产出契约 | 末跳的 output == **本作用域的 output** |

    **「本作用域的输入」**：盒 = 投料；复合组件 = 父节点喂给它的东西。
    `external` 在每个作用域里都指「本作用域的输入」✓（同一个词，一个意思）
    """
    by_id: dict[str, Component | CompositeComponent] = {n.op_id: n for n in nodes}

    # ---- op_id 全树唯一 ----
    for node in nodes:
        if node.op_id in all_ids:
            problems.append(
                f"op_id {node.op_id!r} 重复出现了（{all_ids[node.op_id]} 与 {scope_label}）。"
                "op_id 必须**全树唯一**——子链里的 op_id 与外层撞了，"
                "执行记录（按 op_id 索引）会互相覆盖"
            )
        all_ids[node.op_id] = scope_label

    # ---- C1：每个叶子都要有实现 ----
    for node in nodes:
        if isinstance(node, CompositeComponent):
            continue
        if node.resolved_type() not in handler_types:
            problems.append(
                f"op {node.op_id!r}（type={node.resolved_type()!r}）没有实现："
                f"handler 表里没有这个 type。"
                f"已知的 type：{sorted(handler_types) or '（一张都没有）'}"
            )

    # ---- 入口（作用域内恰好一个）----
    entries = [n for n in nodes if n.input_from == "external"]
    entry: Optional[Component | CompositeComponent] = None
    if not entries:
        problems.append(
            f"{scope_label} 没有入口跳：所有节点的 input_from 都不是 'external'。"
            "作业路线得有一个从本作用域的输入起步的跳"
        )
    elif len(entries) > 1:
        problems.append(
            f"{scope_label} 有 {len(entries)} 个入口跳（input_from='external'）："
            f"{[c.op_id for c in entries]}。"
            f"运行时只认一个起点——输入该喂给哪一跳？"
        )
    else:
        entry = entries[0]

    # ---- C2：input_from 边（**同作用域内**）----
    for node in nodes:
        if node.input_from == "external":
            continue
        source = by_id.get(node.input_from)
        if source is None:
            problems.append(
                f"op {node.op_id!r} 的 input_from={node.input_from!r} 不存在"
                f"（或不在 {scope_label} 里）。"
                f"这个作用域的节点有：{sorted(by_id)}"
            )
            continue
        if source.output != node.input:
            gaps = _shape_gaps(schema_by_id, source.output, node.input)
            if gaps:
                problems.append(
                    f"op {node.op_id!r} 声明从 {node.input_from!r} 取数据，"
                    f"但 {node.input_from!r} 吐的是 {source.output!r}，"
                    f"而 {node.op_id!r} 吃的是 {node.input!r}——形状对不上：\n"
                    + "".join(f"    - {g}\n" for g in gaps)
                    + f"  要么改 {node.input_from!r} 的 output，要么改 {node.op_id!r} 的 input"
                )

    # ---- C3：入口的输入 == 本作用域的输入 ----
    if entry is not None and entry.input != scope_input:
        # 整份喂给入口 → 输入必须**保证**有入口要的必填字段。
        # 输入比入口多带几栏是合法的（入口只读它要的那几栏）。
        gaps = _shape_gaps(schema_by_id, scope_input, entry.input)
        if gaps:
            problems.append(
                f"{scope_label} 的入口跳 {entry.op_id!r} 吃的是 {entry.input!r}，"
                f"但这个作用域的{scope_input_label}是 {scope_input!r}——"
                f"进来的东西不是它期待的形状：\n"
                + "".join(f"    - {g}\n" for g in gaps)
            )

    # ---- C4：next 边（同作用域内）----
    incoming: dict[str, int] = {n.op_id: 0 for n in nodes}
    for node in nodes:
        for target in node.next:
            nxt = by_id.get(target)
            if nxt is None:
                problems.append(
                    f"op {node.op_id!r} 的 next 指向了不存在的 op {target!r}"
                    f"（或不在 {scope_label} 里）。"
                    f"这个作用域的节点有：{sorted(by_id)}"
                )
                continue
            incoming[target] = incoming.get(target, 0) + 1
            if node.output != nxt.input:
                # **上一跳多吐几个字段是合法的**：运行时下一跳收到的是
                # 上一跳的整个产出，契约只查声明过的字段，多余的被忽略。
                gaps = _shape_gaps(schema_by_id, node.output, nxt.input)
                if gaps:
                    problems.append(
                        f"op {node.op_id!r} 跑完接着跑 {target!r}，"
                        f"但 {node.op_id!r} 吐的是 {node.output!r}，"
                        f"{target!r} 吃的是 {nxt.input!r}——"
                        f"运行时会把前者直接喂给后者，形状对不上：\n"
                        + "".join(f"    - {g}\n" for g in gaps)
                    )

    # ---- C5：唯一入口 + 没有孤岛 + 没有环 ----
    starts = [n.op_id for n in nodes if incoming.get(n.op_id, 0) == 0]
    if len(starts) != 1:
        problems.append(
            f"{scope_label} 有 {len(starts)} 个起点（没有任何 op 指向它们）：{starts}。"
            f"运行时要求恰好一个起点"
        )
    elif entry is not None and starts[0] != entry.op_id:
        problems.append(
            f"{scope_label} 的起点是 {starts[0]!r}，"
            f"但 input_from='external' 的是 {entry.op_id!r}——"
            f"这两个得是同一个跳，否则输入喂不进去"
        )

    reachable = _reachable_from(nodes, starts[0]) if len(starts) == 1 else set()
    orphans = sorted(n.op_id for n in nodes if n.op_id not in reachable)
    if orphans:
        problems.append(
            f"{scope_label} 的这些 op 从起点走不到：{orphans}。"
            f"走不到的跳永远不跑，也不报错——链在某处断了"
        )

    cycle = _find_cycle(nodes)
    if cycle:
        problems.append(
            f"{scope_label} 成环：{' -> '.join(cycle)}。"
            f"环上的顺序是任意的，跑起来会撞上「步数上限」"
        )

    # ---- 末跳 ----
    terminals = [n for n in nodes if not n.next]
    if len(terminals) != 1:
        problems.append(
            f"{scope_label} 有 {len(terminals)} 个末跳：{[n.op_id for n in terminals]}。"
            f"一条链该有一个产出（这个作用域声明了一个：{scope_output!r}）"
        )
    elif terminals[0].output != scope_output:
        problems.append(
            f"{scope_label} 的末跳 {terminals[0].op_id!r} 吐的是 {terminals[0].output!r}，"
            f"但这个作用域声明的产出是 {scope_output!r}——"
            f"产出的形状跟声明的不是一回事"
        )

    # ---- 递归：每个复合节点自己也是一个作用域 ----
    for node in nodes:
        if not isinstance(node, CompositeComponent):
            continue
        # 三个「由子节点推导」的属性（父不能跟子给出两个答案）
        _derive_composite(node, scope_label=f"{scope_label} 里的复合组件 {node.op_id!r}",
                          problems=problems)
        _check_scope(
            list(node.children),
            scope_label=f"复合组件 {node.op_id!r}（在 {scope_label} 里）",
            scope_input=node.input,
            scope_output=node.output,
            schema_by_id=schema_by_id,
            handler_types=handler_types,
            problems=problems,
            all_ids=all_ids,
        )


def assemble(
    declaration: BoxDeclaration,
    components: list[Component | CompositeComponent],
    *,
    schemas: list[SchemaDef],
    handlers: Optional[dict[str, Handler]] = None,
) -> BeeBox:
    """把「声明 + 组件链」装成运行时认识的盒子。

    Args:
        declaration: 这只盒子是什么
        components: 这只盒子的每一跳
        schemas: 这只盒子声明的业务 schema
        handlers: op.type → 实现。组件自己带了 handler 时以组件的为准

    Raises:
        AssemblyError: 声明自相矛盾。**一次报齐所有问题**——
            让人改一个报一次，等于把「填表」变成「猜题」。
    """
    box_id = declaration.id
    problems: list[str] = []
    checks: list[str] = []

    # schema 索引（形状判定要用：字段集 + 必填性 + 类型）
    schema_by_id: dict[str, SchemaDef] = {s.id: s for s in schemas}

    # ---- op 索引（全树）----
    #
    # **op_id 全树唯一**（M8）：递归之后子链里的 op_id 可能与外层撞，
    # 而执行记录是个平铺的 dict（按 op_id 索引）——撞了就互相覆盖。
    # 查重在递归判作用域时顺手做（`_check_scope` 里的 `all_ids`）。
    all_ids: dict[str, str] = {}

    # ---- handler 表（只对**叶子**：复合组件自己不执行）----
    table: dict[str, Handler] = dict(handlers or {})
    effective: dict[str, Handler] = {}
    for comp in _iter_leaves(components):
        op_type = comp.resolved_type()
        if comp.handler is not None:
            if op_type in table and table[op_type] is not comp.handler:
                problems.append(
                    f"op {comp.op_id!r}（type={op_type!r}）有两个实现："
                    f"组件自带一个，handler 表里还有一个。留一个就行"
                )
            effective[op_type] = comp.handler
        elif op_type in table:
            effective[op_type] = table[op_type]
    checks.append("每跳都有实现（handler）")

    # ---- 递归校验：每个作用域各判一次 ----
    #
    # **这些检查不是新写的**：是把今天写死在一个作用域里的逻辑
    # **抽成一个「判一个作用域」的函数，然后递归调用** ✓
    # （「同一份判定只放一处」——两处各写一份 = 两份事实 = 迟早漂。）
    _check_scope(
        components,
        scope_label=f"盒 {box_id!r}",
        scope_input=declaration.task_schema,
        scope_output=declaration.result_schema,
        schema_by_id=schema_by_id,
        handler_types=set(effective),
        problems=problems,
        all_ids=all_ids,
        # 盒的输入是**投料**（读者认识这个词）；复合组件的是「父喂给它的东西」
        scope_input_label="投料契约",
    )
    checks.append(
        "C1 每跳有实现 / C2 数据来源自洽 / C3 入口吃的就是输入 / "
        "C4 执行顺序上的数据形状 / C5 唯一入口、无孤岛 / C10 末跳产出 == 产出契约"
        "（每个作用域各判一次）"
    )

    # ---- schema 存在性 ----
    # **判定归 `core/internal/validation.py`**（与体检台共用一份）。
    # 装配期和体检期问的是同一批事实，两处各写一份 = 两份事实 = 漂。
    schema_ids = {s.id for s in schemas}
    problems.extend(check_schema_refs(
        schema_ids=schema_ids,
        result_schema=declaration.result_schema,
        task_schemas={declaration.task_type: declaration.task_schema},
    ))
    problems.extend(check_op_schema_refs(
        schema_ids=schema_ids,
        op_refs=[
            (f"op {comp.op_id!r}", role, sid)
            for comp in _all_nodes(components)
            for role, sid in (("input", comp.input), ("output", comp.output))
        ],
    ))
    checks.append("C6/C7 引用的 schema 都存在")

    # ---- 判据 ----
    result_schema = next(
        (s for s in schemas if s.id == declaration.result_schema), None
    )
    result_fields = {f.name for f in result_schema.fields} if result_schema else set()

    problems.extend(check_acceptance_metrics(
        result_schema=declaration.result_schema,
        result_fields=result_fields,
        acceptance=declaration.acceptance,
    ))
    problems.extend(check_maturity(
        maturity=declaration.maturity,
        acceptance=declaration.acceptance,
    ))
    checks.append("C8/C11 判据读得到值")

    # ---- 例外 ----
    # 同样归 `core/internal/validation.py`——**条件语法只有一份**（`core/internal/conditions.py`），
    # 判定也只有一份。这里和体检台跑同一段代码。
    problems.extend(check_exception_conditions(
        result_schema=declaration.result_schema,
        result_fields=result_fields,
        exceptions=declaration.exceptions,
    ))
    checks.append("C9 例外条件真的能触发")

    # ---- 业务对象标识 ----
    # 判定归 `core/internal/validation.py`（与体检台共用一份）。
    task_schema = next(
        (s for s in schemas if s.id == declaration.task_schema), None
    )
    task_fields = {f.name for f in task_schema.fields} if task_schema else set()
    problems.extend(check_subject_ref(
        result_schema=declaration.result_schema,
        result_fields=result_fields,
        task_fields=task_fields,
        subject_ref_field=declaration.subject_ref_field,
        subject_ref_from_result=declaration.subject_ref_from_result,
        subject_ref_subfield=declaration.subject_ref_subfield,
        subject_kind=declaration.subject_kind,
    ))
    checks.append("C12 业务对象标识拿得到")

    # 盒子不声明与其他盒子的固定依赖（流转由任务的 task_item 图决定），
    # 所以装配期没有盒子间关系可校验。

    # ---- 插件 ----
    #
    # **判定归 `core/internal/plugins.py`**（装配器与守卫共用一份）——
    # 抄一份规则到测试里 = 两份判定，迟早给出不同答案。
    #
    # 查的是**一整组**：逐个声明（类型 / 宿主 / 扩展点 / 参数 / 实现）
    # + 整组（同一类型不重复、决策钩子唯一、必需插件已挂上）。
    problems.extend(check_host_plugins(
        list(declaration.plugins),
        host_kind="box",
        requires=list(declaration.requires_plugins),
    ))
    for comp in _all_nodes(components):
        problems.extend(check_host_plugins(
            list(comp.plugins),
            # **复合组件是另一种宿主**：扩展点契约不一样——
            # 作业组件的 op.before 看的是「这一跳的输入」，
            # 复合组件的 op.before 看的是「**这一整段**的输入」。
            # 同一个词两套语义 = 读者按名字猜、猜错就按错的找。
            host_kind="composite" if isinstance(comp, CompositeComponent) else "op",
            requires=list(comp.requires_plugins),
        ))
    checks.append("插件：类型 / 宿主 / 扩展点 / 参数 / 重复 / 实现 / 必需")

    if problems:
        raise AssemblyError(box_id, problems)

    # ---- 组装 ----
    beeline = Beeline(
        id=declaration.beeline_id,
        version=declaration.beeline_version,
        description=declaration.beeline_description or declaration.description,
        operations=_build_operations(components),
    )

    definition = BeeBoxDefinition(
        id=declaration.id,
        version=declaration.version,
        description=declaration.description,
        schemas=list(schemas),
        task=[
            TaskDef(
                type=declaration.task_type,
                task_schema=declaration.task_schema,
                beeline_id=declaration.beeline_id,
                beeline_version=declaration.beeline_version,
                trigger=declaration.task_trigger,
                accepts_free_text=declaration.accepts_free_text,
                subject_ref_field=declaration.subject_ref_field,
                subject_ref_from_result=declaration.subject_ref_from_result,
                subject_ref_subfield=declaration.subject_ref_subfield,
                subject_kind=declaration.subject_kind,
            )
        ],
        result=ResultDef(
            type=declaration.result_type,
            result_schema=declaration.result_schema,
            description=declaration.result_description,
            acceptance=list(declaration.acceptance),
            exceptions=list(declaration.exceptions),
            maturity=declaration.maturity,
            view=declaration.artifact_view,
            empty_input_metric=declaration.empty_input_metric,
        ),
        queen=declaration.queen,
        metrics=declaration.metrics,
        plugins=compile_bindings(list(declaration.plugins)),
        display_name=declaration.display_name,
        value_stream=declaration.value_stream,
        role=declaration.role,
    )

    # 执行器由 runtime 建（执行是执行层的事），**表是盒子的**——
    # core 不知道任何一只盒子的 op 名。

    report = AssemblyReport(
        box_id=box_id,
        op_count=sum(1 for _ in _all_nodes(components)),
        schema_count=len(schemas),
        checks=checks,
    )
    return BeeBox(
        definition=definition,
        beeline=beeline,
        handlers=effective,
        # **冻结**插件上下文：运行时只认这份快照，不查活表。
        plugin_context=freeze_plugin_context(),
        report=report,
    )


# ============================================================
# 图上的两个小工具
# ============================================================


def _reachable_from(components: list[Component | CompositeComponent], start: str) -> set[str]:
    """从起点沿 next 能走到的所有 op"""
    by_id = {c.op_id: c for c in components}
    seen: set[str] = set()
    stack = [start]
    while stack:
        current = stack.pop()
        if current in seen or current not in by_id:
            continue
        seen.add(current)
        for target in by_id[current].next:
            stack.append(target)
    return seen


def _find_cycle(components: list[Component | CompositeComponent]) -> list[str]:
    """找出环（返回环上的 op_id 路径）；没环返回空列表"""
    by_id = {c.op_id: c for c in components}
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {c.op_id: WHITE for c in components}
    stack: list[str] = []

    def dfs(node: str) -> list[str]:
        color[node] = GRAY
        stack.append(node)
        for target in by_id[node].next:
            if target not in by_id:
                continue
            if color[target] == GRAY:
                return stack[stack.index(target):] + [target]
            if color[target] == WHITE:
                found = dfs(target)
                if found:
                    return found
        color[node] = BLACK
        stack.pop()
        return []

    for comp in components:
        if color[comp.op_id] == WHITE:
            found = dfs(comp.op_id)
            if found:
                return found
    return []


# 自引用（CompositeComponent.children）需要 rebuild 一次
CompositeComponent.model_rebuild()
