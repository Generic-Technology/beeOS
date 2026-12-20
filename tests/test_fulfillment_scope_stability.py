from core.fulfillment_scope import assemble_fulfillment_scope
from core.models import (
    BoxFacts,
    Edge,
    EdgeKind,
    FieldDef,
    FulfillmentScopeDeclaration,
    Rule,
    RuleKind,
    SchemaDef,
)
from fulfillment_scopes import FULFILLMENT_SCOPE_REGISTRY


def _facts() -> dict[str, BoxFacts]:
    out = SchemaDef(id="schema_out", fields=[FieldDef(name="v", type="string")])
    inp_b = SchemaDef(
        id="schema_in_b",
        fields=[FieldDef(name="req_ref", type="ref:schema_out")],
    )
    return {
        "a_box": BoxFacts(
            box_id="a_box", task_types=("do_a",),
            task_schemas={"do_a": "schema_out"},
            result_schema="schema_out",
            schemas={"schema_out": out},
        ),
        "b_box": BoxFacts(
            box_id="b_box", task_types=("do_b",),
            task_schemas={"do_b": "schema_in_b"},
            result_schema="schema_out",
            schemas={"schema_in_b": inp_b, "schema_out": out},
        ),
        "c_box": BoxFacts(
            box_id="c_box", task_types=("do_c",),
            task_schemas={"do_c": "schema_out"},
            result_schema="schema_out",
            schemas={"schema_out": out},
        ),
    }


def _declaration() -> FulfillmentScopeDeclaration:
    return FulfillmentScopeDeclaration(
        id="TEST",
        display_name="测试协作边界",
        boxes=["a_box", "b_box", "c_box"],
        edges=[
            Edge(from_box="a_box", to_box="b_box",
                 kind=EdgeKind.handoff, via="req_ref"),
            Edge(from_box="b_box", to_box="c_box", kind=EdgeKind.archive),
            Edge(from_box="a_box", to_box="c_box", kind=EdgeKind.archive),
        ],
        rules=[Rule(kind=RuleKind.each_handoff_has_channel)],
    )


def test_handoff_cannot_opt_out_of_its_channel():
    declaration = _declaration()
    declaration.edges[0].via = None
    declaration.edges[0].no_channel = True
    assembled = assemble_fulfillment_scope(declaration, _facts())
    assert not assembled.ok
    assert any("D3" in str(p) or "D12" in str(p) for p in assembled.problems)


def test_failed_business_rule_rejects_assembly_even_when_edges_are_valid():
    declaration = _declaration()
    declaration.rules = [Rule(kind=RuleKind.all_archived)]
    removed = next(e for e in declaration.edges if e.kind == EdgeKind.archive)
    declaration.edges.remove(removed)
    assembled = assemble_fulfillment_scope(declaration, _facts())
    failed = [r for r in assembled.rules_reading if not r.ok]
    assert any(r.kind == "all_archived" for r in failed)
    assert not assembled.ok
    assert any("all_archived" in str(p) for p in assembled.problems)


def test_existing_domains_remain_compatible():
    from kanban.trigger import box_facts

    for declaration in FULFILLMENT_SCOPE_REGISTRY.values():
        assembled = assemble_fulfillment_scope(declaration, box_facts())
        assert assembled.ok, [str(p) for p in assembled.problems]
