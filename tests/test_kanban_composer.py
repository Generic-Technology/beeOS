"""校验任务入口提供给投料表单的能力和字段。浏览器行为见 frontend/tests/artifacts.spec.ts。"""

from kanban.trigger import BOX_REGISTRY, list_task_entries


def test_task_entries_carry_the_free_text_fact():
    assert list_task_entries("wms_requirement_box")[0]["accepts_free_text"] is True
    assert list_task_entries("wms_design_box")[0]["accepts_free_text"] is False


def test_composer_inputs_follow_task_declarations():
    for box_id, (get_definition, _) in BOX_REGISTRY.items():
        definition = get_definition()
        entries = {entry["task_type"]: entry for entry in list_task_entries(box_id)}
        assert set(entries) == {task.type for task in definition.task}
        for task in definition.task:
            entry = entries[task.type]
            assert entry["accepts_free_text"] is task.accepts_free_text
            schema = definition.get_schema(task.task_schema)
            assert schema is not None
            assert [(f["name"], f["type"], f["required"]) for f in entry["fields"]] == [
                (f.name, f.type, f.required) for f in schema.fields
            ]
            assert entry["media_fields"] == [
                {"name": f.name, "media": f.media, "accept": f.accepted_media_types()}
                for f in schema.fields if f.media
            ]
